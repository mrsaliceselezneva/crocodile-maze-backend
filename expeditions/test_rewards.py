from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import call, patch

from django.db import connection, connections
from django.test import TestCase, skipUnlessDBFeature
from django.utils import timezone

from config.game_time import GAME_ZONE
from core.management_api import StateConflict
from users.models import Role, User
from users.testing import RoleTransactionTestCase

from .codeforces import CodeforcesError, Submission, UnknownHandle
from .formula import rewards_for
from .group_services import MAX_STEPS
from .models import (
    AutomaticGrant, CodeforcesGate, CodeforcesSolve, CodeforcesSync, Membership, StepBalance, StudentStats, StudyGroup,
)
from .rewards import DAY, DAYTIME_RETRY, RETRY, status, sync
from .stats import upgrade

NOW = datetime(2026, 12, 10, tzinfo=GAME_ZONE)
YESTERDAY = NOW - DAY
NOON = YESTERDAY + timedelta(hours=12)


def entry(problem: str, when: datetime = NOON, verdict: str = "OK") -> Submission:
    return Submission(123, problem, when, verdict, 1500)


def student(name: str, *, joined: datetime = YESTERDAY) -> User:
    role, _ = Role.objects.get_or_create(code=Role.Code.STUDENT)
    return User.objects.create_user(username=name, role=role, date_joined=joined)


class RewardTests(TestCase):
    def setUp(self) -> None:
        self.student = student("one")
        self.now = self.enterContext(patch("expeditions.rewards.timezone.now", return_value=NOW))
        self.fetch = self.enterContext(patch("expeditions.rewards.fetch_page", return_value=[]))

    def advance(self, **kwargs: int) -> None:
        self.now.return_value += timedelta(**(kwargs or {"seconds": 2}))

    def test_only_active_non_guests_with_a_completed_day(self):
        self.now.return_value = NOW - timedelta(seconds=1)
        sync(self.student.pk)
        self.now.return_value = NOW
        User.objects.filter(pk=self.student.pk).update(is_active=False)
        sync(self.student.pk)
        User.objects.filter(pk=self.student.pk).update(is_active=True, role=Role.objects.get(code="GUEST"))
        sync(self.student.pk)
        self.assertFalse(CodeforcesSync.objects.exists())
        self.assertFalse(CodeforcesGate.objects.exists())
        self.fetch.assert_not_called()

    def test_teacher_and_admin_catch_up_from_registration_like_students(self):
        joined = NOON - 3 * DAY
        self.fetch.return_value = [
            entry("too-early", joined - timedelta(seconds=1)), entry("A", joined + DAY),
            entry("B", joined + 2 * DAY), entry("B"), entry("today", NOW),
        ]
        for code in ("TEACHER", "ADMIN"):
            user = User.objects.create_user(username=code, role=Role.objects.get(code=code), date_joined=joined)
            sync(user.pk)
            sync(user.pk)
            self.advance()
            state = status(user)
            self.assertEqual((state["streak"], state["record_days"], state["solved"]), (0, 2, 2))
            self.assertEqual((state["steps"], state["points"], state["earned"]), (2, 2, 0))
            self.assertEqual((state["multiplier_tenths"], state["remainder_tenths"]), (11, 1))
            self.assertEqual(AutomaticGrant.objects.filter(student=user, group=None).count(), 4)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertFalse(StepBalance.objects.filter(student=self.student).exists())
        self.assertFalse(StudentStats.objects.filter(student=self.student).exists())

    def test_role_changes_keep_the_dragon_and_continue_existing_rewards(self):
        def settle_as(role, problems, day):
            User.objects.filter(pk=self.student.pk).update(role=Role.objects.get(code=role))
            self.fetch.return_value = [entry(problem, NOON + day * DAY) for problem in problems]
            sync(self.student.pk)
            self.advance(days=1)

        settle_as("STUDENT", ["A"], 0)
        settle_as("TEACHER", ["B", "C", "D"], 1)
        self.assertEqual((StepBalance.objects.get().steps, StudentStats.objects.get().points), (4, 4))
        settle_as("STUDENT", ["E"], 2)
        state = status(self.student)
        self.assertEqual((state["streak"], state["record_days"]), (3, 3))
        self.assertEqual((state["steps"], state["points"], state["remainder_tenths"]), (5, 5, 5))
        self.assertEqual(state["multiplier_tenths"], 13)

    def test_role_change_during_http_discards_page_even_with_unchanged_start(self):
        def promote(*args):
            User.objects.filter(pk=self.student.pk).update(role=Role.objects.get(code="TEACHER"))
            return [entry("A")]

        self.fetch.side_effect = promote
        self.assertIsNotNone(sync(self.student.pk).retry_at)
        self.assertIsNone(CodeforcesSync.objects.get().settled_day)
        self.assertFalse(StepBalance.objects.exists())
        self.assertFalse(CodeforcesSolve.objects.exists())

    def test_previous_calendar_day_only_and_success_survives_restart(self):
        self.fetch.return_value = [
            entry("today", NOW), entry("1/A", NOW - timedelta(seconds=1)),
            entry("1/A"), entry("1/B", NOW, "TESTING"), entry("1/C", NOON, "WRONG_ANSWER"),
            entry("2/A", YESTERDAY), entry("2/B", YESTERDAY - timedelta(seconds=1)),
        ]
        sync(self.student.pk)
        self.advance(minutes=45)
        sync(self.student.pk)
        self.fetch.assert_called_once_with("one", 1)
        state = status(self.student)
        self.assertEqual((state["last_sync"], state["settled_day"]), (NOW, YESTERDAY.date()))
        self.assertEqual((state["solved"], state["steps"], state["yesterday"]), (2, 2, 2))
        self.assertEqual((state["streak"], state["multiplier_tenths"]), (1, 11))
        self.assertEqual(set(CodeforcesSolve.objects.values_list("problem", flat=True)), {"1/A", "2/A"})

    def test_first_shifted_night_excludes_the_already_settled_hour_only_once(self):
        # Ученик уже получил шаг за последний час прежних суток. Сами ключи задач
        # могут быть недоступны, поэтому проверяем и независимую границу расчёта.
        bonus = {}
        rewards_for(bonus, [YESTERDAY - DAY], YESTERDAY)
        record = CodeforcesSync.objects.create(
            student=self.student, handle="one", bonus=bonus, solved=1, settled_day=(YESTERDAY - DAY).date(),
        )
        StepBalance.objects.create(student=self.student, steps=1)
        previous_end = datetime(2026, 12, 8, 21, tzinfo=UTC)
        self.fetch.return_value = [
            entry("new", previous_end), entry("paid", previous_end - timedelta(seconds=1)),
            entry("late", previous_end - timedelta(minutes=5), "TESTING"),
        ]
        sync(self.student.pk)
        record.refresh_from_db()
        self.assertEqual(record.settled_day, YESTERDAY.date())
        self.assertEqual(record.bonus["settled_until"], int(NOW.timestamp()))
        self.assertEqual((record.solved, status(self.student)["steps"], StudentStats.objects.get().points), (2, 2, 2))
        self.assertEqual(CodeforcesSolve.objects.get().problem, "new")
        # Уже следующие сутки считаются полностью, с самой полуночи.
        self.advance(days=1)
        self.fetch.return_value = [entry("midnight", NOW)]
        sync(self.student.pk)
        sync(self.student.pk)
        state = status(self.student)
        self.assertEqual((state["solved"], state["steps"], StudentStats.objects.get().points), (3, 3, 3))

    def test_wait_for_late_verdict_without_paying_other_problems_twice(self):
        final = NOW - timedelta(seconds=5)
        self.fetch.side_effect = [
            [entry("A", final, "TESTING"), entry("B")],
            [entry("A", final), entry("B")],
        ]
        self.assertEqual(sync(self.student.pk).retry_at, NOW + RETRY)
        self.assertTrue(status(self.student)["pending"])
        self.assertFalse(StepBalance.objects.exists())
        self.advance(minutes=2)
        sync(self.student.pk)
        self.assertEqual(status(self.student)["steps"], 2)

    def test_changed_verdict_replaces_unsettled_page(self):
        self.fetch.side_effect = [
            [entry("A", NOON, "TESTING"), entry("B")],
            [entry("A"), entry("B", NOON, "WRONG_ANSWER")],
        ]
        self.assertEqual(sync(self.student.pk).retry_at, NOW + RETRY)
        self.assertEqual(CodeforcesSync.objects.get().staged, {"role": "STUDENT"})
        self.advance(minutes=2)
        sync(self.student.pk)
        self.assertEqual(CodeforcesSolve.objects.get().problem, "A")
        self.assertEqual(status(self.student)["earned"], 1)

    def test_unrecognized_handle_is_not_requeued_and_can_be_corrected(self):
        self.fetch.side_effect = UnknownHandle("Уточните хендл.")
        result = sync(self.student.pk)
        self.assertIsNone(result.retry_at)
        self.assertEqual(status(self.student)["error"], "Уточните хендл.")
        self.assertFalse(StepBalance.objects.exists())
        self.advance()
        self.student.username = "@Runner"
        self.student.save(update_fields=["username"])
        self.assertEqual(status(self.student)["error"], "")
        self.fetch.side_effect = None
        self.fetch.return_value = [entry("A")]
        sync(self.student.pk)
        self.fetch.assert_called_with("Runner", 1)
        self.assertEqual(status(self.student)["earned"], 1)
        self.student.username = "new_name"
        self.student.save(update_fields=["username"])
        state = status(self.student)
        self.assertEqual((state["last_sync"], state["settled_day"], state["earned"]), (None, None, None))
        self.assertEqual((state["steps"], state["yesterday"]), (1, 0))
        self.advance(days=1)
        self.fetch.side_effect = UnknownHandle("Уточните хендл.")
        sync(self.student.pk)
        state = status(self.student)
        self.assertEqual(state["error"], "Уточните хендл.")
        self.assertEqual((state["settled_day"], state["earned"], state["yesterday"]), (None, None, 0))
        self.assertEqual(state["steps"], 1)

    def test_multiplier_changes_only_after_settlement_and_manual_steps_are_preserved(self):
        StepBalance.objects.create(student=self.student, steps=7)
        self.fetch.return_value = [entry("A")]
        sync(self.student.pk)
        self.advance(days=1)
        self.assertEqual(status(self.student)["multiplier_tenths"], 11)
        self.fetch.return_value = [entry(str(i), NOW) for i in range(10)]
        sync(self.student.pk)
        state = status(self.student)
        self.assertEqual((state["steps"], state["multiplier_tenths"]), (7 + 1 + 11, 12))
        self.assertEqual(state["earned"], 11)
        self.assertEqual(StudentStats.objects.get().points, 12)
        self.advance(days=1)
        self.fetch.side_effect = CodeforcesError("Сбой.")
        sync(self.student.pk)
        self.assertEqual(status(self.student)["multiplier_tenths"], 12)
        self.advance(minutes=2)
        self.fetch.side_effect = None
        self.fetch.return_value = []
        sync(self.student.pk)
        state = status(self.student)
        self.assertEqual((state["steps"], state["streak"], state["multiplier_tenths"]), (19, 0, 11))
        self.assertEqual(state["earned"], 0)

    def test_points_carry_fractions_and_never_reissue_spent_points(self):
        self.fetch.return_value = [entry("A")]
        sync(self.student.pk)
        self.advance(days=1)
        self.fetch.return_value = [entry(str(i), NOW) for i in range(9)]
        sync(self.student.pk)
        stats = StudentStats.objects.get()
        self.assertEqual((stats.points, stats.revision), (10, 2))
        self.assertEqual(status(self.student)["remainder_tenths"], 9)
        upgraded = upgrade(self.student, "strength", stats.revision)
        self.assertEqual((upgraded["strength"], upgraded["points"]), (2, 5))
        self.advance(days=1)
        self.fetch.return_value = [entry("B", NOW + DAY)]
        sync(self.student.pk)
        sync(self.student.pk)
        stats.refresh_from_db()
        self.assertEqual((stats.points, stats.strength, stats.revision), (7, 2, 4))
        self.assertEqual(StepBalance.objects.get().steps, 12)
        with self.assertRaises(StateConflict):
            upgrade(self.student, "strength", 3)
        upgraded = upgrade(self.student, "max_health", stats.revision)
        self.assertEqual((upgraded["max_health"], upgraded["points"]), (6, 1))
        self.assertEqual(StepBalance.objects.get().steps, 12)

    def test_steps_and_points_are_committed_together_after_retry(self):
        self.fetch.return_value = [entry("A")]
        with patch("expeditions.rewards.credit_points", side_effect=StateConflict("Сбой.")):
            self.assertTrue(sync(self.student.pk).error)
        self.assertFalse(StudentStats.objects.exists())
        self.assertFalse(StepBalance.objects.exists())
        self.assertFalse(CodeforcesSolve.objects.exists())
        self.advance(minutes=2)
        sync(self.student.pk)
        self.assertEqual(StudentStats.objects.get().points, 1)
        self.assertEqual(StepBalance.objects.get().steps, 1)

    def test_legacy_payments_and_duplicate_guard_relative_to_submission_time(self):
        bonus = {}
        rewards_for(bonus, [NOON], NOON)
        CodeforcesSync.objects.create(student=self.student, handle="one", bonus=bonus, solved=1)
        StepBalance.objects.create(student=self.student, steps=1)
        for problem, instant in (
            ("paid", NOON), ("repeat", NOON - 3 * DAY),
            ("new", NOON - 3 * DAY - timedelta(seconds=1)),
        ):
            CodeforcesSolve.objects.create(student=self.student, problem=problem, accepted_at=instant)
        self.fetch.return_value = [entry("paid"), entry("repeat"), entry("new")]
        sync(self.student.pk)
        state = status(self.student)
        self.assertEqual((state["steps"], state["solved"], state["yesterday"]), (2, 2, 2))
        self.assertEqual(StudentStats.objects.get().points, 2)
        self.assertEqual(CodeforcesSolve.objects.get(problem="repeat").accepted_at, NOON)
        self.advance(days=9, hours=12)
        # Первое решение после отключения повторяет уже оплаченную задачу.
        self.fetch.return_value = [entry("paid", NOW)]
        sync(self.student.pk)
        self.assertFalse(CodeforcesSolve.objects.exists())
        self.assertEqual(status(self.student)["steps"], 2)

    def test_earliest_membership_and_registration_for_students_without_groups(self):
        first = Membership.objects.create(student=self.student, group=StudyGroup.objects.create(name="1"))
        Membership.objects.create(student=self.student, group=StudyGroup.objects.create(name="2"))
        Membership.objects.filter(pk=first.pk).update(created_at=NOON)
        other = student("two")
        User.objects.filter(pk=other.pk).update(date_joined=NOON)
        self.fetch.return_value = [entry("1/A"), entry("1/B", NOON - timedelta(seconds=1))]
        for user in (self.student, other):
            sync(user.pk)
            self.assertEqual(status(user)["solved"], 1)
            self.advance()

    def test_handle_change_invalidates_cursor_and_inflight_response(self):
        self.enterContext(patch("expeditions.rewards.PAGE_SIZE", 1))
        self.fetch.return_value = [entry("1/A")]
        sync(self.student.pk)
        self.assertTrue(status(self.student)["pending"])
        self.advance()

        def rename(*args):
            User.objects.filter(pk=self.student.pk).update(username="renamed")
            return [entry("1/B")]

        self.fetch.side_effect = rename
        sync(self.student.pk)
        self.advance()
        self.fetch.side_effect = None
        self.fetch.return_value = []
        sync(self.student.pk)
        self.fetch.assert_called_with("renamed", 1)
        self.assertEqual(status(self.student)["solved"], 0)

    def test_rate_limit_shared_between_users_and_retried_after_two_seconds(self):
        other = student("two")
        self.fetch.return_value = [entry("1/A")]
        sync(self.student.pk)
        self.advance(seconds=1)
        self.assertEqual(sync(other.pk).retry_at, NOW + timedelta(seconds=2))
        self.fetch.assert_called_once_with("one", 1)
        self.advance(seconds=1)
        sync(other.pk)
        self.fetch.assert_called_with("two", 1)
        self.assertEqual(StepBalance.objects.count(), 2)

    def test_resume_failed_page_and_atomic_award_only_after_last_page(self):
        self.enterContext(patch("expeditions.rewards.PAGE_SIZE", 2))
        self.fetch.side_effect = [
            [entry("1/A"), entry("1/B")],
            CodeforcesError("Нет ответа."),
            [entry("1/B"), entry("1/C")],
            [entry("1/D"), entry("1/E", NOW - 4 * DAY)],
        ]
        sync(self.student.pk)
        self.assertTrue(status(self.student)["pending"])
        self.advance()
        result = sync(self.student.pk)
        self.assertEqual((result.retry_at, result.error), (timezone.now() + RETRY, "Нет ответа."))
        self.advance()
        self.assertEqual(sync(self.student.pk).retry_at, result.retry_at)
        self.assertIsNone(status(self.student)["settled_day"])
        self.assertFalse(StepBalance.objects.exists())
        self.assertFalse(CodeforcesSolve.objects.exists())
        self.advance(minutes=2)
        sync(self.student.pk)
        self.assertEqual(status(self.student)["solved"], 0)
        self.advance()
        sync(self.student.pk)
        state = status(self.student)
        self.assertEqual((state["pending"], state["last_sync"], state["solved"]), (False, timezone.now(), 4))
        self.assertEqual(self.fetch.call_args_list, [call("one", i) for i in [1, 3, 3, 5]])
        self.assertEqual(state["steps"], 4)

    def test_next_night_collects_incomplete_day_and_yesterday_in_one_pass(self):
        self.fetch.side_effect = [CodeforcesError("Сбой."), [entry("A", NOW), entry("B")]]
        sync(self.student.pk)
        self.advance(days=1)
        self.assertIsNone(sync(self.student.pk).retry_at)
        self.assertEqual(self.fetch.call_count, 2)
        state = status(self.student)
        self.assertEqual((state["settled_day"], state["steps"], state["streak"]), (NOW.date(), 2, 2))

    def test_many_missed_days_match_daily_processing_with_empty_days_and_repeats(self):
        returning = student("returning")
        for user in (self.student, returning):
            StepBalance.objects.create(student=user, steps=9)
        history = [entry("repeat")]
        self.fetch.return_value = history
        sync(self.student.pk)
        self.advance()
        sync(returning.pk)
        # 35 дней подряд дают постоянный бонус. Затем пропуск и повтор через
        # ровно 72 часа должны одинаково повлиять на оба способа расчёта.
        for day in range(1, 41):
            self.advance(days=1)
            if day != 36:
                history.append(entry(str(day), NOON + day * DAY))
            if day in (3, 4, 8, 39):
                history.append(entry("repeat", NOON + day * DAY))
            sync(self.student.pk)
        self.advance(hours=13)
        history.append(entry("today", NOW + 40 * DAY))
        with patch("expeditions.rewards.fetch_page", return_value=history) as catchup:
            sync(returning.pk)
            self.advance(minutes=5)
            sync(returning.pk)
            catchup.assert_called_once_with("returning", 1)
        daily, restored = status(self.student), status(returning)
        self.assertEqual(restored["record_days"], 36)
        self.assertEqual(restored["streak"], 4)
        self.assertEqual(restored["solved"], 42)
        self.assertEqual(restored["yesterday"], 1)
        for key in ["settled_day", "solved", "steps", "multiplier_tenths", "remainder_tenths",
                    "streak", "record_days", "earned", "yesterday"]:
            self.assertEqual(restored[key], daily[key], key)
        self.assertEqual(StudentStats.objects.get(student=returning).points, daily["steps"] - 9)

    def test_old_cleanup_does_not_make_previous_day_payable_or_repeat_eligible(self):
        self.fetch.return_value = [entry("repeat")]
        sync(self.student.pk)
        CodeforcesSolve.objects.all().delete()
        self.advance(days=8, hours=9)
        self.fetch.return_value = [
            entry("new", NOW + DAY), entry("repeat", NOW), entry("repeat"), entry("also_old"),
        ]
        sync(self.student.pk)
        state = status(self.student)
        self.assertEqual((state["steps"], state["solved"], state["earned"]), (2, 2, 0))

    def test_first_start_after_outage_uses_exact_membership_and_registration_times(self):
        joined = NOON - 8 * DAY
        newcomer = student("newcomer", joined=joined)
        User.objects.filter(pk=self.student.pk).update(date_joined=joined - DAY)
        member = Membership.objects.create(student=self.student, group=StudyGroup.objects.create(name="1"))
        Membership.objects.filter(pk=member.pk).update(created_at=joined)
        self.now.return_value = NOW + timedelta(hours=8)
        self.fetch.return_value = [
            entry("today", NOW), entry("recent"), entry("from", joined), entry("before", joined - timedelta(seconds=1)),
        ]
        for user in (self.student, newcomer):
            sync(user.pk)
            state = status(user)
            self.assertEqual((state["steps"], state["solved"], state["earned"]), (2, 2, 1))
            self.advance()

    def test_daytime_recovery_resumes_pages_and_rolls_back_on_credit_error(self):
        self.enterContext(patch("expeditions.rewards.PAGE_SIZE", 2))
        self.advance(days=8, hours=14)
        self.fetch.side_effect = [
            [entry("A", NOW + 7 * DAY), entry("B", NOW + 5 * DAY)],
            CodeforcesError("Сеть."), [entry("C")], [entry("C")],
        ]
        sync(self.student.pk)
        self.advance()
        self.assertEqual(sync(self.student.pk).retry_at, timezone.now() + DAYTIME_RETRY)
        self.assertIsNone(status(self.student)["settled_day"])
        self.assertFalse(StepBalance.objects.exists())
        self.advance(minutes=15)
        with patch("expeditions.rewards.credit_points", side_effect=StateConflict("Сбой.")):
            self.assertTrue(sync(self.student.pk).error)
        self.assertFalse(StepBalance.objects.exists())
        self.assertFalse(CodeforcesSolve.objects.exists())
        self.assertIsNone(status(self.student)["settled_day"])
        self.advance(minutes=15)
        sync(self.student.pk)
        self.assertEqual(self.fetch.call_args_list, [call("one", i) for i in [1, 3, 3, 3]])
        self.assertEqual((status(self.student)["steps"], StudentStats.objects.get().points), (3, 3))

    def test_midnight_during_http_does_not_close_an_unchecked_day(self):
        def slow_page(*args):
            self.advance(seconds=3)
            return [entry("A")]

        self.now.return_value = NOW + DAY - timedelta(seconds=1)
        self.fetch.side_effect = slow_page
        self.assertIsNotNone(sync(self.student.pk).retry_at)
        self.assertEqual(status(self.student)["settled_day"], YESTERDAY.date())
        self.fetch.side_effect = None
        self.fetch.return_value = [entry("B", NOW), entry("A")]
        sync(self.student.pk)
        state = status(self.student)
        self.assertEqual((state["settled_day"], state["steps"]), (NOW.date(), 2))

    def test_midnight_after_partial_page_restarts_pagination_for_the_new_range(self):
        self.enterContext(patch("expeditions.rewards.PAGE_SIZE", 2))
        self.now.return_value = NOW + timedelta(hours=12)
        self.fetch.side_effect = [
            [entry("A"), entry("B")],
            [entry("C", NOW), entry("A")],
            [entry("B")],
        ]
        sync(self.student.pk)
        self.assertTrue(status(self.student)["pending"])
        self.advance(days=4)
        sync(self.student.pk)
        self.advance()
        sync(self.student.pk)
        self.assertEqual(self.fetch.call_args_list, [call("one", i) for i in [1, 1, 3]])
        self.assertEqual(status(self.student)["steps"], 3)

    def test_balance_overflow_rolls_back_bonus_and_solution_for_retry(self):
        StepBalance.objects.create(student=self.student, steps=MAX_STEPS)
        self.fetch.return_value = [entry("1/A")]
        self.assertIn("баланс", sync(self.student.pk).error)
        self.assertIsNone(status(self.student)["settled_day"])
        self.assertFalse(CodeforcesSolve.objects.exists())
        StepBalance.objects.update(steps=0)
        self.advance(minutes=2)
        sync(self.student.pk)
        self.assertEqual(status(self.student)["steps"], 1)

    def test_stalled_response_cannot_overwrite_a_newer_success(self):
        def stalled(*args):
            self.advance(seconds=3)
            self.assertIsNotNone(sync(self.student.pk).retry_at)
            self.fetch.assert_called_once()
            self.advance(seconds=15)
            self.fetch.side_effect = None
            self.fetch.return_value = [entry("1/B")]
            sync(self.student.pk)
            return [entry("1/A")]

        self.fetch.side_effect = stalled
        sync(self.student.pk)
        self.assertEqual(CodeforcesSolve.objects.get().problem, "1/B")
        self.assertEqual(StepBalance.objects.get().steps, 1)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentRewardTests(RoleTransactionTestCase):
    @patch("expeditions.rewards.timezone.now", return_value=NOW)
    def test_two_workers_share_first_slot_and_http_runs_outside_transactions(self, clock):
        students = [student("one"), student("two")]
        barrier = Barrier(2)

        def fetch(*args):
            self.assertFalse(connection.in_atomic_block)
            return [entry("1/A")]

        def run(user):
            try:
                barrier.wait(timeout=5)
                return sync(user.pk)
            finally:
                connections.close_all()

        with patch("expeditions.rewards.fetch_page", side_effect=fetch) as mocked:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(run, students))
            mocked.assert_called_once()
        self.assertEqual(sum(r.retry_at is not None for r in results), 1)
        self.assertEqual(StepBalance.objects.get().steps, 1)
        self.assertEqual(CodeforcesGate.objects.count(), 1)
