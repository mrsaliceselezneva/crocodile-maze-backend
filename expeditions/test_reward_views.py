import json
from datetime import UTC, datetime, timedelta
from io import BytesIO, StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client, TestCase
from django.utils import timezone

from inventory.models import Inventory
from users.models import Role, User
from users.testing import bearer_client

from .codeforces import CodeforcesError, fetch_page
from .management.commands.sync_solutions import Command, SPREAD, schedule
from .models import CodeforcesSync, StepBalance, StudentStats
from .test_rewards import DAY, NOW, YESTERDAY, entry, student

URL = "/api/game/rewards/"


class RewardViewTests(TestCase):
    def setUp(self):
        self.student = student("pilot")
        self.client = bearer_client(self.student)
        self.fetch = self.enterContext(patch("expeditions.rewards.fetch_page", return_value=[entry("A")]))

    def test_local_header_without_group_or_inventory_and_no_manual_sync(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.json(), {
            "handle": "pilot", "active": True, "steps": 0, "coins": 0, "points": 0, "solved": 0,
            "yesterday": 0, "earned": None, "settled_day": None, "last_sync": None, "pending": False,
            "error": "", "multiplier_tenths": 10, "remainder_tenths": 0, "streak": 0, "record_days": 0,
        })
        self.assertFalse(Inventory.objects.exists())
        self.assertFalse(CodeforcesSync.objects.exists())
        self.assertFalse(StudentStats.objects.exists())
        self.assertEqual(self.client.post(URL + "sync/", {}).status_code, 404)
        self.assertEqual(self.client.post(URL, {}).status_code, 405)
        self.assertEqual(Client().get(URL).status_code, 401)
        self.fetch.assert_not_called()

    def test_step_gold_and_point_balances_are_personal(self):
        other = student("other")
        for user, amount in ((self.student, 7), (other, 12)):
            Inventory.objects.create(owner=user, coins=amount)
            StepBalance.objects.create(student=user, steps=amount + 1)
            StudentStats.objects.create(student=user, points=amount + 2)
        state = self.client.get(URL).json()
        self.assertEqual((state["steps"], state["coins"], state["points"]), (8, 7, 9))
        self.fetch.assert_not_called()

    @patch("expeditions.rewards.timezone.now", return_value=NOW)
    def test_personal_rewards_and_dragon_for_all_player_roles(self, clock):
        teacher, admin, guest = [
            User.objects.create_user(username=code, role=Role.objects.get(code=code), date_joined=YESTERDAY)
            for code in ("TEACHER", "ADMIN", "GUEST")
        ]
        self.assertEqual([pk for _, pk in schedule(NOW)], [self.student.pk, teacher.pk, admin.pk])
        self.assertEqual(bearer_client(guest).get(URL).status_code, 403)
        self.assertEqual(bearer_client(admin).post(URL, {}).status_code, 405)
        self.assertEqual(bearer_client(teacher).get(URL).json()["streak"], 0)
        self.assertFalse(CodeforcesSync.objects.exists())
        self.fetch.assert_not_called()

        self.fetch.side_effect = [[entry("A")], [entry("A"), entry("B")], [entry("A"), entry("B"), entry("C")]]
        clock.return_value += timedelta(hours=1)
        for _ in range(3):
            call_command("sync_solutions")
            clock.return_value += timedelta(seconds=2)
        self.assertEqual(schedule(NOW), [])
        for amount, user in enumerate((self.student, teacher, admin), 1):
            response = bearer_client(user).get(URL, {"user_id": teacher.pk})
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            state = response.json()
            self.assertEqual((state["streak"], state["record_days"]), (1, 1))
            self.assertEqual((state["steps"], state["points"]), (amount, amount))
            self.assertEqual(bearer_client(user).get("/api/game/stats/").json()["points"], amount)
        self.assertEqual(self.fetch.call_count, 3)
        self.assertFalse(Inventory.objects.exists())

    def test_legacy_points_match_stats_without_creating_a_balance_on_read(self):
        CodeforcesSync.objects.create(student=self.student, handle="old_handle", bonus={"points": 109})
        before = CodeforcesSync.objects.values().get()
        for _ in range(2):
            self.assertEqual(self.client.get(URL).json()["points"], 10)
            self.assertEqual(self.client.get("/api/game/stats/").json()["points"], 10)
        self.assertEqual(CodeforcesSync.objects.values().get(), before)
        self.assertFalse(StudentStats.objects.exists())
        self.assertFalse(StepBalance.objects.exists())
        self.assertFalse(Inventory.objects.exists())
        self.fetch.assert_not_called()

    def test_rewards_show_remaining_points_even_after_spending_the_last_one(self):
        CodeforcesSync.objects.create(student=self.student, handle="pilot", bonus={"points": 109})
        stats_url = "/api/game/stats/"
        for revision, expected in enumerate((5, 0)):
            response = self.client.post(
                stats_url, {"stat": "strength", "revision": revision}, content_type="application/json",
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["points"], expected)
            before = StudentStats.objects.values().get()
            points = self.client.get(URL).json()["points"]
            self.assertIs(type(points), int)
            self.assertEqual(points, expected)
            self.assertEqual(points, self.client.get(stats_url).json()["points"])
            self.assertEqual(StudentStats.objects.values().get(), before)
        self.assertEqual(CodeforcesSync.objects.get().bonus, {"points": 109})
        self.fetch.assert_not_called()

    @patch("expeditions.rewards.timezone.now", return_value=NOW)
    def test_command_only_processes_completed_days_and_never_repeats_success(self, clock):
        clock.return_value = NOW - timedelta(seconds=1)
        call_command("sync_solutions")
        self.fetch.assert_not_called()
        clock.return_value = datetime(2026, 12, 9, 20, tzinfo=UTC)
        call_command("sync_solutions")
        clock.return_value = NOW + timedelta(hours=1)
        call_command("sync_solutions")
        self.fetch.assert_called_once_with("pilot", 1)
        state = self.client.get(URL).json()
        self.assertEqual((state["steps"], state["multiplier_tenths"]), (1, 11))
        self.assertEqual(state["settled_day"], YESTERDAY.date().isoformat())
        self.assertEqual(state["last_sync"], "2026-12-10T00:00:00+04:00")
        self.assertEqual(state["earned"], 1)

    @patch("expeditions.rewards.timezone.now", return_value=NOW)
    def test_public_submissions_to_balance_and_development_points(self, clock):
        def row(pk, index, verdict="OK", submitted=YESTERDAY):
            return {
                "id": pk, "creationTimeSeconds": int(submitted.timestamp()),
                "problem": {"contestId": 123, "index": index}, "verdict": verdict,
            }

        rows = [row(5, "D", submitted=NOW), row(4, "C", "WRONG_ANSWER"), row(3, "B"), row(2, "A"), row(1, "A")]
        response = BytesIO(json.dumps({"status": "OK", "result": rows}).encode())
        self.fetch.side_effect = fetch_page
        with patch("expeditions.codeforces.urlopen", return_value=response) as http:
            call_command("sync_solutions")
            call_command("sync_solutions")
            state = self.client.get(URL).json()
            stats = self.client.get("/api/game/stats/").json()
        http.assert_called_once()
        self.assertEqual((state["yesterday"], state["earned"], state["steps"], state["points"]), (2, 2, 2, 2))
        self.assertEqual(state["points"], stats["points"])

    @patch("expeditions.rewards.timezone.now", return_value=NOW)
    def test_start_in_the_afternoon_and_second_restart(self, clock):
        clock.return_value = NOW + timedelta(days=6, hours=16)
        self.fetch.return_value = [entry("today", NOW + 6 * DAY), entry("B", NOW + 5 * DAY), entry("A")]
        call_command("sync_solutions")
        call_command("sync_solutions")
        self.fetch.assert_called_once_with("pilot", 1)
        state = self.client.get(URL).json()
        self.assertEqual(state["settled_day"], (NOW + 5 * DAY).date().isoformat())
        self.assertEqual((state["steps"], state["earned"], state["yesterday"]), (2, 1, 1))

    @patch("expeditions.rewards.timezone.now", return_value=NOW)
    def test_watch_wakes_after_several_midnights_and_rebuilds_queue(self, clock):
        class StopWorker(Exception):
            pass

        def wake(seconds):
            if clock.return_value == NOW:
                clock.return_value += timedelta(days=5, hours=11)
            else:
                raise StopWorker

        self.fetch.side_effect = [[entry("A")], [entry("B", NOW + DAY), entry("C", NOW + 4 * DAY)]]
        with patch("expeditions.management.commands.sync_solutions.pause", side_effect=wake):
            with self.assertRaises(StopWorker):
                call_command("sync_solutions", watch=True)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(StepBalance.objects.get().steps, 3)
        self.assertEqual(schedule(NOW + 5 * DAY), [])

    @patch("expeditions.rewards.timezone.now", return_value=NOW)
    def test_a_night_failure_is_retried_after_one_am(self, clock):
        clock.return_value += timedelta(minutes=59)
        self.fetch.side_effect = [CodeforcesError("Сеть."), [entry("A")]]

        def advance(seconds):
            clock.return_value += timedelta(seconds=seconds)

        with patch("expeditions.management.commands.sync_solutions.pause", side_effect=advance):
            Command(stderr=StringIO()).run_queue(NOW, watch=True)
        self.assertEqual(timezone.now(), NOW + timedelta(minutes=61))
        self.assertEqual(StepBalance.objects.get().steps, 1)

    @patch("expeditions.rewards.timezone.now", return_value=NOW)
    def test_watch_spreads_students_and_retries_with_stable_slots_after_restart(self, clock):
        other = student("second")
        User.objects.create_user(username="guest", role=Role.objects.get(code="GUEST"), date_joined=YESTERDAY)
        inactive = student("inactive")
        User.objects.filter(pk=inactive.pk).update(is_active=False)
        self.assertEqual(schedule(NOW), [(NOW, self.student.pk), (NOW + SPREAD / 2, other.pk)])
        self.fetch.side_effect = [CodeforcesError("Сбой"), [entry("A")], []]
        times = []

        def advance(seconds):
            times.append(seconds)
            clock.return_value += timedelta(seconds=seconds)

        with patch("expeditions.management.commands.sync_solutions.pause", side_effect=advance):
            Command(stderr=StringIO()).run_queue(NOW, watch=True)
        self.assertEqual([args[0][0] for args in self.fetch.call_args_list], ["pilot", "pilot", "second"])
        self.assertEqual(times[0], 120)
        self.assertEqual(timezone.now(), NOW + SPREAD / 2)
        self.assertEqual(schedule(NOW), [])
