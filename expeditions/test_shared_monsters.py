from datetime import UTC, datetime, timedelta
from importlib import import_module
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.db import connection
from django.test import Client, TestCase, skipUnlessDBFeature

from catalog.models import ItemTemplate, MonsterReward, MonsterTemplate
from core.management_api import StateConflict
from inventory.models import Inventory, PendingLoot
from users.testing import RoleTransactionTestCase, bearer_client

from . import test_game
from .models import Progress, StepBalance, StudyGroup
from .group_services import describe_positions
from .patrol import location
from .test_action_integrity import act
from .test_game import assign, move, path, student
from .test_patrol import board, instance


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentMonsterTests(RoleTransactionTestCase):
    def test_only_one_student_can_enter_the_fight_and_spend_a_step(self):
        group = StudyGroup.objects.create(name="Параллель")
        guard = MonsterTemplate.objects.create(name="Страж", intelligence="STATIC", health=1, coins=5)
        game = assign(group, board(4, [instance(1, guard)]))
        players = [student(name, group, steps=3) for name in ("alice", "bob")]
        replies = test_game.ConcurrentGameTests.race(*[(player, game, "RIGHT", 0) for player in players])
        self.assertCountEqual([reply.status_code for reply in replies], [200, 409])
        game.refresh_from_db()
        self.assertEqual(game.patrol_turn, 1)
        fight = Progress.objects.get(assignment=game)
        for player, reply in zip(players, replies):
            balance = StepBalance.objects.get(student=player)
            if reply.status_code == 200:
                self.assertEqual((fight.student_id, fight.position, fight.moves), (player.pk, 1, 1))
                self.assertEqual((reply.json()["battle"]["health"], balance.steps), (1, 2))
            else:
                self.assertEqual(reply.json()["code"], "busy_cell")
                self.assertEqual(balance.steps, 3)
                state = bearer_client(player).get(path(game)).json()
                self.assertEqual((state["position"], state["revision"], state["battle"]), (0, 0, None))
        self.assertFalse(MonsterReward.objects.exists())


class SharedMonsterTests(TestCase):
    def setUp(self):
        self.enterContext(patch("expeditions.chests.randbelow", return_value=9999))
        self.clock = self.enterContext(patch(
            "expeditions.game.current_time", return_value=datetime(2027, 1, 19, 19, 59, 59, tzinfo=UTC),
        ))
        self.enterContext(patch("expeditions.dice.randint", return_value=15))
        self.group = StudyGroup.objects.create(name="Вечер")
        self.alice = bearer_client(student("alice", self.group, steps=10))
        self.bob = bearer_client(student("bob", self.group, steps=10))

    def win(self, client, game, state):
        bow = state["hero"]["weapons"][0]["id"]
        reply = act(client, game, action="ATTACK", revision=state["revision"], item_id=bow)
        self.assertEqual(reply.status_code, 200, reply.content)
        self.assertEqual(reply.json()["event"], "VICTORY")
        return reply.json()["hero"]["coins"]

    def test_mobile_monster_remains_busy_after_logout_and_midnight_until_fighter_returns(self):
        fighter = student("traveller", self.group, steps=4)
        credentials = {"username": fighter.username, "password": "TestMaze42!"}
        fighter.set_password(credentials["password"])
        fighter.save(update_fields=["password"])
        wolf = MonsterTemplate.objects.create(name="Волк", intelligence="MOBILE", health=4, coins=5)
        wolf.attacks.create(effect="DAMAGE", value=1, speed=2)
        # У волка из 2 единственный выход в 1. На свободном ходу оттуда можно уйти в 5.
        game = assign(self.group, board(4, [instance(2, wolf)], walls=[0, 0, 3, 0, 0, 0, 0, 0]))

        def login():
            client = Client(enforce_csrf_checks=True)
            self.assertEqual(client.get("/api/auth/csrf/").status_code, 204)
            client.defaults["HTTP_X_CSRFTOKEN"] = client.cookies["csrftoken"].value
            response = client.post("/api/auth/login/", credentials, content_type="application/json")
            self.assertEqual(response.status_code, 200)
            client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {response.json()['access']}"
            return client

        def assert_busy(revision):
            denied = move(self.bob, game, "RIGHT", revision)
            self.assertEqual((denied.status_code, denied.json()["code"]), (409, "busy_cell"))
            state = self.bob.get(path(game)).json()
            self.assertEqual((state["position"], state["revision"], state["steps"]), (0, revision, 10 - revision))
            self.assertIsNone(state["battle"])

        first = login()
        start = move(first, game, "RIGHT").json()
        self.assertTrue(start["battle"]["monster_first"])
        bow = start["hero"]["weapons"][0]["id"]
        self.assertEqual(act(first, game, action="ATTACK", revision=1, item_id=bow).status_code, 200)
        saved = first.get(path(game)).json()
        self.assertEqual((saved["battle"]["health"], saved["hero"]["health"], saved["revision"]), (2, 3, 2))

        refresh = first.cookies["refresh"].value
        self.assertEqual(first.post("/api/auth/logout/").status_code, 204)
        self.assertFalse(first.cookies["refresh"].value)
        first.defaults.pop("HTTP_AUTHORIZATION")
        self.assertEqual(first.get(path(game)).status_code, 401)
        first.cookies["refresh"] = refresh
        self.assertEqual(first.post("/api/auth/refresh/").status_code, 401)

        assert_busy(0)
        self.assertEqual(move(self.bob, game, "UP").json()["position"], 4)
        self.clock.return_value += timedelta(seconds=1)
        self.assertEqual(move(self.bob, game, "DOWN", 1).json()["position"], 0)
        assert_busy(2)
        game.refresh_from_db()
        self.assertEqual(location(game, 2), 1)
        self.assertFalse(MonsterReward.objects.exists())

        returning = login()
        restored = returning.get(path(game)).json()
        self.assertEqual(restored, saved)
        self.assertEqual(self.win(returning, game, restored), 5)
        self.assertEqual(MonsterReward.objects.get().player_id, fighter.pk)
        free = move(self.bob, game, "RIGHT", 2).json()
        self.assertEqual((free["position"], free["battle"], free["hero"]["coins"]), (1, None, 0))

    def test_chaser_stays_in_battle_then_returns_for_everyone_at_midnight_utc_plus_four(self):
        hunter = MonsterTemplate.objects.create(name="Сова", intelligence="SMART", health=1, coins=5)
        hunter.attacks.create(effect="DAMAGE", value=1, speed=2)
        game = assign(self.group, board(4, [instance(2, hunter)]))
        # Сова переходит из 2 в 1 и начинает бой. Чужой шаг в 4 не должен её увести.
        first = move(self.alice, game, "RIGHT").json()
        self.assertTrue(first["battle"]["monster_first"])
        self.assertEqual(move(self.bob, game, "UP").json()["position"], 4)
        game.refresh_from_db()
        self.assertEqual(location(game, 2), 1)
        self.assertEqual(self.alice.get(path(game)).json()["battle"], first["battle"])
        self.assertEqual(self.win(self.alice, game, first), 5)
        self.assertEqual(move(self.alice, game, "LEFT", 2).json()["position"], 0)

        # До полуночи свободны и место победы, и исходная клетка совы.
        for revision, direction in enumerate(("DOWN", "RIGHT", "RIGHT"), 1):
            state = move(self.bob, game, direction, revision).json()
            self.assertIsNone(state["battle"])
        self.assertEqual((state["position"], state["hero"]["coins"]), (2, 0))
        self.assertEqual(MonsterReward.objects.count(), 1)

        self.clock.return_value += timedelta(seconds=1)
        # Ученик, оставшийся на точке появления, не начинает бой простым чтением карты.
        self.assertIsNone(self.bob.get(path(game)).json()["battle"])
        bow = state["hero"]["weapons"][0]["id"]
        self.assertEqual(act(self.bob, game, action="ATTACK", revision=4, item_id=bow).status_code, 409)
        second = move(self.alice, game, "RIGHT", 3).json()
        self.assertTrue(second["battle"]["monster_first"])
        self.assertEqual(self.win(self.alice, game, second), 10)
        self.assertEqual(MonsterReward.objects.filter(monster_id=hunter.pk).count(), 2)
        self.assertEqual(self.bob.get(path(game)).json()["hero"]["coins"], 0)

    def test_midnight_preserves_other_fight_on_patrol_spawn(self):
        owl = MonsterTemplate.objects.create(name="Сова", intelligence="SMART", health=1, coins=1)
        wolf = MonsterTemplate.objects.create(name="Волк", intelligence="MOBILE", health=2, coins=1)
        game = assign(self.group, board(4, [instance(1, owl), instance(2, wolf)]))
        game.slain_on = self.clock.return_value.date()
        game.slain = [1]
        game.patrols = {"2": {"at": 1, "seen": {"2": 1, "1": 2}}}
        game.save()
        first = move(self.alice, game, "RIGHT").json()
        self.assertEqual(first["encounter"]["name"], wolf.name)
        self.clock.return_value += timedelta(seconds=1)
        with patch("expeditions.group_services.timezone.now", return_value=self.clock.return_value):
            game.refresh_from_db()
            self.assertEqual(describe_positions(game)["monsters"], [
                {"type": "MONSTER", "index": 2, "monster_id": owl.pk},
                {"type": "MONSTER", "index": 1, "monster_id": wolf.pk},
            ])
        self.assertEqual(self.alice.get(path(game)).json()["battle"], first["battle"])
        self.assertEqual(move(self.bob, game, "RIGHT").json()["code"], "busy_cell")
        self.assertEqual(self.win(self.alice, game, first), 1)
        game.refresh_from_db()
        self.assertEqual(game.slain, [2])
        self.assertEqual(location(game, 1), 2)

    def test_only_one_student_can_open_a_mimic_until_its_next_spawn(self):
        weapon = ItemTemplate.objects.create(
            name="Клинок", category="WEAPON", damage=1, is_equippable=True, equipment_slot="hands",
        )
        mimic = MonsterTemplate.objects.create(
            name="Мимик", kind="MIMIC", health=1, coins=3, drop_item=weapon,
        )
        game = assign(self.group, board(4, [{"type": "CHEST", "index": 1, "monster_id": mimic.pk}]))
        for client in (self.alice, self.bob):
            self.assertTrue(move(client, game, "RIGHT").json()["can_open"])
        first = act(self.alice, game, action="OPEN", revision=1).json()
        self.assertEqual(first["encounter"]["kind"], "MIMIC")
        self.assertEqual(first["encounter"]["drop_chance"], 100)
        conflict = act(self.bob, game, action="OPEN", revision=1)
        self.assertEqual((conflict.status_code, conflict.json()["code"]), (409, "busy_cell"))
        waiting = self.bob.get(path(game)).json()
        self.assertEqual((waiting["position"], waiting["revision"], waiting["steps"]), (1, 1, 9))
        self.assertIsNone(waiting["battle"])
        self.assertEqual(self.win(self.alice, game, first), 3)
        empty = self.bob.get(path(game)).json()
        self.assertEqual((empty["cell"], empty["can_open"], empty["encounter"]), ("EMPTY", False, None))
        self.assertEqual(act(self.bob, game, action="OPEN", revision=1).status_code, 409)
        self.assertEqual(MonsterReward.objects.get().item_id, weapon.pk)

        self.clock.return_value += timedelta(seconds=1)
        self.assertTrue(self.bob.get(path(game)).json()["can_open"])
        second = act(self.bob, game, action="OPEN", revision=1).json()
        self.assertFalse(second["encounter"]["drop_item_available"])
        self.assertIsNone(second["encounter"]["drop_item_name"])
        self.assertEqual(second["encounter"]["drop_chance"], 0)
        with patch("catalog.rewards.randbelow") as roll:
            self.assertEqual(self.win(self.bob, game, second), 3)
            roll.assert_not_called()
        self.assertEqual(MonsterReward.objects.filter(item_id=weapon.pk).count(), 1)
        self.assertFalse(self.alice.get(path(game)).json()["can_open"])
        game.refresh_from_db()
        self.assertEqual(game.looted_mimics, [1])

        self.clock.return_value += timedelta(days=1)
        again = act(self.alice, game, action="OPEN", revision=3).json()
        self.assertFalse(again["encounter"]["drop_item_available"])
        self.assertIsNone(again["encounter"]["drop_item_name"])
        self.assertEqual(again["encounter"]["drop_chance"], 0)
        with patch("catalog.rewards.randbelow") as roll:
            self.assertEqual(self.win(self.alice, game, again), 6)
            roll.assert_not_called()
        self.assertEqual(MonsterReward.objects.filter(item_id=weapon.pk).count(), 1)
        self.assertEqual(MonsterTemplate.objects.get(pk=mimic.pk).drop_item_id, weapon.pk)

        other_group = StudyGroup.objects.create(name="Утро")
        parallel = assign(other_group, game.maze)
        other_player = bearer_client(student("other", other_group, steps=3))
        self.assertTrue(move(other_player, parallel, "RIGHT").json()["can_open"])
        fresh = act(other_player, parallel, action="OPEN", revision=1).json()
        self.assertEqual(fresh["encounter"]["drop_chance"], 100)
        self.assertEqual(self.win(other_player, parallel, fresh), 3)
        self.assertEqual(MonsterReward.objects.filter(item_id=weapon.pk).count(), 2)

    @patch("catalog.rewards.randbelow", side_effect=[99, 0, 0, 0, 0])
    def test_identical_mimics_each_drop_once_and_miss_leaves_next_player_a_chance(self, roll):
        weapon = ItemTemplate.objects.create(
            name="Посох", category="WEAPON", damage=13, is_equippable=True, equipment_slot="hands",
        )
        mimic = MonsterTemplate.objects.create(name="Сундук", kind="MIMIC", health=1, coins=3, drop_item=weapon)
        placements = [{"type": "CHEST", "index": index, "monster_id": mimic.pk} for index in (1, 2, 3)]
        game = assign(self.group, board(5, placements))
        for i, looted in enumerate(([], [2], [2, 3])):
            self.assertTrue(move(self.alice, game, "RIGHT", 3 * i).json()["can_open"])
            state = act(self.alice, game, action="OPEN", revision=3 * i + 1).json()
            self.assertEqual(state["encounter"]["drop_chance"], 25)
            self.assertEqual(self.win(self.alice, game, state), 3 * (i + 1))
            game.refresh_from_db()
            self.assertEqual(game.looted_mimics, looted)
        self.assertEqual(roll.call_count, 3)
        self.assertEqual(MonsterReward.objects.filter(item_id=weapon.pk).count(), 2)

        self.clock.return_value += timedelta(days=1)
        for i, chance in enumerate((25, 0, 0)):
            self.assertTrue(move(self.bob, game, "RIGHT", 3 * i).json()["can_open"])
            state = act(self.bob, game, action="OPEN", revision=3 * i + 1).json()
            self.assertEqual(state["encounter"]["drop_chance"], chance)
            self.assertEqual(self.win(self.bob, game, state), 3 * (i + 1))
        game.refresh_from_db()
        self.assertCountEqual(game.looted_mimics, [1, 2, 3])
        self.assertEqual(roll.call_count, 4)
        self.assertEqual(MonsterReward.objects.filter(item_id=weapon.pk).count(), 3)

        game.ended_at = self.clock.return_value
        game.save(update_fields=["ended_at"])
        repeat = assign(self.group, game.maze)
        self.assertTrue(move(self.alice, repeat, "RIGHT").json()["can_open"])
        state = act(self.alice, repeat, action="OPEN", revision=1).json()
        self.assertEqual(state["encounter"]["drop_chance"], 25)
        self.assertEqual(self.win(self.alice, repeat, state), 12)
        self.assertEqual(roll.call_count, 5)
        self.assertEqual(MonsterReward.objects.filter(item_id=weapon.pk).count(), 4)

    def test_failed_inventory_transaction_does_not_consume_a_group_drop(self):
        weapon = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", damage=1, is_equippable=True, equipment_slot="hands",
        )
        mimic = MonsterTemplate.objects.create(name="Сундук", kind="MIMIC", health=1, coins=3, drop_item=weapon)
        game = assign(self.group, board(4, [{"type": "CHEST", "index": 1, "monster_id": mimic.pk}]))
        self.assertTrue(move(self.alice, game, "RIGHT").json()["can_open"])
        state = act(self.alice, game, action="OPEN", revision=1).json()
        with patch("expeditions.combat.receive_reward", side_effect=StateConflict("Ошибка инвентаря.")):
            reply = act(self.alice, game, action="ATTACK", revision=2, item_id=state["hero"]["weapons"][0]["id"])
        self.assertEqual(reply.status_code, 409)
        game.refresh_from_db()
        self.assertEqual((game.slain, game.looted_mimics), ([], []))
        self.assertFalse(MonsterReward.objects.exists())
        self.assertEqual(self.win(self.alice, game, state), 3)
        game.refresh_from_db()
        self.assertEqual((game.slain, game.looted_mimics), ([1], [1]))
        self.assertEqual(MonsterReward.objects.get().item_id, weapon.pk)

    def test_old_weapon_drops_only_mark_unambiguous_mimic_cells(self):
        weapon = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", damage=2, is_equippable=True, equipment_slot="hands",
        )
        potion = ItemTemplate.objects.create(name="Зелье", category="CONSUMABLE")
        edited = ItemTemplate.objects.create(
            name="Старый меч", category="WEAPON", damage=2, is_equippable=True, equipment_slot="hands",
        )
        mimic = MonsterTemplate.objects.create(name="Мимик", kind="MIMIC", health=1, coins=1, drop_item=weapon)
        objects = [{"type": "CHEST", "index": 1, "monster_id": mimic.pk}]
        games = [assign(self.group, board(4, objects)) for _ in range(5)]
        for idx, item in enumerate((weapon, potion, weapon, edited)):
            player = student(f"player{idx}", self.group)
            Progress.objects.create(student=player, assignment=games[idx], position=1, visited=[0, 1])
            if idx == 2:
                Progress.objects.create(student=player, assignment=games[4], position=1, visited=[0, 1])
            MonsterReward.objects.create(
                victory_id=uuid4(), player=player, monster_id=mimic.pk, monster_name=mimic.name,
                coins=1, item_id=item.pk, item_name=item.name,
            )
        edited.damage = 6
        edited.save()
        waiting = student("waiting", self.group)
        # У снимка награды известна точная клетка даже при двух одинаковых мимиках.
        pair = assign(self.group, board(4, [*objects, {**objects[0], "index": 2}]))
        current = Progress.objects.create(student=waiting, assignment=pair, position=2, visited=[0, 1, 2])
        PendingLoot.objects.create(
            inventory=Inventory.objects.create(owner=waiting), progress=current,
            snapshot={"id": weapon.pk, "category": "WEAPON", "name": weapon.name},
        )
        migration = import_module("expeditions.migrations.0018_group_mimic_weapons")
        migration.mark_previous_drops(apps, connection.schema_editor())
        for game in [*games, pair]:
            game.refresh_from_db()
        self.assertEqual([game.looted_mimics for game in games], [[1], [], [], [], []])
        self.assertEqual(pair.looted_mimics, [2])
