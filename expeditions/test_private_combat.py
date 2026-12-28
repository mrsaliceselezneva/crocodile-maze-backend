from unittest.mock import patch

from django.test import TestCase

from catalog.models import ItemTemplate, MonsterReward, MonsterTemplate
from inventory.models import BAG, PendingLoot
from inventory.services import get_items
from inventory.starter import POTION
from users.models import Role, User
from users.testing import bearer_client

from .models import Assignment, PilotMetric, StudyGroup
from .test_action_integrity import act
from .test_game import GAMES, assign, move, path, start, student
from .test_loot import chest, win
from .test_patrol import board, instance
from .test_stats import improve


class PrivateCombatTests(TestCase):
    def setUp(self):
        self.teacher = User.objects.create_user(username="teacher", role=Role.objects.get(code="TEACHER"))
        self.group = StudyGroup.objects.create(name="Поход", teacher=self.teacher, allow_squads=True)
        self.child = bearer_client(student("pupil", self.group, steps=5))
        self.client = bearer_client(self.teacher)
        self.prize = ItemTemplate.objects.create(
            name="Посох", category="WEAPON", damage=1, size="LARGE", is_equippable=True, equipment_slot="hands",
        )
        self.enterContext(patch("expeditions.dice.randint", return_value=15))

    def state(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_teacher_and_child_fight_the_same_boss_independently(self):
        boss = MonsterTemplate.objects.create(
            name="Страж", intelligence="BOSS", intellect=10, radius=2, health=1,
            coins=19, points=7, drop_item=self.prize,
        )
        boss.attacks.create(effect="DAMAGE", speed=2, value=1)
        maze = board(4, [instance(1, boss)])
        game = assign(self.group, maze)
        # Один лабиринт, но учитель открывает его по ID карты, ученик — по ID назначения.
        self.state(start(self.client, maze))
        initial = self.state(start(self.child, game))
        self.assertEqual(initial["squad"]["cellmates"], [])
        self.assertEqual(initial["squad"]["nearby"], [])
        private = self.state(move(self.client, maze, "RIGHT"))
        self.assertNotIn("squad", private)
        self.assertTrue(self.state(self.client.get("/api/inventory/"))["in_battle"])
        game.refresh_from_db()
        self.assertEqual(game.patrol_turn, 0)
        public = self.state(move(self.child, game, "RIGHT"))
        self.assertEqual(public["battle"]["health"], 1)
        self.assertEqual(public["squad"]["cellmates"], [])

        before = Assignment.objects.values().get(pk=game.pk)
        won = self.state(act(
            self.client, maze, action="ATTACK", revision=1, item_id=private["hero"]["weapons"][0]["id"],
        ))
        self.assertEqual((won["event"], won["hero"]["coins"]), ("VICTORY", 19))
        self.assertEqual(self.teacher.private_games.get().slain, [1])
        self.assertEqual(Assignment.objects.values().get(pk=game.pk), before)
        self.assertFalse(PilotMetric.objects.exists())
        self.assertTrue(MonsterReward.objects.get(player=self.teacher).is_private)
        inventory = self.state(self.client.get("/api/inventory/"))
        self.assertIn(self.prize.name, [row["item"]["name"] for row in inventory["items"]])
        upgraded = self.state(improve(self.client, revision=1))
        self.assertEqual((upgraded["strength"], upgraded["points"]), (2, 2))

        unchanged = self.state(self.child.get(path(game)))
        self.assertEqual(unchanged["battle"], public["battle"])
        self.assertEqual(unchanged["hero"]["coins"], 0)
        child_win = self.state(act(
            self.child, game, action="ATTACK", revision=1, item_id=public["hero"]["weapons"][0]["id"],
        ))
        self.assertEqual((child_win["event"], child_win["hero"]["coins"]), ("VICTORY", 19))
        self.assertEqual(PilotMetric.objects.get(event="ATTACK").total, 1)

    def test_admin_can_claim_pending_loot_without_consuming_the_group_chest(self):
        admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        client = bearer_client(admin)
        game = chest(self.group, self.prize)
        maze = game.maze
        self.state(start(client, maze))
        bow = get_items(admin.pk)[0]
        packed = [admin.inventory.items.create(slot=slot, snapshot=POTION) for slot in BAG]
        won = self.state(win(client, maze, bow.pk))
        loot = won["hero"]["loot"]
        self.assertEqual(loot["name"], self.prize.name)
        self.assertIsNone(PendingLoot.objects.get().membership_id)
        self.assertEqual(self.state(client.get(GAMES))["loot_assignment_id"], maze.pk)
        self.assertEqual(self.state(client.get(path(maze)))["hero"]["loot"], loot)
        self.assertNotIn("loot_assignment_id", self.state(self.child.get(GAMES)))
        self.assertFalse(PilotMetric.objects.exists())
        taken = self.state(act(
            client, maze, action="TAKE", revision=3, item_id=loot["id"], discard_ids=[p.pk for p in packed[:2]],
        ))
        self.assertIsNone(taken["hero"]["loot"])
        self.assertEqual(admin.inventory.items.get(slot="bag_1").snapshot["id"], self.prize.pk)
        self.assertEqual(admin.private_games.get().looted_mimics, [3])
        game.refresh_from_db()
        self.assertEqual((game.slain, game.revealed_mimics, game.looted_mimics), ([], [], []))
        self.assertTrue(self.state(move(self.child, game))["can_open"])

    def test_private_ambush_leaves_no_group_traces_or_pilot_death(self):
        enemy = MonsterTemplate.objects.create(name="Призрак", intelligence="SMART", health=9, coins=5, radius=3)
        enemy.attacks.create(effect="DAMAGE", value=20, speed=2)
        maze = board(4, [instance(2, enemy)])
        game = assign(self.group, maze)
        self.state(start(self.client, maze))
        death = self.state(move(self.client, maze, "RIGHT"))
        self.assertEqual(death["event"], "DEATH")
        self.assertEqual(self.teacher.private_games.get().fallen_cells, [1])
        game.refresh_from_db()
        self.assertEqual((game.patrol_turn, game.patrols, game.fallen_cells), (0, {}, []))
        self.assertFalse(PilotMetric.objects.exists())
