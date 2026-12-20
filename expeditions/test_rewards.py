from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import call, patch

from django.db import connection, connections
from django.test import TestCase
from django.utils import timezone

from users.models import Role, User
from users.testing import RoleTransactionTestCase

from .codeforces import CodeforcesError, Submission
from .group_services import MAX_STEPS
from .models import CodeforcesGate, CodeforcesSolve, CodeforcesSync, Membership, StepBalance, StudyGroup
from .rewards import cleanup, status, sync

NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)


def entry(problem: str, when: datetime = NOW, verdict: str = "OK") -> Submission:
    return Submission(123, problem, when, verdict, 1500)


class RewardTests(TestCase):
    def setUp(self) -> None:
        self.student = User.objects.create_user(username="one", role=Role.objects.get(code="STUDENT"))
        self.group = StudyGroup.objects.create(name="Первая")
        self.member = Membership.objects.create(student=self.student, group=self.group)
        Membership.objects.update(created_at=NOW - timedelta(days=7))
        self.now = self.enterContext(patch("expeditions.rewards.timezone.now", return_value=NOW))
        self.fetch = self.enterContext(patch("expeditions.rewards.fetch_page", return_value=[]))

    def advance(self, **kwargs: int) -> None:
        self.now.return_value += timedelta(**(kwargs or {"seconds": 2}))

    def test_status_is_local_and_no_requests_without_active_student_membership(self) -> None:
        self.assertEqual(status(self.student), {
            "handle": "one", "active": True, "solved": 0, "last_sync": None, "pending": False,
            "retry_after": 0, "error": "", "multiplier_tenths": 10, "remainder_tenths": 0,
            "streak": 0, "today": 0, "record_days": 0,
        })
        User.objects.filter(pk=self.student.pk).update(is_active=False)
        self.assertFalse(sync(self.student)["active"])
        User.objects.filter(pk=self.student.pk).update(is_active=True, role=Role.objects.get(code="ADMIN"))
        self.assertFalse(sync(self.student)["active"])
        User.objects.filter(pk=self.student.pk).update(role=self.student.role)
        self.member.delete()
        self.assertFalse(sync(self.student)["active"])
        self.assertFalse(CodeforcesSync.objects.exists())
        self.assertFalse(CodeforcesGate.objects.exists())
        self.fetch.assert_not_called()

    def test_window_verdict_rechecks_bonus_and_duplicate_protection(self) -> None:
        boundary = NOW - timedelta(hours=72)
        self.fetch.return_value = [
            entry("future", NOW + timedelta(hours=1)), entry("1/A"), entry("1/B", NOW, "TESTING"),
            entry("1/C", NOW, "WRONG_ANSWER"), entry("1/A", NOW - timedelta(minutes=5)),
            entry("2/A", boundary), entry("2/B", boundary - timedelta(seconds=1)),
        ]
        first = sync(self.student)
        self.assertEqual(first["last_sync"], NOW)
        self.assertEqual((first["solved"], first["today"]), (2, 1))
        self.assertEqual(StepBalance.objects.get().steps, 2)
        self.assertEqual(set(CodeforcesSolve.objects.values_list("problem", flat=True)), {"1/A", "2/A"})
        self.advance()
        self.fetch.return_value = [entry("1/A"), entry("1/B"), entry("1/C", NOW, "WRONG_ANSWER")]
        second = sync(self.student)
        self.assertEqual((second["solved"], second["today"]), (3, 2))
        self.advance()
        self.assertEqual(sync(self.student)["solved"], 3)
        self.assertEqual(StepBalance.objects.get().steps, 3)
        self.assertEqual(self.fetch.call_args_list, [call("one", 1)] * 3)

    def test_earliest_current_membership_and_discard_context_changed_during_http(self) -> None:
        joined = NOW - timedelta(hours=1)
        Membership.objects.update(created_at=joined)
        Membership.objects.create(student=self.student, group=StudyGroup.objects.create(name="Вторая"))
        self.fetch.return_value = [entry("1/A", joined), entry("1/B", joined - timedelta(seconds=1))]
        self.assertEqual(sync(self.student)["solved"], 1)
        self.advance()

        def leave_first_group(*args):
            self.member.delete()
            return [entry("1/C", joined)]

        self.fetch.side_effect = leave_first_group
        self.assertEqual(sync(self.student)["solved"], 1)
        self.advance()
        self.fetch.side_effect = None
        self.fetch.return_value = [entry("1/D"), entry("1/C", joined)]
        self.assertEqual(sync(self.student)["solved"], 2)
        self.assertEqual(set(CodeforcesSolve.objects.values_list("problem", flat=True)), {"1/A", "1/D"})

    def test_handle_change_invalidates_cursor_and_inflight_response(self) -> None:
        self.enterContext(patch("expeditions.rewards.PAGE_SIZE", 1))
        self.fetch.return_value = [entry("1/A")]
        self.assertTrue(sync(self.student)["pending"])
        self.advance()

        def rename(*args):
            User.objects.filter(pk=self.student.pk).update(username="renamed")
            return [entry("1/B")]

        self.fetch.side_effect = rename
        result = sync(self.student)
        self.assertEqual((result["handle"], result["solved"], result["pending"]), ("renamed", 1, False))
        self.advance()
        self.fetch.side_effect = None
        self.fetch.return_value = []
        self.assertEqual(sync(self.student)["solved"], 1)
        self.fetch.assert_called_with("renamed", 1)

    def test_rate_limit_shared_between_users_and_retried_after_two_seconds(self) -> None:
        other = User.objects.create_user(username="two", role=self.student.role)
        Membership.objects.create(student=other, group=self.group)
        self.fetch.return_value = [entry("1/A")]
        self.assertEqual(sync(self.student)["retry_after"], 2)
        result = sync(other)
        self.assertTrue(result["pending"])
        self.assertEqual(result["retry_after"], 2)
        self.assertIsNone(CodeforcesSync.objects.get(student=other).last_attempt)
        self.advance(seconds=1)
        self.assertEqual(sync(other)["retry_after"], 1)
        self.fetch.assert_called_once_with("one", 1)
        self.advance(seconds=1)
        self.assertEqual(sync(other)["solved"], 1)
        self.fetch.assert_called_with("two", 1)
        self.assertEqual(StepBalance.objects.count(), 2)

    def test_failed_page_retried_without_advancing_or_duplicate_payment(self) -> None:
        self.enterContext(patch("expeditions.rewards.PAGE_SIZE", 2))
        self.fetch.side_effect = [
            [entry("1/A"), entry("1/B")],
            CodeforcesError("Нет ответа."),
            [entry("1/B"), entry("1/C")],
            [entry("1/D"), entry("1/E", NOW - timedelta(days=4))],
            [],
        ]
        first = sync(self.student)
        self.assertEqual((first["pending"], first["last_sync"], first["solved"]), (True, None, 2))
        self.advance()
        failed = sync(self.student)
        self.assertEqual((failed["pending"], failed["error"], failed["solved"]), (False, "Нет ответа.", 2))
        self.advance()
        again = sync(self.student)
        self.assertEqual((again["pending"], again["error"], again["solved"]), (True, "", 3))
        self.advance()
        last = sync(self.student)
        self.assertEqual((last["pending"], last["last_sync"], last["solved"]), (False, timezone.now(), 4))
        self.advance()
        self.assertEqual(sync(self.student)["solved"], 4)
        self.assertEqual(self.fetch.call_args_list, [call("one", i) for i in [1, 3, 3, 5, 1]])
        self.assertEqual(StepBalance.objects.get().steps, 4)

    def test_cleanup_keeps_lifetime_total_balance_and_recent_repeat(self) -> None:
        other = User.objects.create_user(username="two", role=self.student.role)
        CodeforcesSolve.objects.create(student=other, problem="2/A", accepted_at=NOW - timedelta(days=4))
        self.fetch.return_value = [entry("1/A", NOW - timedelta(hours=71))]
        self.assertEqual(sync(self.student)["solved"], 1)
        self.advance()
        self.fetch.return_value = [entry("1/A", timezone.now())]
        self.assertEqual(sync(self.student)["solved"], 1)
        self.advance(hours=72)
        self.assertEqual(cleanup(), 1)
        self.assertEqual(CodeforcesSolve.objects.get().student, self.student)
        self.advance()
        self.assertEqual(cleanup(), 1)
        self.assertFalse(CodeforcesSolve.objects.exists())
        self.assertEqual(status(self.student)["solved"], 1)
        self.assertEqual(StepBalance.objects.get().steps, 1)
        self.fetch.return_value = [entry("1/A", timezone.now())]
        self.assertEqual(sync(self.student)["solved"], 2)

    def test_balance_overflow_rolls_back_bonus_and_solution_for_retry(self) -> None:
        StepBalance.objects.create(student=self.student, steps=MAX_STEPS)
        self.fetch.return_value = [entry("1/A")]
        result = sync(self.student)
        self.assertIn("баланс", result["error"])
        self.assertEqual((result["solved"], result["today"]), (0, 0))
        self.assertFalse(CodeforcesSolve.objects.exists())
        StepBalance.objects.update(steps=0)
        self.advance()
        self.assertEqual(sync(self.student)["solved"], 1)
        self.assertEqual(StepBalance.objects.get().steps, 1)

    def test_stalled_response_cannot_overwrite_a_newer_success(self) -> None:
        def stalled(*args):
            self.advance(seconds=3)
            self.assertTrue(sync(self.student)["pending"])
            self.fetch.assert_called_once()
            self.advance(seconds=15)
            self.fetch.side_effect = None
            self.fetch.return_value = [entry("1/B")]
            self.assertEqual(sync(self.student)["solved"], 1)
            return [entry("1/A")]

        self.fetch.side_effect = stalled
        result = sync(self.student)
        self.assertEqual((result["solved"], result["pending"]), (1, False))
        self.assertEqual(CodeforcesSolve.objects.get().problem, "1/B")
        self.assertEqual(StepBalance.objects.get().steps, 1)


class ConcurrentRewardTests(RoleTransactionTestCase):
    @patch("expeditions.rewards.timezone.now", return_value=NOW)
    def test_two_workers_share_first_slot_and_http_runs_outside_transactions(self, clock) -> None:
        role, _ = Role.objects.get_or_create(code=Role.Code.STUDENT)
        group = StudyGroup.objects.create(name="Первая")
        students = [User.objects.create_user(username=f"user{i}", role=role) for i in range(2)]
        for student in students:
            Membership.objects.create(student=student, group=group)
        barrier = Barrier(2)

        def fetch(*args):
            self.assertFalse(connection.in_atomic_block)
            return [entry("1/A")]

        def run(student):
            try:
                barrier.wait(timeout=5)
                return sync(student)
            finally:
                connections.close_all()

        with patch("expeditions.rewards.fetch_page", side_effect=fetch) as mocked:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(run, students))
            mocked.assert_called_once()
        self.assertEqual(sorted(row["pending"] for row in results), [False, True])
        self.assertEqual(StepBalance.objects.get().steps, 1)
        self.assertEqual(CodeforcesGate.objects.count(), 1)
