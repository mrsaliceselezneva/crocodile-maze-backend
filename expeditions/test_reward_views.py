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
from .models import CodeforcesSync, StepBalance
from .test_rewards import NOW, YESTERDAY, entry, student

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
            "handle": "pilot", "active": True, "steps": 0, "coins": 0, "solved": 0,
            "yesterday": 0, "earned": None, "settled_day": None, "last_sync": None, "pending": False,
            "error": "", "multiplier_tenths": 10, "remainder_tenths": 0, "streak": 0, "record_days": 0,
        })
        self.assertFalse(Inventory.objects.exists())
        self.assertFalse(CodeforcesSync.objects.exists())
        self.assertEqual(self.client.post(URL + "sync/", {}).status_code, 404)
        self.assertEqual(self.client.post(URL, {}).status_code, 405)
        self.assertEqual(Client().get(URL).status_code, 401)
        for code in ("ADMIN", "GUEST", "TEACHER"):
            user = User.objects.create_user(username=code, role=Role.objects.get(code=code))
            self.assertEqual(bearer_client(user).get(URL).status_code, 403)
        self.fetch.assert_not_called()

    def test_step_and_gold_balances_are_personal(self):
        other = student("other")
        for user, amount in ((self.student, 7), (other, 12)):
            Inventory.objects.create(owner=user, coins=amount)
            StepBalance.objects.create(student=user, steps=amount + 1)
        state = self.client.get(URL).json()
        self.assertEqual((state["steps"], state["coins"]), (8, 7))
        self.fetch.assert_not_called()

    @patch("expeditions.rewards.timezone.now", return_value=NOW)
    def test_command_does_not_repeat_success_or_run_outside_window(self, clock):
        clock.return_value = NOW - timedelta(seconds=1)
        call_command("sync_solutions")
        clock.return_value = NOW + timedelta(hours=1)
        call_command("sync_solutions")
        self.fetch.assert_not_called()
        clock.return_value = datetime(2026, 12, 9, 20, tzinfo=UTC)
        call_command("sync_solutions")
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
        self.assertEqual((state["yesterday"], state["earned"], state["steps"], stats["points"]), (2, 2, 2, 2))

    @patch("expeditions.rewards.timezone.now", return_value=NOW)
    def test_watch_spreads_students_and_retries_with_stable_slots_after_restart(self, clock):
        other = student("second")
        User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        inactive = student("inactive")
        User.objects.filter(pk=inactive.pk).update(is_active=False)
        self.assertEqual(schedule(NOW), [(NOW, self.student.pk), (NOW + SPREAD / 2, other.pk)])
        self.fetch.side_effect = [CodeforcesError("Сбой"), [entry("A")], []]
        times = []

        def advance(seconds):
            times.append(seconds)
            clock.return_value += timedelta(seconds=seconds)

        with patch("expeditions.management.commands.sync_solutions.pause", side_effect=advance):
            Command(stderr=StringIO()).run_night(NOW, watch=True)
        self.assertEqual([args[0][0] for args in self.fetch.call_args_list], ["pilot", "pilot", "second"])
        self.assertEqual(times[0], 120)
        self.assertEqual(timezone.now(), NOW + SPREAD / 2)
        self.assertEqual(schedule(NOW), [])
