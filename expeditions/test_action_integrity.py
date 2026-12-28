from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.db import connections
from django.test import Client, TestCase, skipUnlessDBFeature
from django.utils import timezone

from catalog.models import MonsterReward, MonsterTemplate
from inventory.services import get_inventory
from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .models import Assignment, Progress, StudyGroup
from .test_game import assign, move, path, student


def arena(group: StudyGroup) -> Assignment:
    game = assign(group)
    monster = MonsterTemplate.objects.create(name="Слизень", health=1, coins=10)
    maze = game.maze
    maze.placements = maze.placements[:2] + [
        {"index": 3, "type": "MONSTER", "monster_id": monster.pk},
        {"index": 4, "type": "MERCHANT"},
    ]
    maze.camps = 0
    maze.save(update_fields=["placements", "camps"])
    return game


def act(client: Client, game: Assignment, **data):
    return client.post(path(game) + "action/", data, content_type="application/json")


class ActionIntegrityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = StudyGroup.objects.create(name="Группа")
        cls.game = arena(cls.group)
        cls.player = student("player", cls.group, steps=3)

    def setUp(self):
        self.client = bearer_client(self.player)
        state = move(self.client, self.game).json()
        self.attack = {"revision": 1, "action": "ATTACK", "item_id": state["hero"]["weapons"][0]["id"]}

    def test_only_current_group_students_can_act(self):
        self.assertEqual(act(Client(), self.game, **self.attack).status_code, 401)
        for role, expected in (("GUEST", 403), ("ADMIN", 404), ("TEACHER", 404)):
            user = User.objects.create_user(username=role, role=Role.objects.get(code=role))
            self.assertEqual(act(bearer_client(user), self.game, **self.attack).status_code, expected)
        other = arena(StudyGroup.objects.create(name="Чужая группа"))
        self.assertEqual(act(self.client, other, **self.attack).status_code, 404)
        self.group.memberships.filter(student=self.player).delete()
        self.assertEqual(act(self.client, self.game, **self.attack).status_code, 404)
        self.assertFalse(MonsterReward.objects.exists())

    def test_cannot_finish_a_fight_after_closure_or_in_a_locked_maze(self):
        second = arena(self.group)
        self.assertEqual(act(self.client, second, **dict(self.attack, revision=0)).status_code, 409)
        self.game.winner = student("winner", self.group)
        self.game.won_at = timezone.now() - timedelta(days=2)
        self.game.save(update_fields=["winner", "won_at"])
        self.assertEqual(act(self.client, self.game, **self.attack).status_code, 409)
        state = self.client.get(path(self.game)).json()
        self.assertTrue(state["closed"])
        self.assertEqual(state["revision"], 1)
        self.assertFalse(MonsterReward.objects.exists())

    def test_only_server_can_select_player_and_reward(self):
        for change in (
            {"student_id": self.player.pk}, {"coins": 100}, {"damage": 10},
            {"face": 20}, {"rolls": []}, {"stat": "strength"}, {"bonus": 30},
            {"action": "VICTORY"}, {"revision": True}, {"revision": "1"},
            {"item_id": False}, {"item_id": "0"}, {"item_id": -1},
        ):
            reply = act(self.client, self.game, **(self.attack | change))
            self.assertEqual(reply.status_code, 400, change)
        self.assertFalse(MonsterReward.objects.exists())
        self.assertEqual(self.client.get(path(self.game)).json()["revision"], 1)

    def test_action_and_movement_share_revision_and_check_current_cell(self):
        self.enterContext(patch("expeditions.dice.randint", return_value=15))
        self.assertEqual(move(self.client, self.game, "RIGHT", 1).status_code, 409)
        self.assertEqual(act(self.client, self.game, **dict(self.attack, revision=0)).status_code, 409)
        self.assertEqual(act(self.client, self.game, **self.attack).status_code, 200)
        self.assertEqual(move(self.client, self.game, "RIGHT", 1).status_code, 409)
        self.assertEqual(act(self.client, self.game, **self.attack).status_code, 409)
        for data in (
            {"action": "BUY", "item_id": 0}, {"action": "ATTACK", "item_id": 0}, {"action": "OPEN"},
        ):
            self.assertEqual(act(self.client, self.game, revision=2, **data).status_code, 409)
        state = self.client.get(path(self.game)).json()
        self.assertEqual((state["revision"], state["moves"], state["steps"]), (2, 1, 2))
        self.assertEqual(state["hero"]["coins"], 10)
        self.assertEqual(MonsterReward.objects.count(), 1)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentActionTests(RoleTransactionTestCase):
    def test_two_simultaneous_attacks_then_purchases_and_potion_uses(self):
        self.enterContext(patch("expeditions.dice.randint", return_value=15))
        self.enterContext(patch("inventory.trade.choice", side_effect=lambda values: values[0]))
        group = StudyGroup.objects.create(name="Параллель")
        game = arena(group)
        player = student("player", group, steps=2)
        # После победы хватит и места, и монет для двух зелий.
        inventory, items = get_inventory(player.pk)
        client = bearer_client(player)
        self.assertEqual(move(client, game).status_code, 200)

        def race(**data):
            barrier = Barrier(2, timeout=10)

            def submit():
                try:
                    session = bearer_client(player)
                    barrier.wait()
                    return act(session, game, **data).status_code
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=2) as pool:
                requests = [pool.submit(submit) for _ in range(2)]
                self.assertCountEqual([request.result() for request in requests], [200, 409])

        race(revision=1, action="ATTACK", item_id=items[0].pk)
        self.assertEqual(MonsterReward.objects.filter(player=player).count(), 1)
        arrived = move(client, game, "RIGHT", 2).json()
        self.assertEqual((arrived["cell"], arrived["hero"]["coins"]), ("MERCHANT", 10))
        race(revision=3, action="BUY", item_id=0)
        state = client.get(path(game)).json()
        self.assertEqual((state["revision"], state["hero"]["coins"], state["steps"]), (4, 6, 0))
        self.assertEqual(inventory.items.count(), len(items) + 1)
        Progress.objects.filter(assignment=game, student=player).update(wounds=3)
        bought = inventory.items.get(slot="bag_1")
        race(revision=4, action="USE", item_id=bought.pk)
        state = client.get(path(game)).json()
        self.assertEqual((state["revision"], state["hero"]["health"], state["steps"]), (5, 4, 0))
        self.assertCountEqual(inventory.items.values_list("pk", flat=True), [item.pk for item in items])
