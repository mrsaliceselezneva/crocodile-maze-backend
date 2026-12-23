from datetime import datetime
from importlib import import_module
from unittest.mock import patch
from uuid import UUID, uuid4

from django.apps import apps
from django.db import connection
from django.test import Client, TestCase

from core.management_api import StateConflict
from users.testing import bearer_client

from .grants import record_solutions
from .models import (
    AutomaticGrant, CodeforcesSolve, CodeforcesSync, Membership, StepBalance, StepGrant, StudentStats, StudyGroup,
)
from .rewards import DAY, RETRY, sync
from .stats import upgrade
from .steps import daily_steps
from .test_game import assign, start, student
from .test_group_grants import account
from .test_groups import GROUPS, JSON
from .test_rewards import NOON, NOW, entry


class GrantHistoryTests(TestCase):
    def setUp(self):
        self.teacher = account("mentor", "TEACHER")
        self.group = StudyGroup.objects.create(name="Лес", teacher=self.teacher)
        self.player = student("fox", self.group)
        Membership.objects.filter(student=self.player).update(created_at=NOW - 3 * DAY)
        self.client = bearer_client(account("admin", "ADMIN"))
        self.base = f"{GROUPS}{self.group.pk}/"
        self.url = f"{self.base}students/{self.player.pk}/grants/"

    def history(self, **filters):
        response = self.client.get(self.url, filters)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response.headers["Cache-Control"])
        return response.json()

    def test_solutions_by_game_day_with_multiplier_empty_day_and_repeated_sync(self):
        # 7 декабря одна задача, 8-го десять новых с множителем 1,1, 9-го ни одной.
        page = [entry("repeat", NOON - DAY), *(entry(str(n), NOON - DAY) for n in range(10)),
                entry("repeat", NOON - 2 * DAY)]
        with (
            patch("expeditions.rewards.timezone.now", return_value=NOW),
            patch("expeditions.rewards.fetch_page", return_value=page) as fetch,
        ):
            sync(self.player.pk)
            sync(self.player.pk)
        fetch.assert_called_once_with("fox", 1)
        self.assertEqual(StepBalance.objects.get().steps, 12)
        self.assertEqual(StudentStats.objects.get().points, 12)
        self.assertEqual(self.history()["count"], 0)
        self.assertEqual(self.history(source="ALL")["count"], 4)
        for resource in ("POINTS", "STEPS"):
            result = self.history(source="AUTO", resource=resource)
            self.assertEqual(result["count"], 2)
            self.assertCountEqual(
                [(row["amount"], row["detail"]) for row in result["results"]],
                [(1, "За 07.12.2026 · зачтено задач 1"), (11, "За 08.12.2026 · зачтено задач 10")],
            )
            for row in result["results"]:
                self.assertEqual((row["source"], row["resource"]), ("CODEFORCES", resource))
                self.assertEqual(datetime.fromisoformat(row["created_at"]), NOW)
                self.assertIsNone(row["administrator"])
                self.assertIsNone(row["group_id"])
                self.assertIsNone(row["group_name"])

    def test_failure_after_writing_history_rolls_back_both_balances_and_all_rows(self):
        def fail_after_insert(*args, **kwargs):
            record_solutions(*args, **kwargs)
            self.assertEqual(AutomaticGrant.objects.count(), 2)
            raise StateConflict("Сбой записи.")

        with (
            patch("expeditions.rewards.timezone.now", return_value=NOW) as clock,
            patch("expeditions.rewards.fetch_page", return_value=[entry("1/A")]),
        ):
            with patch("expeditions.rewards.record_solutions", side_effect=fail_after_insert):
                self.assertTrue(sync(self.player.pk).error)
            for model in (StepBalance, StudentStats, CodeforcesSolve, AutomaticGrant):
                self.assertFalse(model.objects.exists())
            clock.return_value += RETRY
            self.assertFalse(sync(self.player.pk).error)
        self.assertEqual(StudentStats.objects.get().points, 1)
        self.assertEqual(StepBalance.objects.get().steps, 1)
        self.assertEqual(self.history(source="AUTO")["count"], 2)

    def test_mixed_history_orders_before_pagination_and_keeps_unknown_dates_last(self):
        data = {"student_id": self.player.pk, "resource": "POINTS", "amount": 4, "request_id": str(UUID(int=2))}
        for _ in range(2):
            self.assertEqual(self.client.post(self.base + "steps/", data, content_type=JSON).status_code, 200)
        issued = StepGrant.objects.get().created_at
        other = student("other", self.group)
        for key, when, owner, resource in [
            (1, issued, self.player, "POINTS"), (3, issued, self.player, "POINTS"),
            (4, None, self.player, "POINTS"), (5, issued, other, "POINTS"), (6, issued, self.player, "STEPS"),
        ]:
            AutomaticGrant.objects.create(
                request_id=UUID(int=key), student=owner, resource=resource, source="CODEFORCES",
                created_at=when, amount=key, detail="Задачи",
            )
        self.assertEqual(self.history(), self.history(source="MANUAL"))
        manual, = self.history()["results"]
        self.assertEqual((manual["source"], manual["administrator"], manual["detail"]), ("MANUAL", "admin", ""))
        self.assertEqual(self.history(source="ALL")["count"], 5)
        self.assertEqual(self.history(source="AUTO", resource="POINTS")["count"], 3)
        for page, keys in [(1, [3, 2]), (2, [1, 4]), (3, [])]:
            result = self.history(source="ALL", resource="POINTS", page=page, page_size=2)
            self.assertEqual(result["count"], 4)
            self.assertEqual([UUID(row["request_id"]).int for row in result["results"]], keys)
            if page == 2:
                self.assertIsNone(result["results"][-1]["created_at"])

    def test_start_and_dexterity_show_actual_credit_once_across_groups(self):
        other = StudyGroup.objects.create(name="Озеро")
        Membership.objects.create(student=self.player, group=other)
        game = assign(other)
        player = bearer_client(self.player)
        for _ in range(2):
            self.assertEqual(start(player, game).json()["steps"], 1)
        StudentStats.objects.create(student=self.player, dexterity=9, points=10)
        with patch("expeditions.stats.timezone.now", return_value=NOW):
            upgrade(self.player, "dexterity", 0)
        for _ in range(2):
            daily_steps((NOW + 2 * DAY).date())
        self.assertEqual(StepBalance.objects.get().steps, 4)
        rows = self.history(source="AUTO", resource="STEPS")["results"]
        self.assertCountEqual([(r["source"], r["amount"]) for r in rows],
                              [("START", 1), ("DEXTERITY", 1), ("DEXTERITY", 2)])
        first = next(r for r in rows if r["source"] == "START")
        self.assertEqual((first["group_id"], first["group_name"]), (other.pk, other.name))
        self.assertIn(game.maze_code, first["detail"])
        catch_up = next(r for r in rows if r["amount"] == 2)
        self.assertIn("11.12.2026 — 12.12.2026", catch_up["detail"])
        self.assertEqual(self.history(source="ALL", resource="POINTS")["count"], 0)

    def test_restoring_previous_solutions_splits_last_day_without_reissuing_spent_points(self):
        day = (NOW - DAY).date()
        bonus = {"points": 129, "earned": 3, "days": {str(day.toordinal()): 3}}
        CodeforcesSync.objects.create(student=self.player, handle="fox", settled_day=day, last_sync=NOW, bonus=bonus)
        StudentStats.objects.create(student=self.player, points=2)
        StepBalance.objects.create(student=self.player, steps=1)
        migration = import_module("expeditions.migrations.0031_restore_grant_history")
        for _ in range(2):
            migration.restore_history(apps, connection.schema_editor())
        for resource in ("STEPS", "POINTS"):
            latest, earlier = self.history(resource=resource, source="AUTO")["results"]
            self.assertEqual((latest["amount"], earlier["amount"]), (3, 9))
            self.assertIn("09.12.2026", latest["detail"])
            self.assertIsNone(earlier["created_at"])
        self.assertEqual(StudentStats.objects.get().points, 2)
        self.assertEqual(StepBalance.objects.get().steps, 1)
        self.assertEqual(CodeforcesSync.objects.get().bonus, bonus)

    def test_automatic_history_requires_admin_and_current_membership(self):
        start(bearer_client(self.player), assign(self.group))
        self.assertEqual(self.history(source="AUTO")["count"], 1)
        for source in ("AUTO", "ALL"):
            self.assertEqual(Client().get(self.url, {"source": source}).status_code, 401)
            for user in (self.teacher, self.player):
                self.assertEqual(bearer_client(user).get(self.url, {"source": source}).status_code, 403)
        for query in ("source=CODEFORCES", "source=ALL&source=MANUAL", "source="):
            self.assertEqual(self.client.get(self.url + "?" + query).status_code, 400)
        self.group.memberships.filter(student=self.player).delete()
        self.assertEqual(self.client.get(self.url, {"source": "AUTO"}).status_code, 404)

    def test_teacher_correction_shows_in_admin_history_beside_automatic_credit(self):
        teacher = bearer_client(self.teacher)
        with (
            patch("expeditions.rewards.timezone.now", return_value=NOW),
            patch("expeditions.rewards.fetch_page", return_value=[entry("1/A")]),
        ):
            sync(self.player.pk)
        data = {"student_id": self.player.pk, "resource": "POINTS", "amount": -1, "request_id": str(uuid4())}
        response = teacher.post(self.base + "steps/", data, content_type=JSON)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["students"][0]["points"], 0)
        for source in ("ALL", "AUTO", "MANUAL"):
            self.assertEqual(teacher.get(self.url, {"source": source, "resource": "POINTS"}).status_code, 403)
        manual, = self.history(source="MANUAL", resource="POINTS")["results"]
        self.assertEqual(manual["request_id"], data["request_id"])
        self.assertEqual((manual["amount"], manual["administrator"], manual["group_id"]),
                         (-1, self.teacher.username, self.group.pk))
        automatic, = self.history(source="AUTO", resource="POINTS")["results"]
        self.assertEqual((automatic["source"], automatic["amount"]), ("CODEFORCES", 1))
        self.assertCountEqual(self.history(source="ALL", resource="POINTS")["results"], [manual, automatic])
        self.assertEqual(self.history(source="ALL", resource="STEPS")["count"], 1)
        self.assertEqual(StepBalance.objects.get().steps, 1)
