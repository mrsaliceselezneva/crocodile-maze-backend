from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.db import connections
from django.test import TestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from catalog.models import ItemTemplate, MonsterReward, MonsterTemplate
from inventory.models import InventoryItem, PendingLoot
from inventory.services import get_items
from inventory.starter import POTION, item
from users.testing import RoleTransactionTestCase, bearer_client

from .models import Membership, Progress, StudyGroup
from .test_game import GAMES, assign, move, path, student

JSON = "application/json"


def chest(group, prize):
    game = assign(group)
    mimic = MonsterTemplate.objects.create(
        name="Сундук", kind="MIMIC", health=1, drop_item=prize, coins=7,
    )
    maze = game.maze
    maze.placements = maze.placements[:2] + [
        {"index": 3, "type": "CHEST", "monster_id": mimic.pk},
        {"index": 4, "type": "MERCHANT"},
    ]
    maze.save(update_fields=["placements"])
    return game


def act(client, game, action, revision, **data):
    return client.post(path(game) + "action/", {
        "action": action, "revision": revision, **data,
    }, content_type=JSON)


def win(client, game, bow):
    move(client, game, "UP", 0)
    with patch("expeditions.chests.randbelow", return_value=9999):
        act(client, game, "OPEN", 1)
    with patch("expeditions.dice.randint", return_value=15), patch("catalog.rewards.randbelow", return_value=0):
        return act(client, game, "ATTACK", 2, item_id=bow)


class LootTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = StudyGroup.objects.create(name="Лес")
        cls.other_group = StudyGroup.objects.create(name="Горы")
        cls.prize = ItemTemplate.objects.create(
            name="Посох", category="WEAPON", size="LARGE", damage=1,
            is_equippable=True, equipment_slot="hands", description="Из ясеня",
        )
        cls.prize.effects.create(code="health", value=5)
        cls.game = chest(cls.group, cls.prize)
        cls.another = assign(cls.other_group)
        cls.player = student("river", cls.group, cls.other_group, steps=6)
        cls.other = student("forest", cls.group, steps=6)

    def setUp(self):
        self.client = bearer_client(self.player)
        self.bow, _, self.dagger = get_items(self.player.pk)
        self.left = self.player.inventory.items.create(slot="bag_1", snapshot=POTION)
        self.right = self.player.inventory.items.create(slot="bag_2", snapshot=POTION)
        self.third = self.player.inventory.items.create(slot="bag_3", snapshot=POTION)

    def victory(self):
        response = win(self.client, self.game, self.bow.pk)
        self.assertEqual(response.status_code, 200, response.content)
        state = response.json()
        self.assertEqual((state["event"], state["revision"], state["steps"]), ("VICTORY", 3, 5))
        self.assertEqual((state["hero"]["coins"], state["directions"]), (7, []))
        self.assertNotIn("pending", state["hero"])
        self.assertEqual(state["hero"]["loot"]["name"], "Посох")
        return state["hero"]["loot"]

    def test_choice_survives_reload_and_blocks_actions_on_all_maps_until_leave(self):
        old = self.player.inventory.pending.create(snapshot=POTION)
        self.assertNotIn("loot_assignment_id", self.client.get(GAMES).json())
        loot = self.victory()
        self.assertEqual(self.client.get(GAMES).json()["loot_assignment_id"], self.game.pk)
        self.assertEqual(self.client.get(path(self.game)).json()["hero"]["loot"], loot)
        self.assertIsNone(self.client.get(path(self.another)).json()["hero"]["loot"])
        other = bearer_client(self.other)
        self.assertNotIn("loot_assignment_id", other.get(GAMES).json())
        self.assertIsNone(other.get(path(self.game)).json()["hero"]["loot"])
        self.assertEqual(act(other, self.game, "TAKE", 0, item_id=loot["id"]).status_code, 409)
        self.assertEqual(act(self.client, self.game, "CLAIM", 3, item_id=old.pk).status_code, 400)
        for game, revision, direction in ((self.game, 3, "RIGHT"), (self.another, 0, "UP")):
            self.assertEqual(move(self.client, game, direction, revision).status_code, 409)
            self.assertEqual(act(self.client, game, "BUY", revision, item_id=0).status_code, 409)
        self.assertEqual(act(self.client, self.another, "LEAVE", 0, item_id=loot["id"]).status_code, 409)
        self.assertEqual(act(self.client, self.game, "TAKE", 3, item_id=old.pk).status_code, 409)
        self.assertEqual(self.client.post(
            "/api/inventory/discard/", {"id": self.left.pk}, content_type=JSON
        ).status_code, 409)
        before = list(self.player.inventory.items.values())
        left = act(self.client, self.game, "LEAVE", 3, item_id=loot["id"]).json()
        self.assertEqual((left["revision"], left["hero"]["coins"], left["steps"]), (4, 7, 5))
        self.assertIsNone(left["hero"]["loot"])
        self.assertEqual(list(self.player.inventory.items.values()), before)
        self.assertEqual(self.player.inventory.pending.get(), old)
        self.assertNotIn("loot_assignment_id", self.client.get(GAMES).json())
        self.assertEqual(act(self.client, self.game, "TAKE", 4, item_id=loot["id"]).status_code, 409)
        self.assertEqual(move(self.client, self.another, "UP", 0).status_code, 200)

    def test_declining_loot_consumes_the_mimic_drop_for_everyone_even_after_midnight(self):
        loot = self.victory()
        self.game.refresh_from_db()
        self.assertEqual(self.game.looted_mimics, [3])
        left = act(self.client, self.game, "LEAVE", 3, item_id=loot["id"])
        self.assertEqual(left.status_code, 200)
        other = bearer_client(self.other)
        bow = get_items(self.other.pk)[0]
        with (
            patch("expeditions.game.current_time", return_value=timezone.now() + timedelta(days=1)),
            patch("expeditions.dice.randint", return_value=15),
            patch("catalog.rewards.randbelow") as roll,
        ):
            self.assertTrue(move(other, self.game, "UP").json()["can_open"])
            opened = act(other, self.game, "OPEN", 1)
            self.assertEqual(opened.status_code, 200, opened.content)
            self.assertEqual(opened.json()["encounter"]["drop_chance"], 0)
            again = act(other, self.game, "ATTACK", 2, item_id=bow.pk).json()
            self.assertEqual((again["event"], again["hero"]["coins"]), ("VICTORY", 7))
            self.assertIsNone(again["hero"]["loot"])
            roll.assert_not_called()
        self.assertEqual(MonsterReward.objects.filter(item_id=self.prize.pk).count(), 1)

    def test_invalid_or_foreign_discard_is_atomic_and_snapshot_survives_catalog_changes(self):
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        self.prize.image.save("prize.png", ContentFile(b"prize"))
        loot = self.victory()
        self.assertEqual((loot["size"], loot["price"], loot["has_image"]), ("LARGE", 0, True))
        url = path(self.game) + f"offer-image/{loot['id']}/"
        self.assertEqual(bearer_client(self.other).get(url).status_code, 404)
        self.prize.image.delete()
        self.prize.name = "Изменено"
        self.prize.save()
        self.prize.effects.all().delete()
        self.assertEqual(b"".join(self.client.get(url).streaming_content), b"prize")
        foreign = get_items(self.other.pk)[0].pk
        before = list(self.player.inventory.items.values())
        for ids, status in (
            ([], 409), ([self.left.pk], 409), ([foreign, self.left.pk], 409),
            ([self.left.pk, self.left.pk], 400), ([1, 2, 3], 400), ([False], 400), (["1"], 400),
            ([-1], 400), (None, 400),
        ):
            with self.subTest(ids=ids):
                result = act(self.client, self.game, "TAKE", 3, item_id=loot["id"], discard_ids=ids)
                self.assertEqual(result.status_code, status, result.content)
        for action in ("LEAVE", "BUY", "USE"):
            self.assertEqual(act(
                self.client, self.game, action, 3, item_id=loot["id"], discard_ids=[self.left.pk],
            ).status_code, 400)
        self.assertEqual(list(self.player.inventory.items.values()), before)
        self.assertEqual(self.client.get(path(self.game)).json()["hero"]["loot"], loot)
        ids = [self.left.pk, self.right.pk]
        with self.captureOnCommitCallbacks(execute=True):
            result = act(self.client, self.game, "TAKE", 3, item_id=loot["id"], discard_ids=ids)
        self.assertEqual(result.status_code, 200, result.content)
        state = result.json()
        self.assertEqual((state["event"], state["revision"], state["steps"]), ("TAKE", 4, 5))
        self.assertIsNone(state["hero"]["loot"])
        self.assertEqual(state["hero"]["coins"], 7)
        self.assertFalse(InventoryItem.objects.filter(pk__in=ids).exists())
        self.assertTrue(InventoryItem.objects.filter(pk=foreign).exists())
        prize = self.player.inventory.items.get(slot="bag_1")
        self.assertEqual(prize.snapshot["name"], "Посох")
        self.assertEqual(prize.snapshot["effects"], [{"code": "health", "value": 5}])
        with prize.image.open("rb") as stream:
            self.assertEqual(stream.read(), b"prize")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(act(self.client, self.game, "TAKE", 3, item_id=loot["id"]).status_code, 409)
        self.assertEqual(MonsterReward.objects.filter(player=self.player).count(), 1)
        self.assertFalse(self.player.inventory.pending.exists())

    def test_take_large_loot_into_last_two_slots(self):
        loot = self.victory()
        result = act(self.client, self.game, "TAKE", 3, item_id=loot["id"],
                     discard_ids=[self.right.pk, self.third.pk])
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(self.player.inventory.items.get(slot="bag_1"), self.left)
        self.assertEqual(self.player.inventory.items.get(slot="bag_2").snapshot["size"], "LARGE")

    def test_move_before_take_never_requires_discarding_an_item(self):
        self.left.snapshot = item("armor", "Куртка", "", "ARMOR", "FULL", defense=1)
        self.left.save()
        self.right.delete()
        loot = self.victory()
        self.assertEqual(self.client.post(
            "/api/inventory/move/", {"id": self.left.pk, "slot": "armor_1"}, content_type=JSON
        ).status_code, 200)
        result = act(self.client, self.game, "TAKE", 3, item_id=loot["id"], discard_ids=[])
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(self.player.inventory.items.count(), 6)
        self.assertEqual(self.player.inventory.items.get(slot="bag_1").snapshot["size"], "LARGE")

    def test_last_weapon_is_protected_and_one_discard_can_be_enough(self):
        loot = self.victory()
        # Незаконченная выдача зелья из старой версии тоже должна поддерживать TAKE.
        PendingLoot.objects.filter(pk=loot["id"]).update(snapshot=POTION)
        result = act(self.client, self.game, "TAKE", 3, item_id=loot["id"],
                     discard_ids=[self.bow.pk, self.dagger.pk])
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.player.inventory.items.count(), 6)
        result = act(self.client, self.game, "TAKE", 3, item_id=loot["id"], discard_ids=[self.left.pk])
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.player.inventory.items.count(), 6)

    def test_closed_map_cannot_keep_another_map_locked(self):
        loot = self.victory()
        self.game.winner = self.other
        self.game.won_at = timezone.now() - timedelta(days=1)
        self.game.save()
        self.assertEqual(self.client.get(GAMES).json()["loot_assignment_id"], self.game.pk)
        self.game.won_at -= timedelta(days=1)
        self.game.save()
        self.assertIsNone(self.client.get(path(self.game)).json()["hero"]["loot"])
        self.assertNotIn("loot_assignment_id", self.client.get(GAMES).json())
        self.assertEqual(act(self.client, self.game, "TAKE", 3, item_id=loot["id"]).status_code, 409)
        self.assertEqual(move(self.client, self.another, "UP", 0).status_code, 200)

    def test_rejoining_group_cannot_restore_the_offer(self):
        self.victory()
        self.group.memberships.filter(student=self.player).delete()
        Membership.objects.create(group=self.group, student=self.player)
        self.assertIsNone(self.client.get(path(self.game)).json()["hero"]["loot"])
        self.assertEqual(move(self.client, self.game, "RIGHT", 3).status_code, 200)

    def test_removed_assignment_does_not_transfer_loot_to_a_new_run(self):
        loot = self.victory()
        self.game.ended_at = timezone.now()
        self.game.save()
        replacement = assign(self.group, self.game.maze)
        self.assertNotIn("loot_assignment_id", self.client.get(GAMES).json())
        self.assertEqual(act(self.client, self.game, "TAKE", 3, item_id=loot["id"]).status_code, 404)
        self.assertEqual(act(self.client, replacement, "TAKE", 0, item_id=loot["id"]).status_code, 409)
        self.assertEqual(move(self.client, replacement, "UP", 0).status_code, 200)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentLootTests(RoleTransactionTestCase):
    def test_parallel_take_or_leave_only_resolves_once(self):
        group = StudyGroup.objects.create(name="Группа")
        game = chest(group, ItemTemplate.objects.create(
            name="Меч", category="WEAPON", damage=1, is_equippable=True, equipment_slot="hands",
        ))
        player = student("player", group, steps=1)
        bow = get_items(player.pk)[0]
        for slot in ("bag_1", "bag_2", "bag_3"):
            extra = player.inventory.items.create(slot=slot, snapshot=POTION)
        loot = win(bearer_client(player), game, bow.pk).json()["hero"]["loot"]
        ready = Barrier(2, timeout=10)

        def submit(action):
            try:
                client = bearer_client(player)
                ready.wait()
                data = {"discard_ids": [extra.pk]} if action == "TAKE" else {}
                return act(client, game, action, 3, item_id=loot["id"], **data).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            take, leave = pool.map(submit, ("TAKE", "LEAVE"))
        self.assertCountEqual([take, leave], [200, 409])
        self.assertEqual(InventoryItem.objects.filter(pk=extra.pk).exists(), leave == 200)
        self.assertEqual(player.inventory.items.count(), 6)
        self.assertEqual(Progress.objects.get(student=player).revision, 4)
        self.assertFalse(PendingLoot.objects.filter(inventory_id=player.pk).exists())
