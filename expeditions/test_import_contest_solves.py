from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from .models import AutomaticGrant, CodeforcesSolve, CodeforcesSync, Membership, StepBalance, StudentStats, StudyGroup
from .rewards import DAY, status, sync
from .test_rewards import NOON, NOW, entry, student


class ImportContestSolvesTests(TestCase):
    def setUp(self):
        self.player = student("one", joined=NOW - 5 * DAY)
        self.clock = self.enterContext(patch("expeditions.rewards.timezone.now", return_value=NOW))
        self.fetch = self.enterContext(patch("expeditions.rewards.fetch_page", return_value=[]))

    def run_import(self, day="2026-12-09", *, handle="one", apply=True):
        call_command(
            "import_contest_solves", str(self.player.pk), handle, "900001", day, "A=18:00", "B=20:00:05",
            *(["--apply"] if apply else []), stdout=StringIO(),
        )

    def snapshot(self):
        return [
            list(model.objects.filter(student=self.player).order_by("pk").values())
            for model in (CodeforcesSync, CodeforcesSolve, StepBalance, StudentStats, AutomaticGrant)
        ]

    def test_preview_duplicate_and_next_night_do_not_pay_twice(self):
        sync(self.player.pk)
        before = self.snapshot()
        self.run_import(apply=False)
        self.assertEqual(self.snapshot(), before)
        self.run_import()
        self.assertEqual(dict(CodeforcesSolve.objects.values_list("problem", "accepted_at")), {
            "900001/A": NOON.replace(hour=18, second=59),
            "900001/B": NOON.replace(hour=20, second=5),
        })
        state = status(self.player)
        self.assertEqual([state[k] for k in ("steps", "points", "yesterday", "earned", "solved")], [2] * 5)
        self.assertEqual(AutomaticGrant.objects.filter(
            source="CODEFORCES", detail__contains="900001", detail__startswith="Перерасчёт за 09.12.2026",
        ).count(), 2)
        credited = self.snapshot()
        self.run_import()
        self.assertEqual(self.snapshot(), credited)
        self.fetch.assert_called_once()
        self.clock.return_value += DAY
        self.fetch.return_value = [entry("900001/A", NOON + DAY), entry("900001/B", NOON + DAY)]
        sync(self.player.pk)
        state = status(self.player)
        self.assertEqual([state[k] for k in ("steps", "points", "solved", "earned")], [2, 2, 2, 0])
        self.assertCountEqual(AutomaticGrant.objects.values_list("resource", "amount"), [("STEPS", 2), ("POINTS", 2)])

    def test_earlier_import_matches_original_settlement_and_preserves_spending(self):
        reference = student("reference", joined=self.player.date_joined)
        self.fetch.return_value = [
            *[entry(f"2/{i}", NOON) for i in range(7)],
            *[entry(f"1/{i}", NOON - DAY) for i in range(9)],
        ]
        sync(self.player.pk)
        StepBalance.objects.filter(student=self.player).update(steps=3)
        StudentStats.objects.filter(student=self.player).update(points=1)
        self.clock.return_value += timedelta(seconds=2)
        self.fetch.return_value += [
            entry("900001/B", NOON.replace(hour=20, second=5) - 2 * DAY),
            entry("900001/A", NOON.replace(hour=18) - 2 * DAY),
        ]
        sync(reference.pk)
        self.run_import("2026-12-07")
        actual, expected = status(self.player), status(reference)
        for key in ("solved", "earned", "yesterday", "streak", "record_days", "multiplier_tenths", "remainder_tenths"):
            self.assertEqual(actual[key], expected[key], key)
        # За 7 декабря добавилось 2 шага, за 9 декабря с учётом переноса ещё 2.
        self.assertEqual((expected["steps"], actual["steps"], actual["points"]), (20, 7, 5))
        grants = AutomaticGrant.objects.filter(student=self.player, source="CODEFORCES")
        for resource in ("STEPS", "POINTS"):
            self.assertEqual(sum(grants.filter(resource=resource).values_list("amount", flat=True)), 20)

    def test_one_problem_before_membership_rejects_entire_batch(self):
        group = StudyGroup.objects.create(name="Лес")
        membership = Membership.objects.create(student=self.player, group=group)
        Membership.objects.filter(pk=membership.pk).update(created_at=NOON.replace(hour=19))
        sync(self.player.pk)
        before = self.snapshot()
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertEqual(self.snapshot(), before)

    def test_failed_write_rolls_back_balances_journal_and_series(self):
        sync(self.player.pk)
        before = self.snapshot()
        with patch("expeditions.management.commands.import_contest_solves.save_solve_keys", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.run_import()
        self.assertEqual(self.snapshot(), before)

    def test_inconsistent_old_payout_is_not_credited_again(self):
        sync(self.player.pk)
        record = CodeforcesSync.objects.get(student=self.player)
        record.bonus["points"] += 1
        record.save()
        before = self.snapshot()
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertEqual(self.snapshot(), before)

    def test_multiple_ok_same_task_restore_streak_only_once(self):
        self.fetch.return_value = [entry("42/F", NOON - DAY)]
        sync(self.player.pk)
        self.assertEqual(status(self.player)["streak"], 0)
        call_command(
            "import_contest_solves", str(self.player.pk), "one", "900001", "2026-12-09",
            "A=23:45:16", "A=00:01", "--apply", stdout=StringIO(),
        )
        state = status(self.player)
        self.assertEqual((state["streak"], state["record_days"], state["solved"], state["earned"]), (2, 2, 2, 1))
        key = CodeforcesSolve.objects.get(student=self.player, problem="900001/A")
        self.assertEqual(key.accepted_at, NOON.replace(hour=23, minute=45, second=16))

    def test_wrong_handle_date_or_unfinished_sync_cannot_change_balances(self):
        sync(self.player.pk)
        for args in ({"handle": "other"}, {"day": "2026-12-06"}, {"day": "2026-12-10"}):
            with self.subTest(args=args):
                before = self.snapshot()
                with self.assertRaises(CommandError):
                    self.run_import(**args)
                self.assertEqual(self.snapshot(), before)
        for pending, token in ((True, None), (False, uuid4())):
            CodeforcesSync.objects.filter(student=self.player).update(pending=pending, token=token)
            before = self.snapshot()
            with self.assertRaises(CommandError):
                self.run_import()
            self.assertEqual(self.snapshot(), before)
