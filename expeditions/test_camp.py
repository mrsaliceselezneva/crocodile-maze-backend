from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from importlib import import_module
from threading import Barrier
from unittest.mock import patch

from django.apps import apps
from django.db import connection, connections
from django.test import TestCase, skipUnlessDBFeature
from django.utils import timezone

from catalog.models import MonsterTemplate
from users.testing import RoleTransactionTestCase, bearer_client

from .models import Membership, Progress, StepBalance, StudyGroup
from .stats import stats_state
from .test_game import GAMES, assign, camp_answer, move, path, student

MIDNIGHT = datetime(2027, 1, 19, 20, tzinfo=UTC)


class CampTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = StudyGroup.objects.create(name="Север")
        south = StudyGroup.objects.create(name="Юг")
        cls.game = assign(cls.group)
        cls.other_map = assign(south)
        cls.player = student("river", cls.group, south, steps=8)
        cls.other = student("forest", cls.group, steps=8)

    def setUp(self):
        self.client = bearer_client(self.player)

    @patch("expeditions.game.current_time", return_value=MIDNIGHT - timedelta(seconds=1))
    def test_arrival_only_restores_mana_and_declining_still_allows_overnight_healing(self, clock):
        StepBalance.objects.filter(student=self.player).update(steps=1)
        run = Progress.objects.create(
            assignment=self.game, student=self.player, position=0, visited=[0], wounds=4, mana_spent=3,
        )
        self.assertEqual(self.client.get(path(self.game)).json()["hero"]["health"], 1)
        self.assertNotIn("camp_assignment_id", self.client.get(GAMES).json())
        state = move(self.client, self.game).json()
        self.assertTrue(state["camp_pending"])
        self.assertEqual((state["event"], state["directions"], state["checkpoint"]), ("CAMP", [], None))
        self.assertEqual((state["hero"]["health"], state["hero"]["mana"]), (1, 5))
        self.assertEqual((state["steps"], state["moves"]), (0, 1))
        self.assertEqual(self.client.get(GAMES).json()["camp_assignment_id"], self.game.pk)
        self.assertEqual(self.client.get(path(self.game)).json(), {**state, "event": None})
        other = bearer_client(self.other)
        self.assertNotIn("camp_assignment_id", other.get(GAMES).json())
        self.assertEqual(camp_answer(other, self.game, 0).status_code, 409)
        with patch("expeditions.game.advance") as advance:
            declined = camp_answer(self.client, self.game, 1, "SKIP_CAMP").json()
            advance.assert_not_called()
        self.assertEqual((declined["event"], declined["directions"]), ("SKIP_CAMP", ["DOWN", "RIGHT"]))
        self.assertFalse(declined["camp_pending"])
        self.assertIsNone(declined["checkpoint"])
        self.assertNotIn("camp_assignment_id", self.client.get(GAMES).json())
        self.assertEqual((declined["revision"], declined["moves"], declined["steps"]), (2, 1, 0))
        run.refresh_from_db()
        self.assertEqual((run.position, run.wounds, run.checkpoint, run.camp_membership_id), (3, 4, None, None))
        self.assertEqual(camp_answer(self.client, self.game, 1).status_code, 409)
        self.assertEqual(camp_answer(self.client, self.game, 2).status_code, 409)
        clock.return_value = MIDNIGHT
        rested = self.client.get(path(self.game)).json()
        self.assertEqual((rested["hero"]["health"], rested["steps"], rested["revision"]), (5, 0, 2))
        self.assertIsNone(rested["checkpoint"])
        self.assertEqual(self.client.get(path(self.game)).json(), rested)

    @patch("expeditions.game.current_time", return_value=MIDNIGHT - timedelta(seconds=1))
    def test_pending_choice_at_midnight_and_health_are_specific_to_the_map(self, clock):
        run = Progress.objects.create(assignment=self.game, student=self.player, position=0, visited=[0], wounds=2)
        Progress.objects.create(assignment=self.other_map, student=self.player, position=4, wounds=3)
        move(self.client, self.game)
        clock.return_value = MIDNIGHT
        with patch("expeditions.stats.timezone.now", return_value=MIDNIGHT):
            self.assertEqual(stats_state(self.player.pk, self.game.pk)["health"], 5)
            self.assertEqual(stats_state(self.player.pk, self.other_map.pk)["health"], 2)
        self.assertTrue(self.client.get(path(self.game)).json()["camp_pending"])
        saved = camp_answer(self.client, self.game, 1).json()
        self.assertEqual((saved["hero"]["health"], saved["checkpoint"]), (5, 3))
        run.refresh_from_db()
        self.assertEqual(run.wounds, 0)
        # Новый урон в те же сутки не должен исчезнуть при повторном чтении.
        Progress.objects.filter(pk=run.pk).update(wounds=1)
        self.assertEqual(self.client.get(path(self.game)).json()["hero"]["health"], 4)
        clock.return_value += timedelta(days=2)
        left = move(self.client, self.game, "RIGHT", 2).json()
        self.assertEqual((left["position"], left["hero"]["health"]), (4, 5))
        run.refresh_from_db()
        self.assertEqual((run.wounds, run.camp_day), (0, None))

    @patch("expeditions.game.current_time", return_value=MIDNIGHT - timedelta(seconds=1))
    def test_leaving_saved_camp_before_midnight_and_returning_at_midnight_does_not_heal(self, clock):
        Progress.objects.create(assignment=self.game, student=self.player, position=0, visited=[0], wounds=3)
        move(self.client, self.game)
        saved = camp_answer(self.client, self.game, 1).json()
        self.assertEqual((saved["checkpoint"], saved["hero"]["health"]), (3, 2))
        move(self.client, self.game, "RIGHT", 2)
        clock.return_value = MIDNIGHT
        returned = move(self.client, self.game, "LEFT", 3).json()
        self.assertEqual((returned["position"], returned["hero"]["health"]), (3, 2))

    def test_existing_players_on_camps_are_marked_without_healing_on_deploy(self):
        run = Progress.objects.create(assignment=self.game, student=self.player, position=1, wounds=3)
        other = Progress.objects.create(assignment=self.game, student=self.other, position=4, checkpoint=3, wounds=1)
        migration = import_module("expeditions.migrations.0035_progress_camp_day")
        with patch.object(migration, "now", return_value=MIDNIGHT - timedelta(seconds=1)):
            migration.mark_camps(apps, connection.schema_editor())
        run.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((run.camp_day, run.wounds, other.camp_day), (MIDNIGHT.date(), 3, None))
        run.apply_rest(MIDNIGHT)
        self.assertEqual(run.wounds, 0)

    def test_unanswered_camp_blocks_all_maps_and_rejects_spoofed_parameters(self):
        self.assertEqual(camp_answer(self.client, self.game, 0).status_code, 409)
        Progress.objects.create(
            assignment=self.other_map, student=self.player, position=2, moves=4, visited=[0, 3, 4, 1, 2],
        )
        self.assertIsNotNone(self.client.get(path(self.other_map)).json()["shop"])
        state = move(self.client, self.game).json()
        other = self.client.get(path(self.other_map)).json()
        self.assertFalse(other["camp_pending"])
        self.assertIsNone(other["shop"])
        self.assertEqual(other["directions"], [])
        self.assertEqual(camp_answer(self.client, self.other_map, 4).status_code, 409)
        for game, revision, direction in ((self.game, 1, "RIGHT"), (self.other_map, 4, "LEFT")):
            self.assertEqual(move(self.client, game, direction, revision).status_code, 409)
            for action, extra in (("OPEN", {}), ("BUY", {"item_id": 0}), ("USE", {"item_id": 1})):
                response = camp_answer(self.client, game, revision, action, **extra)
                self.assertEqual(response.status_code, 409)
        for field in ({"item_id": 0}, {"hand_id": 1}, {"discard_ids": []}, {"checkpoint": 1}):
            for action in ("SAVE_CAMP", "SKIP_CAMP"):
                self.assertEqual(camp_answer(self.client, self.game, 1, action, **field).status_code, 400)
        self.assertEqual(self.client.get(path(self.game)).json(), {**state, "event": None})
        with patch("expeditions.game.advance") as advance:
            saved = camp_answer(self.client, self.game, 1).json()
            advance.assert_not_called()
        self.assertEqual((saved["event"], saved["checkpoint"], saved["revision"]), ("SAVE_CAMP", 3, 2))
        self.assertFalse(saved["camp_pending"])
        for field in ("moves", "position", "facing", "visited", "steps", "hero"):
            self.assertEqual(saved[field], state[field])
        self.assertIsNotNone(self.client.get(path(self.other_map)).json()["shop"])
        self.assertEqual(move(self.client, self.other_map, "LEFT", 4).status_code, 200)

    def test_skipping_second_camp_preserves_respawn_point_without_another_prompt(self):
        self.enterContext(patch("expeditions.dice.randint", return_value=15))
        monster = MonsterTemplate.objects.create(name="Волк", health=5, coins=1, intelligence="STATIC")
        monster.attacks.create(effect="DAMAGE", value=10, speed=2)
        maze = self.game.maze
        maze.placements[-1] = {"index": 2, "type": "MONSTER", "monster_id": monster.pk}
        maze.save(update_fields=["placements"])
        move(self.client, self.game)
        camp_answer(self.client, self.game, 1)
        move(self.client, self.game, "RIGHT", 2)
        second = move(self.client, self.game, "DOWN", 3).json()
        self.assertEqual((second["camp_pending"], second["position"], second["checkpoint"]), (True, 1, 3))
        declined = camp_answer(self.client, self.game, 4, "SKIP_CAMP").json()
        self.assertEqual(declined["checkpoint"], 3)
        enemy = move(self.client, self.game, "RIGHT", 5).json()
        bow = enemy["hero"]["weapons"][0]["id"]
        end = camp_answer(self.client, self.game, 6, "ATTACK", item_id=bow).json()
        self.assertEqual((end["event"], end["position"], end["checkpoint"]), ("DEATH", 2, 3))
        self.assertFalse(end["camp_pending"])
        self.assertNotIn("camp_assignment_id", self.client.get(GAMES).json())
        self.assertEqual(camp_answer(self.client, self.game, 7).status_code, 409)
        returned = camp_answer(self.client, self.game, 7, "RESPAWN").json()
        self.assertEqual((returned["position"], returned["camp_pending"]), (3, False))
        self.assertEqual(move(self.client, self.game, "DOWN", 8).status_code, 409)
        self.enterContext(patch("expeditions.game.current_time", return_value=timezone.now() + timedelta(days=1)))
        self.assertEqual(move(self.client, self.game, "DOWN", 8).status_code, 200)
        self.assertTrue(move(self.client, self.game, "UP", 9).json()["camp_pending"])

    def test_closed_removed_or_reassigned_map_cannot_leave_a_pending_choice(self):
        move(self.client, self.game)
        self.game.winner = self.other
        self.game.won_at = timezone.now() - timedelta(days=2)
        self.game.save()
        self.assertNotIn("camp_assignment_id", self.client.get(GAMES).json())
        self.assertFalse(self.client.get(path(self.game)).json()["camp_pending"])
        self.assertEqual(camp_answer(self.client, self.game, 1).status_code, 409)
        self.assertEqual(move(self.client, self.other_map).status_code, 200)
        self.other_map.ended_at = timezone.now()
        self.other_map.save(update_fields=["ended_at"])
        replacement = assign(self.other_map.group, self.other_map.maze)
        self.assertNotIn("camp_assignment_id", self.client.get(GAMES).json())
        self.assertEqual(camp_answer(self.client, self.other_map, 1).status_code, 404)
        self.assertEqual(camp_answer(self.client, replacement, 0).status_code, 409)
        self.assertEqual(move(self.client, replacement).status_code, 200)

    def test_rejoining_group_does_not_restore_an_old_choice(self):
        move(self.client, self.game)
        self.group.memberships.filter(student=self.player).delete()
        Membership.objects.create(student=self.player, group=self.group)
        self.assertNotIn("camp_assignment_id", self.client.get(GAMES).json())
        self.assertEqual(camp_answer(self.client, self.game, 1).status_code, 409)
        self.assertEqual(move(self.client, self.game, "RIGHT", 1).status_code, 200)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentCampTests(RoleTransactionTestCase):
    def test_one_answer_wins_when_two_tabs_submit_opposite_choices(self):
        group = StudyGroup.objects.create(name="Группа")
        player = student("river", group, steps=1)
        game = assign(group)
        self.assertEqual(move(bearer_client(player), game).status_code, 200)
        barrier = Barrier(2, timeout=10)

        def answer(action):
            try:
                client = bearer_client(player)
                barrier.wait()
                return camp_answer(client, game, 1, action).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(answer, ["SAVE_CAMP", "SKIP_CAMP"]))
        self.assertCountEqual(results, [200, 409])
        run = Progress.objects.get(student=player)
        self.assertEqual((run.actions, run.checkpoint), (1, 3 if results[0] == 200 else None))
        self.assertIsNone(run.camp_membership_id)
