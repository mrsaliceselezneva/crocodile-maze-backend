import os
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from . import private_contests as private
from .codeforces import CodeforcesError, Credentials, Submission
from .management.commands.sync_solutions import Command
from .models import AutomaticGrant, CodeforcesSync
from .rewards import DAY, INTERVAL, RETRY, status
from .test_rewards import NOON, NOW, entry, student


class ContestQueueTests(TestCase):
    def setUp(self):
        self.user = student("Test")
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        self.enterContext(patch.dict(os.environ, CODEFORCES_GROUPS="", CODEFORCES_CONTESTS="", CODEFORCES_CREDENTIAL_FILE=""))
        self.auth = Credentials("demo", "fixture")
        self.ids = self.enterContext(patch.object(private, "fetch_contest_ids", side_effect=[{100}, {100, 200}]))
        self.page = self.enterContext(patch.object(private, "fetch_contest_page", return_value=[]))
        self.public = self.enterContext(patch("expeditions.rewards.fetch_page", return_value=[]))
        self.enterContext(patch("expeditions.management.commands.sync_solutions.pause", side_effect=self.advance))
        self.stdout = StringIO()

    def advance(self, seconds):
        self.clock.return_value += timedelta(seconds=seconds)

    def run_queue(self):
        with patch.object(private, "credentials", return_value=self.auth):
            Command(stdout=self.stdout, stderr=self.stdout).run_queue(NOW, watch=True)

    def test_only_configured_worker_uses_key_and_incomplete_file_fails_closed(self):
        self.assertIsNone(private.credentials())
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "credentials"
            os.environ["CODEFORCES_CREDENTIAL_FILE"] = str(path)
            for text in (None, "demo", "demo\n\n", "a\nb\nc"):
                if text is not None:
                    path.write_text(text)
                with self.assertRaises(CodeforcesError):
                    private.credentials()
            path.write_text("demo\nfixture\n")
            self.assertEqual(private.credentials(), self.auth)

    def test_one_pass_for_two_players_private_and_group_contests_with_shared_throttle(self):
        other = student("User2")
        os.environ.update(CODEFORCES_GROUPS="club", CODEFORCES_CONTESTS="300 400")
        self.ids.side_effect = [{100}, {100, 200}, {200, 300}]
        self.page.side_effect = [
            [(entry("400/A"), ("TEST",)), (entry("400/B"), ("outsider",))],
            [(entry("300/F"), ("test", "User2")), (entry("300/C", NOW), ("TEST",))],
            [(entry("200/E", verdict="WRONG_ANSWER"), ("User2",))],
        ]
        times = []
        self.public.side_effect = lambda *_: times.append(self.clock.return_value) or [entry("1/X")]
        self.run_queue()
        self.assertEqual(self.ids.call_args_list, [call(None), call(self.auth), call(self.auth, "club")])
        self.assertEqual(self.page.call_args_list, [call(self.auth, cid, 1) for cid in (400, 300, 200)])
        self.assertEqual(times[0], NOW + 6 * INTERVAL)
        self.assertEqual([status(u)["solved"] for u in (self.user, other)], [3, 2])
        self.run_queue()
        self.assertEqual(self.page.call_count, 3)

    @patch.object(private, "PAGE_SIZE", 2)
    def test_pagination_retries_replace_partial_data_without_paying_early(self):
        first = Submission(3, "200/Y", NOON, "OK", None)
        self.ids.side_effect = [{1}, {1, 200}] * 2
        self.page.side_effect = [
            [(first, ("test",)), (entry("200/B"), ("test",))], CodeforcesError("Сбой"),
            [(first, ("test",)), (entry("200/B", verdict="WRONG_ANSWER"), ("test",))],
            [(entry("200/C"), ("test",))],
        ]
        self.run_queue()
        self.assertEqual(self.clock.return_value, NOW + 7 * INTERVAL + RETRY)
        self.assertEqual([args.args[-1] for args in self.page.call_args_list], [1, 3, 1, 3])
        self.assertEqual(status(self.user)["steps"], 2)
        self.public.assert_called_once()

    def test_testing_waits_for_confirmed_verdict(self):
        self.ids.side_effect = [{1}, {1, 2}] * 2
        self.page.side_effect = [
            [(entry("2/A", verdict="TESTING"), ("test",))],
            [(entry("2/A"), ("test",))],
        ]
        self.run_queue()
        self.assertEqual(self.page.call_count, 2)
        self.assertEqual(status(self.user)["solved"], 1)

    def test_one_shot_can_use_first_public_slot_after_private_request(self):
        self.page.return_value = [(entry("200/X"), ("test",))]
        with patch.object(private, "credentials", return_value=self.auth):
            Command(stdout=self.stdout).run_queue(NOW, watch=False)
        self.assertEqual(status(self.user)["solved"], 1)
        self.public.assert_called_once_with("Test", 1)

    def test_outage_catches_up_with_all_private_days_and_skips_repeats(self):
        self.clock.return_value += 5 * DAY
        self.page.return_value = [
            (entry("200/X", NOON + d * DAY), ("Test",)) for d in (5, 1, 0)
        ]
        with patch.object(private, "credentials", return_value=self.auth):
            Command(stdout=self.stdout).run_queue(NOW + 5 * DAY, watch=True)
        state = status(self.user)
        self.assertEqual((state["solved"], state["yesterday"], state["record_days"]), (2, 1, 1))

    def test_check_uses_real_collection_without_settling_balances(self):
        with self.assertRaises(CommandError):
            call_command("sync_solutions", "--check-private")
        self.page.return_value = [(entry("200/A"), ("test",))]
        with patch.object(private, "credentials", return_value=self.auth):
            call_command("sync_solutions", "--check-private", stdout=self.stdout)
        self.assertIn("принятых посылок 1", self.stdout.getvalue())
        self.assertNotIn(self.user.username, self.stdout.getvalue())
        self.public.assert_not_called()
        self.assertFalse(CodeforcesSync.objects.exists())
        self.assertFalse(AutomaticGrant.objects.exists())
