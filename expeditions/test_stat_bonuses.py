from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from unittest.mock import patch

from django.db import connections
from django.test import TestCase, skipUnlessDBFeature
from django.utils import timezone

from config.game_time import GAME_ZONE
from users.models import Role, User
from users.services import change_account_activity
from users.testing import RoleTransactionTestCase, bearer_client

from .management.commands.sync_solutions import Command
from .models import CodeforcesSync, Progress, StepBalance, StudentStats, StudyGroup
from .steps import MAX_STEPS, daily_steps
from .test_game import assign, camp_answer, move, path, student
from .test_squads import TeamSetup
from .test_stats import improve


class DexterityTests(TestCase):
    def setUp(self):
        self.player = student("Runner", steps=5)
        self.client = bearer_client(self.player)
        self.today = timezone.now().astimezone(GAME_ZONE).date()
        self.stats = StudentStats.objects.create(student=self.player, dexterity=9, points=100)

    def balance(self):
        return StepBalance.objects.get(student=self.player).steps

    def test_tenth_level_grants_immediately_then_once_each_game_day_without_solutions(self):
        midnight = datetime(2026, 12, 21, tzinfo=GAME_ZONE)
        with patch("django.utils.timezone.now", return_value=midnight - timedelta(seconds=1)):
            self.assertEqual(improve(self.client, "dexterity").status_code, 200)
            self.assertEqual(improve(self.client, "dexterity").status_code, 409)
            self.assertEqual(self.balance(), 6)
        with (
            patch("django.utils.timezone.now", return_value=midnight),
            patch("expeditions.management.commands.sync_solutions.schedule", return_value=[]),
        ):
            Command().handle(watch=False)
            Command().handle(watch=False)
        self.assertEqual(self.balance(), 7)
        self.stats.refresh_from_db()
        self.assertEqual((self.stats.points, self.stats.revision, self.stats.dexterity_day), (94, 1, midnight.date()))
        self.assertFalse(CodeforcesSync.objects.exists())

    def test_catch_up_uses_old_rate_and_grants_only_difference_today(self):
        self.stats.dexterity = 19
        self.stats.dexterity_day = self.today - timedelta(days=3)
        self.stats.save()
        self.assertEqual(improve(self.client, "dexterity").status_code, 200)
        daily_steps(self.today)
        self.assertEqual(self.balance(), 5 + 3 + 1)
        daily_steps(self.today + timedelta(days=2))
        self.assertEqual(self.balance(), 9 + 2 * 2)

    def test_teacher_and_admin_upgrade_own_stats_and_receive_daily_steps(self):
        for code in ("TEACHER", "ADMIN"):
            user = User.objects.create_user(username=code, role=Role.objects.get(code=code))
            client = bearer_client(user)
            StudentStats.objects.create(student=user, dexterity=9, points=6)
            response = improve(client, "dexterity")
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual((response.json()["dexterity"], response.json()["points"]), (10, 0))
            self.assertEqual(client.get("/api/game/rewards/").json()["steps"], 1)
            daily_steps(self.today + timedelta(days=1))
            daily_steps(self.today + timedelta(days=1))
            self.assertEqual(client.get("/api/game/rewards/").json()["steps"], 2)
        self.assertEqual(self.balance(), 5)
        self.stats.refresh_from_db()
        self.assertEqual((self.stats.dexterity, self.stats.points), (9, 100))

    def test_only_active_players_and_no_backfill_before_launch(self):
        other = student("Other")
        StudentStats.objects.create(student=other, dexterity=29)
        daily_steps(self.today)
        self.assertEqual(self.balance(), 5)
        self.assertEqual(StepBalance.objects.get(student=other).steps, 2)
        change_account_activity(other, active=False)
        daily_steps(self.today + timedelta(days=1))
        change_account_activity(other, active=True)
        daily_steps(self.today + timedelta(days=2))
        self.assertEqual(StepBalance.objects.get(student=other).steps, 4)

    def test_full_balance_does_not_spend_points_or_block_other_players(self):
        StepBalance.objects.update(steps=MAX_STEPS)
        self.assertEqual(improve(self.client, "dexterity").status_code, 409)
        self.stats.refresh_from_db()
        self.assertEqual((self.stats.points, self.stats.dexterity), (100, 9))
        self.stats.dexterity = 10
        self.stats.save()
        other = student("Other")
        StudentStats.objects.create(student=other, dexterity=10)
        self.assertEqual(daily_steps(self.today), [self.player.pk])
        self.assertEqual(StepBalance.objects.get(student=other).steps, 1)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentBonusTests(RoleTransactionTestCase):
    def test_midnight_and_upgrade_credit_one_daily_total(self):
        player = student("Runner")
        today = timezone.now().astimezone(GAME_ZONE).date()
        StudentStats.objects.create(student=player, points=100, dexterity=19, dexterity_day=today - timedelta(days=1))
        barrier = Barrier(3, timeout=10)

        def claim(upgrade):
            try:
                barrier.wait()
                if upgrade:
                    self.assertEqual(improve(bearer_client(player), "dexterity").status_code, 200)
                else:
                    self.assertEqual(daily_steps(today), [])
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(claim, (True, False, False)))
        self.assertEqual(StepBalance.objects.get(student=player).steps, 2)


class MapMemoryTests(TestCase):
    def test_revisits_refresh_memory_and_branches_are_not_walked_paths(self):
        group = StudyGroup.objects.create(name="Следопыты")
        game = assign(group)
        user = student("Seeker", group, steps=9)
        stats = StudentStats.objects.create(student=user, intellect=9, points=70)
        client = bearer_client(user)
        self.assertEqual(move(client, game).json()["memory"], [{"index": 3, "path": 0}])
        camp_answer(client, game, 1)
        self.assertEqual(improve(client, "intellect").status_code, 200)
        next_cell = move(client, game, "RIGHT", 2).json()
        self.assertEqual(next_cell["memory"], [{"index": 3, "path": 8}, {"index": 4, "path": 4}])
        self.assertEqual(next_cell["visited_exits"], [1, 10, 14])
        stats.refresh_from_db()
        stats.intellect = 20
        stats.save()
        back = move(client, game, "LEFT", 3).json()
        self.assertEqual(back["visited"], [0, 3, 4])
        self.assertEqual(back["memory"], [
            {"index": 0, "path": 1}, {"index": 4, "path": 4}, {"index": 3, "path": 10},
        ])
        self.assertEqual(client.get(path(game)).json()["memory"], back["memory"])

    def test_adjacent_rooms_need_a_real_crossing_and_returns_do_not_draw_shortcuts(self):
        run = Progress(position=0, visited=[0])
        run.arrive(3, "UP")
        run.arrive(4, "RIGHT")
        run.arrive(1, "DOWN")
        run.arrive(0)
        self.assertEqual(run.memory(30, 3), [
            {"index": 3, "path": 10}, {"index": 4, "path": 6},
            {"index": 1, "path": 1}, {"index": 0, "path": 1},
        ])
        self.assertEqual(run.memory(10, 3), [{"index": 1, "path": 0}, {"index": 0, "path": 0}])


class SquadMemoryTests(TeamSetup, TestCase):
    def test_common_move_keeps_individual_memory(self):
        StudentStats.objects.create(student=self.players[0], intellect=10)
        self.together()
        self.move(0)
        self.assertEqual(self.state(0)["memory"], [{"index": 0, "path": 0}])
        self.call(1, "CONFIRM")
        self.assertEqual(self.state(0)["memory"], [{"index": 0, "path": 1}, {"index": 3, "path": 2}])
        self.assertEqual(self.state(1)["memory"], [{"index": 3, "path": 0}])
