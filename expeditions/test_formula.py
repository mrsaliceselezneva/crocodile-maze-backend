from datetime import UTC, datetime, timedelta
from unittest import TestCase

from config.game_time import GAME_ZONE

from .formula import bonus_status, rewards_for


class FormulaTests(TestCase):
    def setUp(self):
        self.bonus = {}
        self.now = datetime(2026, 1, 1, 12, tzinfo=GAME_ZONE)

    def play_day(self, count):
        steps = rewards_for(self.bonus, [self.now] * count, self.now)
        self.now += timedelta(days=1)
        return steps

    def info(self):
        return bonus_status(self.bonus, self.now)

    def test_only_one_change_per_day_and_carry(self):
        self.assertEqual(self.play_day(100), 100)
        self.assertEqual(self.info()["multiplier_tenths"], 11)
        self.assertEqual(self.play_day(9), 9)
        self.assertEqual(self.info()["remainder_tenths"], 9)
        self.assertEqual(self.play_day(1), 2)
        self.assertEqual(self.info()["remainder_tenths"], 1)

    def test_targets_and_skipping(self):
        for count, target in [(3, 25), (2, 21), (1, 18), (0, 11)]:
            for _ in range(16):
                self.play_day(count)
            self.assertEqual(self.info()["multiplier_tenths"], target)
        self.assertEqual(self.info()["record_days"], 48)
        self.assertEqual(self.bonus["days"], {})

    def test_milestones_once_and_long_break(self):
        for day in range(1, 366):
            self.play_day(3)
            if day in (30, 90, 180, 365):
                self.assertEqual(self.info()["multiplier_tenths"], {30: 26, 90: 28, 180: 31, 365: 35}[day])
        self.now += timedelta(days=400)
        self.assertEqual(self.info()["multiplier_tenths"], 20)
        self.assertEqual(self.info()["streak"], 0)
        self.assertEqual(self.play_day(1), 2)
        for _ in range(29):
            self.play_day(1)
        self.assertEqual(self.info()["multiplier_tenths"], 27)

    def test_late_verdict_credits_difference_and_midnight(self):
        midnight = self.now.replace(hour=0)
        self.assertEqual(rewards_for(self.bonus, [midnight] * 10, self.now), 10)
        yesterday = midnight - timedelta(seconds=1)
        self.assertEqual(rewards_for(self.bonus, [yesterday], self.now), 2)
        self.assertEqual(rewards_for(self.bonus, [], self.now), 0)
        self.assertEqual(self.info()["streak"], 2)
        self.assertEqual(self.info()["today"], 10)

    def test_new_year_boundary_separates_submissions_at_twenty_utc(self):
        midnight = datetime(2026, 12, 31, 20, tzinfo=UTC)
        before = midnight - timedelta(microseconds=1)
        self.assertEqual(rewards_for(self.bonus, [before, midnight], midnight), 2)
        state = bonus_status(self.bonus, midnight)
        self.assertEqual((state["today"], state["streak"], state["multiplier_tenths"]), (1, 2, 11))
