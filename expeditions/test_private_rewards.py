from datetime import timedelta
from io import StringIO
from unittest.mock import call, patch

from django.core.management import call_command
from django.test import TestCase

from .models import AutomaticGrant, CodeforcesSolve, CodeforcesSync, Membership, StudyGroup
from .rewards import DAY, INTERVAL, WINDOW, status, sync
from .test_rewards import NOON, NOW, entry, student


class PrivateRewardsTests(TestCase):
    def setUp(self):
        self.player = student("One")
        self.clock = self.enterContext(patch("expeditions.rewards.timezone.now", return_value=NOW))
        self.fetch = self.enterContext(patch("expeditions.rewards.fetch_page", return_value=[]))

    def test_both_sources_share_problem_keys_daily_bonus_and_grants(self):
        common = entry("900001/A")
        later = NOON + timedelta(hours=1)
        self.fetch.return_value = [common, entry("42/B")]
        private = {"one": [common, entry("900001/A", later), entry("900001/B")]}
        sync(self.player.pk, private=private)
        self.assertEqual(dict(CodeforcesSolve.objects.values_list("problem", "accepted_at")), {
            "900001/A": later, "42/B": NOON, "900001/B": NOON,
        })
        self.clock.return_value += DAY
        self.fetch.return_value = [entry(f"42/{i}", NOON + DAY) for i in range(5)]
        private["one"] += [entry(f"900001/{i}", NOON + DAY) for i in range(5)]
        sync(self.player.pk, private=private)
        sync(self.player.pk, private=private)
        state = status(self.player)
        self.assertEqual((state["solved"], state["yesterday"], state["streak"]), (13, 10, 2))
        self.assertEqual((state["earned"], state["steps"], state["points"]), (11, 14, 14))
        grants = AutomaticGrant.objects.filter(source="CODEFORCES").values_list("resource", "amount")
        self.assertCountEqual(grants, [("STEPS", 3), ("POINTS", 3), ("STEPS", 11), ("POINTS", 11)])

    def test_only_matching_handle_case_insensitive_and_only_ok(self):
        private = {
            "one": [entry("900001/A"), entry("900001/B", verdict="WRONG_ANSWER")],
            "two": [entry("900001/C"), entry("900001/D")],
        }
        for player, expected in (
            (self.player, {"900001/A"}), (student("Two"), {"900001/C", "900001/D"}), (student("three"), set()),
        ):
            sync(player.pk, private=private)
            self.assertEqual(status(player)["solved"], len(expected))
            self.assertSetEqual(set(player.codeforces_solves.values_list("problem", flat=True)), expected)
            self.clock.return_value += INTERVAL

    @patch("expeditions.rewards.PAGE_SIZE", 2)
    def test_private_results_enter_only_after_last_public_page(self):
        self.fetch.side_effect = [[entry("42/A"), entry("42/B")], [entry("42/C")]]
        private = {"one": [entry("900001/A"), entry("42/C")]}
        sync(self.player.pk, private=private)
        record = CodeforcesSync.objects.get(student=self.player)
        self.assertTrue(record.pending)
        self.assertSetEqual(set(record.staged["days"][NOON.date().isoformat()]), {"42/A", "42/B"})
        self.assertFalse(AutomaticGrant.objects.exists())
        self.assertFalse(CodeforcesSolve.objects.exists())
        self.clock.return_value += INTERVAL
        sync(self.player.pk, private=private)
        self.assertEqual(self.fetch.call_args_list, [call("One", 1), call("One", 3)])
        self.assertEqual(status(self.player)["earned"], 4)

    def test_membership_and_midnight_boundaries(self):
        group = StudyGroup.objects.create(name="Лес")
        member = Membership.objects.create(group=group, student=self.player)
        Membership.objects.filter(pk=member.pk).update(created_at=NOON)
        private = {"one": [
            entry("900001/A", NOON - timedelta(seconds=1)), entry("900001/B", NOON),
            entry("900001/C", NOW - timedelta(seconds=1)), entry("900001/D", NOW),
        ]}
        sync(self.player.pk, private=private)
        self.assertSetEqual(set(CodeforcesSolve.objects.values_list("problem", flat=True)), {"900001/B", "900001/C"})
        self.clock.return_value += DAY
        sync(self.player.pk, private=private)
        state = status(self.player)
        self.assertEqual((state["solved"], state["earned"], state["streak"]), (3, 1, 2))

    def test_repeat_window_uses_submission_time_across_sources(self):
        self.fetch.return_value = [entry("900001/A"), entry("900001/B")]
        sync(self.player.pk)
        self.fetch.return_value = []
        self.clock.return_value += WINDOW
        sync(self.player.pk, private={"one": [
            entry("900001/A", NOON + WINDOW), entry("900001/B", NOON + WINDOW + timedelta(seconds=1)),
        ]})
        state = status(self.player)
        self.assertEqual((state["solved"], state["yesterday"], state["steps"]), (3, 1, 3))
        self.assertEqual(CodeforcesSolve.objects.get(problem="900001/A").accepted_at, NOON + WINDOW)

    def test_private_feed_does_not_pay_manually_imported_solution_again(self):
        sync(self.player.pk)
        call_command(
            "import_contest_solves", str(self.player.pk), "One", "900001", "2026-12-09",
            "A=12:00:00", "--apply", stdout=StringIO(),
        )
        self.clock.return_value += DAY
        sync(self.player.pk, private={"one": [entry("900001/A"), entry("900001/A", NOON + DAY)]})
        state = status(self.player)
        self.assertEqual((state["solved"], state["earned"], state["steps"], state["points"]), (1, 0, 1, 1))
        self.assertCountEqual(AutomaticGrant.objects.values_list("resource", "amount"), [("STEPS", 1), ("POINTS", 1)])
