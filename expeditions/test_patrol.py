from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils.timezone import now

from catalog.models import ItemTemplate, MonsterReward, MonsterTemplate
from maze.models import Maze, MazeStatus
from inventory.services import get_items
from users.testing import bearer_client

from .models import Assignment, MonsterExperience, Progress, StudentStats, StudyGroup
from .patrol import Passages, advance, location
from .test_game import assign, camp_answer, move, path, student


def board(width, placements, walls=None):
    return Maze.objects.create(
        width=width, height=2, walls=walls or [0] * (2 * width), status=MazeStatus.IN_USE,
        placements=[
            {"type": "START", "index": 0}, {"type": "FINISH", "index": 2 * width - 1},
            *placements,
        ], camps=0, merchants=0, chests=0, path_length=width,
    )


def instance(home, template):
    return {"index": home, "type": "MONSTER", "monster_id": template.pk}


class PatrolTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = StudyGroup.objects.create(name="Вечер")
        cls.alice = student("alice", cls.group, steps=20)
        cls.bob = student("bob", cls.group, steps=20)
        cls.enemy = MonsterTemplate.objects.create(
            name="Сова", intelligence="SMART", health=9, coins=5, radius=3
        )
        cls.enemy.attacks.create(effect="DAMAGE", value=2, speed=1)
        cls.enemy.attacks.create(effect="POISON", value=1, speed=1)

    def setUp(self):
        self.d20 = self.enterContext(patch("expeditions.dice.randint", return_value=15))
        self.client = bearer_client(self.alice)
        self.bow = get_items(self.alice.pk)[0].pk

    @patch("expeditions.tactics.choose", return_value=0)
    def test_chaser_goes_first_once_on_the_step_that_catches_player(self, choose):
        StudentStats.objects.create(student=self.alice, max_health=11)
        game = assign(self.group, board(4, [instance(2, self.enemy)]))
        first = move(self.client, game, "RIGHT", 0).json()
        self.assertTrue(first["battle"]["monster_first"])
        self.assertEqual(first["facing"], "RIGHT")
        self.assertEqual(first["hero"]["health"], 7)
        self.assertEqual((first["battle"]["round"], first["battle"]["remaining"]), (1, 2))
        self.assertEqual(self.client.get(path(game)).json()["hero"]["health"], 7)
        result = self.hit(game, 1)
        self.assertEqual(result["battle"]["round"], 2)
        self.assertEqual(result["hero"]["health"], 3)
        self.assertEqual(self.hit(game, 2)["event"], "DEATH")

    @patch("expeditions.tactics.choose", return_value=0)
    def test_ambush_can_kill_before_first_player_action_and_charges_one_step(self, choose):
        self.enemy.attacks.update(value=10)
        game = assign(self.group, board(4, [instance(2, self.enemy)]))
        result = move(self.client, game, "RIGHT", 0).json()
        self.assertEqual((result["event"], result["position"], result["steps"]), ("DEATH", 1, 19))
        self.assertTrue(result["respawn_pending"])
        result = camp_answer(self.client, game, 1, "RESPAWN").json()
        self.assertEqual((result["position"], result["steps"]), (0, 19))
        self.assertIsNotNone(result["movement_locked_until"])
        self.assertEqual(move(self.client, game, "RIGHT", 2).status_code, 409)
        self.assertEqual(result["facing"], "UP")
        self.assertEqual(self.client.get(path(game)).json()["facing"], "UP")
        self.assertIsNone(result["battle"])
        self.assertEqual(result["hero"]["health"], 5)

    @patch("expeditions.companion_combat.randrange", return_value=0)
    def test_banshee_escapes_ambush_before_first_action_and_charges_one_step(self, chance):
        self.enemy.attacks.update(value=10)
        game = assign(self.group, board(4, [instance(2, self.enemy)]))
        Progress.objects.create(assignment=game, student=self.alice, position=0, visited=[0], companion="BANSHEE")
        result = move(self.client, game, "RIGHT", 0).json()
        self.assertEqual((result["event"], result["position"], result["steps"]), ("FLEE", 0, 19))
        self.assertEqual((result["hero"]["health"], result["hero"]["companion"]["daily_cost"]), (1, 2))
        self.assertIsNone(result["battle"])
        self.assertFalse(result["respawn_pending"])
        self.assertIsNone(result["movement_locked_until"])
        chance.assert_called_once_with(100)

    def test_radius_uses_corridors_and_chase_routes_around_walls(self):
        # Между 1 и 2 стена. Обход проходит через 5 и 6.
        maze = board(4, [instance(2, self.enemy)], walls=[0, 1, 0, 0, 0, 0, 0, 0])
        paths = Passages(maze, {0, 7})
        self.assertNotIn(1, paths.territory(2, 2))
        self.assertIn(1, paths.territory(2, 3))
        progress = Progress(assignment=Assignment(), position=1)
        for turn, expected in enumerate([6, 5, 1], 1):
            progress.moves = turn
            advance(maze, progress)
            self.assertEqual(location(progress.assignment, 2), expected)
        self.assertEqual(progress.log, ["Монстр настиг тебя!"])

    def test_encounters_follow_the_patrol_instead_of_the_spawn_cell(self):
        self.enemy.intelligence = "MOBILE"
        self.enemy.save()
        game = assign(self.group, board(4, [instance(1, self.enemy)], walls=[2] * 4 + [0] * 4))
        patrols = {"1": {"at": 2, "seen": {"1": 0, "2": 1}}}
        game.patrols = patrols
        game.save()
        Progress.objects.create(assignment=game, student=self.alice, position=0, visited=[0])
        for _ in range(2):
            self.client.get(path(game))
        game.refresh_from_db()
        self.assertEqual(game.patrols, patrols)
        # За шаг на исходную клетку 1 монстр из 2 идёт в ещё не посещённую 3.
        empty = move(self.client, game, "RIGHT").json()
        self.assertEqual((empty["position"], empty["cell"], empty["battle"]), (1, "EMPTY", None))
        game.refresh_from_db()
        self.assertEqual(location(game, 1), 3)
        # Второй ученик находит того же монстра уже на клетке 3.
        Progress.objects.create(assignment=game, student=self.bob, position=2, visited=[0, 1, 2])
        hit = move(bearer_client(self.bob), game, "RIGHT").json()
        self.assertFalse(hit["battle"]["monster_first"])
        self.assertEqual(hit["position"], 3)

    def test_mobile_explores_in_radius_and_avoids_special_cells_and_occupied_tiles(self):
        self.enemy.intelligence = "MOBILE"
        self.enemy.radius = 2
        self.enemy.save()
        # Разрешённый участок 2—3—4—5—6, другие клетки отделены стенами или заняты.
        maze = board(9, [
            instance(4, self.enemy), {"index": 1, "type": "CAMP"},
            {"index": 7, "type": "MERCHANT"}, {"index": 13, "type": "CHEST"},
        ], walls=[2] * 9 + [0] * 9)
        progress = Progress(assignment=Assignment(), position=0)
        visited = set()
        for turn in range(1, 22):
            previous = location(progress.assignment, 4)
            progress.moves = turn
            advance(maze, progress)
            current = location(progress.assignment, 4)
            self.assertEqual(abs(current - previous), 1)
            visited.add(current)
        self.assertEqual(visited, {2, 3, 4, 5, 6})
        self.assertEqual(set(progress.assignment.patrols["4"]["seen"]), {"2", "3", "4", "5", "6"})

    def test_shared_template_no_collisions_and_one_reward_per_original_instance(self):
        StudentStats.objects.create(student=self.alice, max_health=11)
        maze = board(6, [
            instance(1, self.enemy), instance(3, self.enemy),
            {"index": 8, "type": "CAMP"}, {"index": 4, "type": "MERCHANT"},
            {"index": 7, "type": "CHEST"}, {"index": 9, "type": "CHEST"},
        ])
        self.enemy.health = 1
        self.enemy.save()
        progress = Progress(assignment=Assignment(), position=2, moves=1)
        advance(maze, progress)
        self.assertEqual({location(progress.assignment, 1), location(progress.assignment, 3)}, {2, 3})
        self.assertNotIn(location(progress.assignment, 3), (4, 8, 9))

        maze.placements = maze.placements[:2] + [instance(2, self.enemy), instance(4, self.enemy)]
        maze.walls = [2] * 6 + [0] * 6
        maze.save()
        game = assign(self.group, maze)
        for index in range(2):
            run = move(self.client, game, "RIGHT", 2 * index).json()
            self.assertEqual(run["encounter"]["name"], self.enemy.name)
            won = self.hit(game, 2 * index + 1)
            self.assertEqual(won["hero"]["coins"], 5 * (index + 1))
        game.refresh_from_db()
        self.assertEqual(game.slain, [2, 4])
        self.assertEqual(game.patrols, {})
        self.assertEqual(MonsterReward.objects.count(), 2)
        self.assertEqual(move(self.client, game, "RIGHT", 4).json()["cell"], "EMPTY")
        self.assertEqual(move(self.client, game, "RIGHT", 5).json()["cell"], "EMPTY")
        self.assertIsNone(move(bearer_client(self.bob), game, "RIGHT", 0).json()["battle"])

    def hit(self, game, revision):
        reply = self.client.post(path(game) + "action/", {
            "action": "ATTACK", "item_id": self.bow, "revision": revision,
        }, content_type="application/json")
        self.assertEqual(reply.status_code, 200, reply.content)
        return reply.json()

    @patch("expeditions.combat.randrange", return_value=0)
    @patch("expeditions.tactics.choose", return_value=0)
    def test_escape_from_chaser_keeps_patrol_and_experience(self, choose, roll):
        game = assign(self.group, board(4, [instance(2, self.enemy)]))
        ambushed = move(self.client, game, "RIGHT").json()
        self.assertTrue(ambushed["battle"]["monster_first"])
        patrols = Assignment.objects.get().patrols
        scores = MonsterExperience.objects.get().scores
        escaped = self.client.post(path(game) + "action/", {
            "action": "FLEE", "revision": 1,
        }, content_type="application/json").json()
        self.assertEqual((escaped["position"], escaped["steps"], escaped["hero"]["health"]), (0, 19, 1))
        self.assertEqual(Assignment.objects.get().patrols, patrols)
        self.assertEqual(MonsterExperience.objects.get().scores, scores)
        reentered = move(self.client, game, "RIGHT", 2).json()
        self.assertFalse(reentered["battle"]["monster_first"])
        self.assertEqual(reentered["battle"]["health"], self.enemy.health)

    @patch("expeditions.combat.randrange", return_value=0)
    def test_previous_tile_occupied_by_patrol_falls_back_to_saved_camp(self, roll):
        game = assign(self.group, board(5, [
            {"index": 1, "type": "CAMP"}, instance(3, self.enemy), instance(7, self.enemy),
        ]))
        game.patrols = {"7": {"at": 2, "seen": {"7": 0, "2": 3}}}
        game.save()
        run = Progress.objects.create(
            assignment=game, student=self.alice, position=3, facing="RIGHT", checkpoint=1,
            moves=3, visited=[0, 1, 2, 3], battle={"home": 3}, wounds=4,
        )
        result = self.client.post(path(game) + "action/", {
            "action": "FLEE", "revision": run.revision,
        }, content_type="application/json").json()
        self.assertEqual((result["position"], result["hero"]["health"], result["facing"]), (1, 1, "UP"))
        self.assertFalse(result["camp_pending"])
        self.assertIsNone(result["battle"])
        self.assertEqual(Assignment.objects.get().patrols, game.patrols)

    @patch("expeditions.tactics.choose", return_value=0)
    def test_adapts_remembers_defeat_and_never_rerolls_on_refresh(self, choose):
        self.enemy.attacks.filter(effect="DAMAGE").update(value=3, speed=2)
        game = assign(self.group, board(4, [instance(1, self.enemy)]))
        first = move(self.client, game, "RIGHT", 0).json()
        self.assertEqual(first["battle"]["chances"], [50, 50])
        self.assertFalse(first["battle"]["learned"])
        self.assertNotIn("home", first["battle"])
        self.assertEqual(first["directions"], [])
        self.assertEqual(move(self.client, game, "RIGHT", 1).status_code, 409)
        result = self.hit(game, 1)
        self.assertEqual(result["battle"]["attack_index"], 0)
        self.assertGreater(result["battle"]["chances"][0], 50)
        self.assertTrue(result["battle"]["learned"])
        for _ in range(2):
            restored = self.client.get(path(game)).json()
            self.assertEqual(restored, {**result, "event": None, "rolls": []})
            self.assertFalse({"lessons", "patrols"} & restored.keys())
        self.assertEqual(choose.call_count, 2)
        self.assertEqual(self.hit(game, 2)["event"], "DEATH")
        self.assertEqual(camp_answer(self.client, game, 3, "RESPAWN").status_code, 200)
        self.enterContext(patch("expeditions.game.current_time", return_value=now() + timedelta(days=1)))
        retry = move(self.client, game, "RIGHT", 4).json()
        self.assertTrue(retry["battle"]["learned"])
        self.assertEqual(retry["battle"]["health"], 9)
        second = bearer_client(self.bob)
        self.assertEqual(move(second, game, "RIGHT").json()["code"], "busy_cell")
        with patch("expeditions.combat.randrange", return_value=0):
            self.assertIsNone(self.client.post(path(game) + "action/", {
                "action": "FLEE", "revision": 5,
            }, content_type="application/json").json()["battle"])
        other = move(second, game, "RIGHT").json()
        self.assertEqual(other["battle"]["chances"], [50, 50])
        self.assertFalse(other["battle"]["learned"])

    @patch("expeditions.tactics.choose", return_value=1)
    def test_mobile_avoids_repeats_until_the_end_of_the_fight(self, choose):
        self.enemy.intelligence = "MOBILE"
        self.enemy.save()
        self.enemy.attacks.filter(effect="POISON").update(value=3, speed=2)
        game = assign(self.group, board(4, [instance(1, self.enemy)]))
        state = move(self.client, game, "RIGHT", 0).json()
        self.assertEqual(state["battle"]["chances"], [50, 50])
        after = self.hit(game, 1)["battle"]
        self.assertAlmostEqual(after["chances"][1], 100 / 3)
        self.assertFalse(after["learned"])
        self.assertEqual(self.client.get(path(game)).json()["battle"], after)
        self.assertEqual(self.hit(game, 2)["event"], "DEATH")
        self.assertEqual(camp_answer(self.client, game, 3, "RESPAWN").status_code, 200)
        self.enterContext(patch("expeditions.game.current_time", return_value=now() + timedelta(days=1)))
        retry = move(self.client, game, "RIGHT", 4).json()
        self.assertEqual(retry["battle"]["chances"], [50, 50])
        self.assertFalse(MonsterExperience.objects.exists())

    @patch("expeditions.tactics.choose", return_value=0)
    def test_smart_learning_survives_victory_and_new_map(self, choose):
        self.enemy.health = 3
        self.enemy.save()
        game = assign(self.group, board(4, [instance(1, self.enemy)]))
        move(self.client, game, "RIGHT", 0)
        self.hit(game, 1)
        self.assertEqual(self.hit(game, 2)["event"], "VICTORY")
        game.ended_at = now()
        game.save(update_fields=["ended_at"])
        # Ученик вошёл на клетку сам. Противник на новой карте ещё не действовал.
        second = assign(self.group, board(5, [instance(1, self.enemy)]))
        state = move(self.client, second, "RIGHT", 0).json()
        self.assertFalse(state["battle"]["monster_first"])
        self.assertEqual(state["hero"]["health"], 5)
        self.assertTrue(state["battle"]["learned"])
        self.assertGreater(state["battle"]["chances"][0], 50)

    def test_static_and_mimic_do_not_patrol_and_block_their_cells(self):
        self.enemy.intelligence = "STATIC"
        self.enemy.save()
        ring = ItemTemplate.objects.create(name="Кольцо", category="ACCESSORY")
        mimic = MonsterTemplate.objects.create(
            name="Мимик", health=1, kind="MIMIC", coins=1, drop_item=ring,
        )
        scout = MonsterTemplate.objects.create(name="Патруль", health=4, coins=3)
        maze = board(5, [
            instance(1, self.enemy), instance(2, scout), instance(3, mimic),
            {"index": 7, "type": "CAMP"},
        ])
        progress = Progress(assignment=Assignment(), position=0, moves=1)
        advance(maze, progress)
        self.assertEqual(progress.assignment.patrols, {})

    def test_radius_reduced_during_run_does_not_strand_monster(self):
        maze = board(6, [instance(1, self.enemy)], walls=[2] * 6 + [0] * 6)
        progress = Progress(assignment=Assignment(), position=0)
        for turn in range(1, 4):
            progress.moves = turn
            advance(maze, progress)
        self.assertEqual(location(progress.assignment, 1), 4)
        self.enemy.radius = 1
        self.enemy.save()
        advance(maze, progress)
        self.assertEqual(location(progress.assignment, 1), 2)
        self.enemy.intelligence = "STATIC"
        self.enemy.save()
        advance(maze, progress)
        self.assertEqual(location(progress.assignment, 1), 1)

    @patch("expeditions.tactics.choose", side_effect=[1, 0, 0, 0])
    def test_shield_learns_from_prevented_damage_only_after_a_hit(self, choose):
        self.d20.return_value = 11
        self.enemy.attacks.filter(effect="POISON").update(effect="DEFENSE", value=2, speed=2)
        game = assign(self.group, board(4, [instance(1, self.enemy)]))
        first = move(self.client, game, "RIGHT", 0).json()
        state = self.hit(game, 1)
        self.assertFalse(state["battle"]["learned"])
        self.assertEqual(state["battle"]["defense"], 2)
        bow = next(w for w in first["hero"]["weapons"] if w["value"] == 2)
        reply = self.client.post(path(game) + "action/", {
            "action": "ATTACK", "item_id": bow["id"], "revision": 2,
        }, content_type="application/json")
        self.assertEqual(reply.status_code, 200)
        self.assertTrue(reply.json()["battle"]["learned"])
        scores = MonsterExperience.objects.get(student=self.alice, monster=self.enemy).scores
        self.assertGreater(scores["1"], 1)
