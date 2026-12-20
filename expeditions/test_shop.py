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
    return {offer["id"]: offer["remaining"] for offer in shop["buy"]}


class SharedShopTests(TestCase):
    def setUp(self):
        clock = patch(
            "expeditions.game.current_time", return_value=datetime(2027, 1, 19, 19, 59, 59, tzinfo=UTC),
        )
        self.clock = clock.start()
        self.addCleanup(clock.stop)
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
        self.assertEqual(len(shop["buy"]), 4)
        stock = quantities(shop)
        self.assertEqual(len(stock), 4)
        self.assertEqual(list(stock.values()), [2, 1, 1, 1])
        self.assertTrue(all(pk >= 0 for pk in stock))
        selected = shop["buy"][1]["id"]
        hidden = next(row.pk for row in self.catalog if row.pk not in stock)
        self.assertEqual(buy(self.alice, self.game, hidden).status_code, 409)
        self.assertEqual(buy(self.alice, self.game, -1).status_code, 409)
        self.assertEqual(buy(self.alice, self.game, selected, price=0).status_code, 400)
        self.assertEqual(buy(self.alice, self.game, selected, remaining=5).status_code, 400)
        self.assertEqual(self.alice.get(self.url).json()["shop"], shop)
        self.assertEqual(buy(self.alice, self.game, selected).json()["hero"]["coins"], 36)
        self.assertEqual(buy(self.bob, self.game, selected).status_code, 409)
        self.assertEqual(buy(self.alice, self.game, 0, 2).json()["shop"]["buy"][0]["remaining"], 1)
        self.assertEqual(buy(self.bob, self.game, 0).json()["hero"]["coins"], 36)
        self.assertEqual(buy(self.bob, self.game, 0, 2).status_code, 409)
        state = self.bob.get(self.url).json()
        self.assertEqual((state["revision"], state["steps"], state["hero"]["coins"]), (2, 9, 36))
        self.assertEqual(quantities(state["shop"]), {**stock, 0: 0, selected: 0})

    def test_midnight_utc_plus_four_and_independent_merchants(self):
        first = move(self.alice, self.game).json()["shop"]
        self.assertEqual(first["resets_at"], "2027-01-20T00:00:00+04:00")
        self.assertEqual(buy(self.alice, self.game, 0).status_code, 200)
        other = move(self.alice, self.game, "RIGHT", 2).json()["shop"]
        self.assertEqual(quantities(other)[0], 2)
        back = move(self.alice, self.game, "LEFT", 3).json()["shop"]
        self.assertEqual(quantities(back)[0], 1)
        group = StudyGroup.objects.create(name="Другая группа")
        game = assign(group, self.game.maze)
        outsider = bearer_client(customer("other", group))
        self.assertEqual(quantities(move(outsider, game).json()["shop"])[0], 2)
        ItemTemplate.objects.update(is_active=False)
        added = ItemTemplate.objects.create(name="Новый", category="ARMOR", defense=2)
        self.assertEqual(quantities(self.alice.get(self.url).json()["shop"]), {0: 1})
        self.clock.return_value += timedelta(seconds=1)
        self.assertEqual(buy(self.alice, self.game, 0, 4).status_code, 409)
        state = self.alice.get(self.url).json()
        refreshed = quantities(state["shop"])
        self.assertEqual((refreshed.pop(0), refreshed.pop(added.pk)), (2, 1))
        self.assertEqual(len(refreshed), 2)
        self.assertTrue(set(refreshed) <= {-1, -2, -3})
        self.assertEqual(state["shop"]["resets_at"], "2027-01-21T00:00:00+04:00")
        self.assertEqual((state["revision"], state["hero"]["coins"]), (4, 36))
        self.assertEqual(DailyShop.objects.count(), 3)

    def test_short_catalog_offers_only_drawn_basic_items_and_charges_once(self):
        ItemTemplate.objects.exclude(pk=self.catalog[0].pk).update(is_active=False)
        shop = move(self.alice, self.game).json()["shop"]
        selected = {row["id"]: row for row in shop["buy"] if row["id"] < 0}
        self.assertEqual(len(selected), 2)
        [missing] = {-1, -2, -3}.difference(selected)
        self.assertEqual(buy(self.alice, self.game, missing).status_code, 409)
        self.assertEqual(buy(self.alice, self.game, -4).status_code, 400)
        self.assertIsNone(self.bob.get(self.url).json()["shop"])
        self.assertEqual(move(self.bob, self.game).json()["shop"], shop)
        for (pk, row), client in zip(selected.items(), [self.alice, self.bob]):
            used = buy(client, self.game, pk).json()
            self.assertEqual(quantities(used["shop"])[pk], 0)
            self.assertEqual(used["hero"]["coins"], 36)
            items = client.get("/api/inventory/").json()["items"]
            acquired = next(entry for entry in items if entry["slot"] == "bag_1")
            self.assertGreater(acquired["id"], 0)
            self.assertEqual(acquired["item"]["name"], row["name"])
            self.assertEqual(buy(client, self.game, pk, revision=2).status_code, 409)

    def test_no_catalog_gives_a_functional_shield_bow_and_dagger(self):
        ItemTemplate.objects.all().delete()
        goods = {row["id"]: row for row in move(self.alice, self.game).json()["shop"]["buy"]}
        self.assertEqual(set(goods), {0, -1, -2, -3})
        self.assertEqual((goods[-1]["damage"], goods[-2]["damage"]), (1, 2))
        self.assertEqual((goods[-1]["size"], goods[-2]["size"]), ("SMALL", "LARGE"))
        self.assertEqual((goods[-3]["category"], goods[-3]["defense"]), ("SHIELD", 1))
        self.assertEqual(buy(self.alice, self.game, -3).status_code, 200)
        self.assertFalse(ItemTemplate.objects.exists())

    def test_catalog_consumables_cannot_replace_equipment_or_add_a_third_potion(self):
        ItemTemplate.objects.all().delete()
        potion = ItemTemplate.objects.create(name="Настой", category="CONSUMABLE")
        shop = move(self.alice, self.game).json()["shop"]
        self.assertEqual(quantities(shop), {0: 2, -1: 1, -2: 1, -3: 1})
        self.assertCountEqual([row["category"] for row in shop["buy"]], [
            "CONSUMABLE", "WEAPON", "WEAPON", "SHIELD",
        ])
        self.assertEqual(buy(self.alice, self.game, potion.pk).status_code, 409)

    def test_weapons_shields_and_armor_fill_the_three_slots(self):
        ItemTemplate.objects.exclude(pk=self.catalog[0].pk).delete()
        weapon = ItemTemplate.objects.create(
            name="Копьё", category="WEAPON", damage=3, is_equippable=True, equipment_slot="hands",
        )
        shield = ItemTemplate.objects.create(
            name="Щит", category="SHIELD", defense=3, is_equippable=True, equipment_slot="hands",
        )
        ItemTemplate.objects.create(name="Настой", category="CONSUMABLE")
        shop = move(self.alice, self.game).json()["shop"]
        self.assertEqual(quantities(shop), {0: 2, weapon.pk: 1, shield.pk: 1, self.catalog[0].pk: 1})

    def test_only_active_items_on_todays_shelf_expose_an_image(self):
        with TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            for item in self.catalog:
                item.image.save("armor.png", ContentFile(b"image"))
            stock = quantities(move(self.alice, self.game).json()["shop"])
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
                response = client.get(path(game)) if read else buy(client, game, item.pk)
                return response.status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=3) as pool:
            a, b, reader = [pool.submit(submit, client, i == 2) for i, client in enumerate(clients)]
            self.assertCountEqual([a.result(), b.result()], [200, 409])
            self.assertEqual(reader.result(), 200)
        states = [client.get(path(game)).json() for client in clients]
        self.assertCountEqual([state["hero"]["coins"] for state in states], [36, 40, 40])
        self.assertTrue(all(quantities(state["shop"])[item.pk] == 0 for state in states))
