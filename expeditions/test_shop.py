from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.db import connections
from django.test import TestCase, override_settings, skipUnlessDBFeature

from catalog.models import ItemTemplate
from inventory.models import Inventory
from inventory.trade import _draw_equipment
from inventory.starter import LARGE_MANA_POTION, LARGE_POTION, MANA_POTION
from inventory.services import get_items
from users.testing import RoleTransactionTestCase, bearer_client

from .models import DailyShop, StudyGroup
from .test_game import assign, move, path, student


def market(group):
    game = assign(group)
    maze = game.maze
    maze.camps, maze.merchants = 0, 2
    maze.placements = maze.placements[:2] + [
        {"index": cell, "type": "MERCHANT"} for cell in (3, 4)
    ]
    maze.save(update_fields=["placements", "camps", "merchants"])
    return game


def customer(name, group):
    player = student(name, group, steps=10)
    get_items(player.pk)
    Inventory.objects.filter(pk=player.pk).update(coins=40)
    return player


def buy(client, game, item_id, revision=1, **extra):
    return client.post(
        path(game) + "action/",
        {"revision": revision, "action": "BUY", "item_id": item_id, **extra},
        content_type="application/json",
    )


def quantities(shop):
    return [offer["remaining"] for offer in shop["buy"]]


class SharedShopTests(TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch(
            "expeditions.game.current_time", return_value=datetime(2027, 1, 19, 19, 59, 59, tzinfo=UTC),
        ))
        self.potion = self.enterContext(patch("inventory.trade.choice", return_value=0))
        self.mana = -6
        self.potion.side_effect = lambda ids: self.mana if -6 in ids else self.potion.return_value
        group = StudyGroup.objects.create(name="Лес")
        self.game = market(group)
        self.url = path(self.game)
        self.alice = bearer_client(customer("alice", group))
        self.bob = bearer_client(customer("bob", group))
        self.catalog = [
            ItemTemplate.objects.create(name=f"Куртка {i}", category="ARMOR", defense=1)
            for i in range(6)
        ]

    def test_one_shared_draw_and_no_overselling_or_client_prices(self):
        shop = move(self.alice, self.game).json()["shop"]
        self.assertEqual(shop, move(self.bob, self.game).json()["shop"])
        self.assertEqual(shop, self.alice.get(self.url).json()["shop"])
        self.assertEqual(quantities(shop), [2, 1, 1, 1, 2, 1])
        self.assertEqual([row["offer_index"] for row in shop["buy"]], list(range(6)))
        selected = shop["buy"][1]["id"]
        hidden = next(row.pk for row in self.catalog if row.pk not in {o["id"] for o in shop["buy"]})
        self.assertEqual(buy(self.alice, self.game, hidden).status_code, 409)
        self.assertEqual(buy(self.alice, self.game, selected, price=0).status_code, 400)
        self.assertEqual(buy(self.alice, self.game, selected, remaining=5).status_code, 400)
        self.assertEqual(buy(self.alice, self.game, selected, offer_index=0).status_code, 409)
        self.assertEqual(buy(self.alice, self.game, selected, offer_index=7).status_code, 400)
        self.assertEqual(self.alice.get(self.url).json()["shop"], shop)
        self.assertEqual(buy(self.alice, self.game, selected, offer_index=1).json()["hero"]["coins"], 36)
        self.assertEqual(buy(self.bob, self.game, selected, offer_index=1).status_code, 409)
        self.assertEqual(buy(self.alice, self.game, 0, 2).json()["shop"]["buy"][0]["remaining"], 1)
        self.assertEqual(buy(self.bob, self.game, 0).json()["hero"]["coins"], 36)
        self.assertEqual(buy(self.bob, self.game, 0, 2).status_code, 409)
        state = self.bob.get(self.url).json()
        self.assertEqual((state["revision"], state["steps"], state["hero"]["coins"]), (2, 9, 36))
        self.assertEqual(quantities(state["shop"]), [0, 0, 1, 1, 2, 1])

    def test_midnight_utc_plus_four_and_independent_merchants(self):
        first = move(self.alice, self.game).json()["shop"]
        self.assertEqual(first["resets_at"], "2027-01-20T00:00:00+04:00")
        self.assertEqual(buy(self.alice, self.game, 0).status_code, 200)
        self.potion.return_value = -4
        other = move(self.alice, self.game, "RIGHT", 2).json()["shop"]
        self.assertEqual((other["buy"][0]["id"], quantities(other)[0]), (-4, 2))
        back = move(self.alice, self.game, "LEFT", 3).json()["shop"]
        self.assertEqual((back["buy"][0]["id"], quantities(back)[0]), (0, 1))
        group = StudyGroup.objects.create(name="Другая группа")
        game = assign(group, self.game.maze)
        outsider = bearer_client(customer("other", group))
        self.assertEqual(quantities(move(outsider, game).json()["shop"])[0], 2)
        ItemTemplate.objects.update(is_active=False)
        added = ItemTemplate.objects.create(name="Новый", category="ARMOR", defense=2)
        self.assertEqual(quantities(self.alice.get(self.url).json()["shop"]), [1, 2, 1])
        self.clock.return_value += timedelta(seconds=1)
        self.assertEqual(buy(self.alice, self.game, 0, 4).status_code, 409)
        state = self.alice.get(self.url).json()
        self.assertEqual([row["id"] for row in state["shop"]["buy"]], [-4, added.pk, added.pk, added.pk, -6, -5])
        self.assertEqual(quantities(state["shop"]), [2, 1, 1, 1, 2, 1])
        self.assertEqual(state["shop"]["resets_at"], "2027-01-21T00:00:00+04:00")
        self.assertEqual((state["revision"], state["hero"]["coins"]), (4, 36))
        self.assertEqual(DailyShop.objects.count(), 3)

    def test_single_sword_fills_three_independent_slots(self):
        ItemTemplate.objects.all().delete()
        sword = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", damage=10, is_equippable=True, equipment_slot="hands",
        )
        shop = move(self.alice, self.game).json()["shop"]
        self.assertEqual([row["id"] for row in shop["buy"]], [0, sword.pk, sword.pk, sword.pk, -6, -5])
        self.assertEqual([row["price"] for row in shop["buy"]], [4, 13, 13, 13, 4, 10])
        for pk in (-1, -2, -3, -4):
            self.assertEqual(buy(self.alice, self.game, pk).status_code, 409)
        self.assertEqual(move(self.bob, self.game).json()["shop"], shop)
        first = buy(self.alice, self.game, sword.pk, offer_index=2).json()
        self.assertEqual(quantities(first["shop"]), [2, 1, 0, 1, 2, 1])
        self.assertEqual(first["hero"]["coins"], 27)
        self.assertEqual(buy(self.bob, self.game, sword.pk, offer_index=2).status_code, 409)
        second = buy(self.bob, self.game, sword.pk, offer_index=3).json()
        self.assertEqual(quantities(second["shop"]), [2, 1, 0, 0, 2, 1])
        last = buy(self.alice, self.game, sword.pk, revision=2, offer_index=1).json()
        self.assertEqual(quantities(last["shop"]), [2, 0, 0, 0, 2, 1])
        self.assertEqual(last["hero"]["coins"], 14)

    def test_large_potion_pair_and_insufficient_room(self):
        self.potion.return_value = -4
        ItemTemplate.objects.all().delete()
        potion = ItemTemplate.objects.create(name="Настой", category="CONSUMABLE")
        shop = move(self.alice, self.game).json()["shop"]
        self.assertEqual(quantities(shop), [2, 2, 1])
        row = shop["buy"][0]
        self.assertEqual((row["id"], row["effects"], row["size"], row["price"], row["action_type"]),
                         (-4, LARGE_POTION["effects"], "LARGE", 8, "QUICK"))
        self.assertEqual(buy(self.alice, self.game, potion.pk).status_code, 409)
        bought = buy(self.alice, self.game, -4, offer_index=0).json()
        self.assertEqual((quantities(bought["shop"]), bought["hero"]["coins"]), ([1, 2, 1], 32))
        entry = Inventory.objects.get(owner__username="alice").items.get(slot="bag_1")
        self.assertEqual(entry.snapshot, LARGE_POTION)
        self.assertEqual(buy(self.alice, self.game, -4, revision=2, offer_index=0).status_code, 409)
        self.assertEqual(quantities(move(self.bob, self.game).json()["shop"]), [1, 2, 1])
        self.assertEqual(quantities(buy(self.bob, self.game, -4).json()["shop"]), [0, 2, 1])
        self.assertEqual(self.alice.get(self.url).json()["hero"]["coins"], 32)

    def test_legacy_slots_preserve_purchases_without_rerolling_real_offers(self):
        pk = self.catalog[0].pk
        ItemTemplate.objects.exclude(pk=pk).delete()
        shop = DailyShop.objects.create(
            assignment=self.game, position=3, day=self.clock.return_value.date(), offers=[
                {"id": 0, "remaining": 1}, {"id": pk, "remaining": 0},
                {"id": -1, "remaining": 1}, {"id": -3, "remaining": 0},
            ],
        )
        shown = move(self.alice, self.game).json()["shop"]
        self.assertEqual([row["id"] for row in shown["buy"]], [0, pk, pk, pk, -6, -5])
        self.assertEqual(quantities(shown), [1, 0, 1, 0, 2, 1])
        shop.refresh_from_db()
        self.assertEqual(shop.offers[2], {"id": pk, "remaining": 1})
        self.assertEqual(move(self.bob, self.game).json()["shop"], shown)
        self.potion.assert_called_once_with((-6, -7))

    def test_spell_has_its_own_shelf_and_mana_is_independent_of_health_potions(self):
        self.mana = -7
        spell = ItemTemplate.objects.create(
            name="Гроза", category="SPELL", damage=5, magic_effect="THUNDER", mana_cost=3, size="LARGE",
        )
        shop = move(self.alice, self.game).json()["shop"]
        rows = shop["buy"]
        self.assertEqual(quantities(shop), [2, 1, 1, 1, 2, 1, 1])
        self.assertEqual([row["offer_index"] for row in rows], list(range(7)))
        self.assertEqual([row["category"] for row in rows[1:4]], ["ARMOR"] * 3)
        self.assertEqual([row["id"] for row in (rows[0], *rows[4:])], [0, -7, spell.pk, -5])
        self.assertEqual(
            (rows[4]["size"], rows[4]["effects"], rows[4]["price"], rows[4]["action_type"]),
            ("LARGE", [{"code": "mana", "value": 5}], 8, "QUICK"),
        )
        self.assertEqual(
            (rows[5]["magic_effect"], rows[5]["mana_cost"], rows[5]["price"], rows[5]["allowed_stats"]),
            ("THUNDER", 3, 8, ["intellect"]),
        )
        self.assertEqual(move(self.bob, self.game).json()["shop"], shop)
        self.assertEqual(buy(self.alice, self.game, spell.pk, offer_index=5).json()["hero"]["coins"], 32)
        self.assertEqual(buy(self.bob, self.game, spell.pk, offer_index=5).status_code, 409)
        result = buy(self.alice, self.game, -7, 2, offer_index=4).json()
        self.assertEqual((quantities(result["shop"]), result["hero"]["coins"]), ([2, 1, 1, 1, 1, 0, 1], 24))
        items = Inventory.objects.get(owner__username="alice").items
        self.assertEqual(items.get(slot="bag_1").snapshot, LARGE_MANA_POTION)
        self.assertEqual(items.get(slot="spell_1").snapshot["id"], spell.pk)
        self.assertEqual(buy(self.bob, self.game, -5, offer_index=6).status_code, 200)

    def test_existing_tent_and_potion_keep_their_indices_and_additions_never_reroll(self):
        ItemTemplate.objects.all().delete()
        spell = ItemTemplate.objects.create(name="Эхо", category="SPELL", magic_effect="ECHO", damage=0, mana_cost=2)
        existing = [{"id": -4, "remaining": 1}, {"id": -5, "remaining": 0}]
        daily = DailyShop.objects.create(
            assignment=self.game, position=3, day=self.clock.return_value.date(), offers=existing,
        )
        shop = move(self.alice, self.game).json()["shop"]
        self.assertEqual([row["id"] for row in shop["buy"]], [-4, -5, -6, spell.pk])
        self.assertEqual(quantities(shop), [1, 0, 2, 1])
        self.assertEqual(shop["buy"][2]["price"], 4)
        self.assertEqual(shop["buy"][2]["effects"], [{"code": "mana", "value": 2}])
        self.assertEqual(buy(self.alice, self.game, -6, offer_index=2).json()["hero"]["coins"], 36)
        self.assertEqual(Inventory.objects.get(owner__username="alice").items.get(slot="bag_1").snapshot, MANA_POTION)
        self.mana = -7
        self.assertEqual(buy(self.alice, self.game, -6, 2, offer_index=2).status_code, 200)
        self.assertEqual(quantities(move(self.bob, self.game).json()["shop"]), [1, 0, 0, 1])
        self.assertEqual(buy(self.bob, self.game, -6, offer_index=2).status_code, 409)
        daily.refresh_from_db()
        self.assertEqual(daily.offers[:2], existing)
        self.potion.assert_called_once_with((-6, -7))

    def test_all_equipment_enters_every_draw_with_weight_inverse_to_price(self):
        ItemTemplate.objects.exclude(pk=self.catalog[0].pk).delete()
        weapon = ItemTemplate.objects.create(
            name="Копьё", category="WEAPON", damage=3, is_equippable=True, equipment_slot="hands",
        )
        shield = ItemTemplate.objects.create(
            name="Щит", category="SHIELD", defense=3, is_equippable=True, equipment_slot="hands", rarity="RARE",
        )
        shield.effects.create(code="speed", value=1)
        ItemTemplate.objects.create(name="Настой", category="CONSUMABLE")
        with patch("inventory.trade.choices", return_value=[weapon.pk] * 3) as draw:
            self.assertEqual(_draw_equipment(3), [weapon.pk] * 3)
        self.assertEqual(draw.call_args.kwargs["k"], 3)
        weights = dict(zip(draw.call_args.args[0], draw.call_args.kwargs["weights"]))
        self.assertEqual(weights, {self.catalog[0].pk: 1/4, weapon.pk: 1/6, shield.pk: 1/16})

    def test_only_active_items_on_todays_shelf_expose_an_image(self):
        with TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            for item in self.catalog:
                item.image.save("armor.png", ContentFile(b"image"))
            stock = {row["id"] for row in move(self.alice, self.game).json()["shop"]["buy"]}
            for item in self.catalog:
                url = self.url + f"offer-image/{item.pk}/"
                response = self.alice.get(url)
                self.assertEqual(response.status_code, 200 if item.pk in stock else 404)
                if item.pk in stock:
                    self.assertEqual(b"".join(response.streaming_content), b"image")
            shown = next(item for item in self.catalog if item.pk in stock)
            url = self.url + f"offer-image/{shown.pk}/"
            self.clock.return_value += timedelta(seconds=1)
            self.assertEqual(self.alice.get(url).status_code, 404)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentShopTests(RoleTransactionTestCase):
    @patch("expeditions.game.current_time", return_value=datetime(2027, 1, 19, 19, 59, 59, tzinfo=UTC))
    def test_players_race_for_last_item_while_another_reloads(self, clock):
        group = StudyGroup.objects.create(name="Лес")
        game = market(group)
        item = ItemTemplate.objects.create(name="Куртка", category="ARMOR", defense=1)
        clients = [bearer_client(customer(name, group)) for name in ("alice", "bob", "reader")]
        for client in clients:
            self.assertEqual(move(client, game).status_code, 200)
        clock.return_value += timedelta(seconds=1)
        barrier = Barrier(3, timeout=10)

        def submit(client, read):
            try:
                barrier.wait()
                fresh = client.get(path(game)).json()["shop"]
                self.assertEqual(fresh["resets_at"], "2027-01-21T00:00:00+04:00")
                response = client.get(path(game)) if read else buy(client, game, item.pk, offer_index=2)
                return response.status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=3) as pool:
            a, b, reader = [pool.submit(submit, client, i == 2) for i, client in enumerate(clients)]
            self.assertCountEqual([a.result(), b.result()], [200, 409])
            self.assertEqual(reader.result(), 200)
        states = [client.get(path(game)).json() for client in clients]
        self.assertCountEqual([state["hero"]["coins"] for state in states], [36, 40, 40])
        self.assertTrue(all(quantities(state["shop"]) == [2, 1, 0, 1, 2, 1] for state in states))
