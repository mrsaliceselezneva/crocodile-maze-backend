from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from tempfile import TemporaryDirectory
from threading import Barrier
from urllib.parse import urlsplit

from django.core.files.base import ContentFile
from django.db import connections
from django.test import Client, TestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from catalog.models import ActionType, ItemCategory, ItemSize, ItemTemplate
from expeditions.models import Membership, Progress, StudentStats, StudyGroup
from expeditions.stats import MAX_STAT, upgrade
from expeditions.test_game import assign
from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .models import BAG, Inventory, InventoryItem
from .rules import destinations, free_slot
from .services import get_items, in_combat, move_item
from .starter import LARGE_POTION, POTION, TENT, item

INVENTORY = "/api/inventory/"
MOVE = f"{INVENTORY}move/"
JSON = "application/json"


def player(role: str) -> User:
    return User.objects.create_user(username=role, role=Role.objects.get(code=role))


class InventoryTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.student = player("STUDENT")
        cls.admin = player("ADMIN")

    def setUp(self) -> None:
        self.client = bearer_client(self.student)

    def contents(self) -> list[dict]:
        response = self.client.get(INVENTORY)
        self.assertEqual(response.status_code, 200)
        return response.json()["items"]

    def move(self, illustration: str, slot: str, expected: int = 200) -> dict[str, str]:
        before = self.contents()
        source = next(entry for entry in before if entry["item"]["illustration"] == illustration)
        response = self.client.post(MOVE, {"id": source["id"], "slot": slot}, content_type=JSON)
        self.assertEqual(response.status_code, expected, response.content)
        after = self.contents()
        already_covered = source["item"]["size"] == "LARGE" and any(
            slot in pair and source["slot"] in pair
            for pair in (("right_hand", "left_hand"), ("armor_1", "armor_2"))
        )
        if slot != source["slot"] and not already_covered:
            self.assertEqual(slot in source["destinations"], expected == 200)
        if expected == 200:
            self.assertEqual(response.json(), {"items": after, "bag_slots": len(BAG)})
            self.assertEqual(
                [(entry["id"], entry["item"]) for entry in before],
                [(entry["id"], entry["item"]) for entry in after],
            )
            result = next(entry for entry in after if entry["id"] == source["id"])
            self.assertEqual(result["slot"], slot)
            self.assertNotIn(slot, result["destinations"])
        else:
            self.assertEqual(after, before)
            self.assertTrue(response.json()["detail"])
        return {entry["item"]["illustration"]: entry["slot"] for entry in after}

    def test_starter_once_per_player_even_after_emptying_backpack(self) -> None:
        student = self.contents()
        self.assertEqual(len({entry["id"] for entry in student}), 3)
        self.assertEqual(
            [(entry["slot"], entry["item"]["illustration"]) for entry in student],
            [("right_hand", "bow"), ("pocket_1", "potion"), ("pocket_2", "dagger")],
        )
        bow, potion, dagger = [entry["item"] for entry in student]
        self.assertEqual([bow["allowed_stats"], potion["allowed_stats"], dagger["allowed_stats"]],
                         [["dexterity"], [], ["strength", "dexterity"]])
        self.assertEqual((bow["size"], bow["hands_required"], bow["damage"]), ("LARGE", 2, 2))
        self.assertEqual((dagger["hands_required"], dagger["damage"]), (1, 1))
        self.assertFalse(bow["fits_in_pocket"])
        self.assertEqual((potion["name"], potion["size"]), ("Маленькое зелье здоровья", "SMALL"))
        self.assertTrue(potion["fits_in_pocket"])
        self.assertEqual(potion["effects"], [{"code": "health", "value": 2}])
        self.assertEqual([bow["action_type"], potion["action_type"], dagger["action_type"]],
                         ["FULL", "QUICK", "QUICK"])
        self.assertTrue(all(entry["item"]["image"] is None for entry in student))
        self.assertEqual(student, self.contents())
        admin = bearer_client(self.admin).get(INVENTORY).json()["items"]
        self.assertEqual(len(admin), 3)
        self.assertTrue({row["id"] for row in student}.isdisjoint(row["id"] for row in admin))
        self.assertEqual(ItemTemplate.objects.count(), 0)
        self.student.inventory.items.all().delete()
        self.assertEqual(self.contents(), [])
        self.assertEqual(self.admin.inventory.items.count(), 3)

    def test_large_potion_occupies_two_neighboring_bag_slots_and_cannot_move_to_a_pocket(self) -> None:
        self.contents()
        large = self.student.inventory.items.create(slot="bag_1", snapshot=LARGE_POTION)
        row = next(entry for entry in self.contents() if entry["id"] == large.pk)
        potion = row["item"]
        self.assertEqual((potion["name"], potion["illustration"]), ("Большое зелье здоровья", "potion"))
        self.assertEqual((potion["size"], potion["action_type"]), ("LARGE", "QUICK"))
        self.assertEqual(potion["effects"], [{"code": "health", "value": 5}])
        self.assertFalse(potion["fits_in_pocket"])
        self.assertEqual(row["destinations"], ["bag_2"])
        for slot in ("bag_1", "bag_2"):
            self.move("dagger", slot, 409)
        blocked = self.client.post(MOVE, {"id": large.pk, "slot": "pocket_1"}, content_type=JSON)
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(self.student.inventory.items.get(pk=large.pk).slot, "bag_1")

    def test_strength_unlocks_one_bag_slot_per_ten_and_allows_large_items(self) -> None:
        stats = StudentStats.objects.create(student=self.student, strength=9, points=20)
        bow, potion, dagger = get_items(self.student.pk)
        self.assertEqual(self.client.get(INVENTORY).json()["bag_slots"], 3)
        self.assertEqual(self.client.post(MOVE, {"id": potion.pk, "slot": "bag_4"}, content_type=JSON).status_code, 400)
        upgrade(self.student, "strength", stats.revision)
        data = self.client.get(INVENTORY).json()
        self.assertEqual(data["bag_slots"], 4)
        self.assertEqual(data["items"][0]["destinations"], ["bag_1", "bag_2", "bag_3"])
        self.assertIn("bag_4", data["items"][1]["destinations"])
        reply = self.client.post(MOVE, {"id": bow.pk, "slot": "bag_3"}, content_type=JSON)
        self.assertEqual(reply.json(), self.client.get(INVENTORY).json())
        self.assertEqual(reply.json()["items"][0]["slot"], "bag_3")
        self.assertEqual(self.client.post(MOVE, {"id": bow.pk, "slot": "bag_4"}, content_type=JSON).status_code, 409)
        StudentStats.objects.filter(student=self.student).update(strength=19)
        self.assertEqual(self.client.get(INVENTORY).json()["bag_slots"], 4)
        StudentStats.objects.filter(student=self.student).update(strength=20)
        move_item(self.student.pk, bow.pk, "bag_4")
        move_item(self.student.pk, dagger.pk, "bag_3")
        discarded = self.client.post(f"{INVENTORY}discard/", {"id": potion.pk}, content_type=JSON)
        self.assertEqual(discarded.json()["bag_slots"], 5)
        self.assertEqual([row["slot"] for row in discarded.json()["items"]], ["bag_4", "bag_3"])

    def test_sparse_bag_ranges_skip_collisions_and_support_the_maximum_stat(self) -> None:
        StudentStats.objects.create(student=self.student, strength=MAX_STAT)
        bow, potion, _ = get_items(self.student.pk)
        last = 3 + MAX_STAT // 10
        move_item(self.student.pk, potion.pk, "bag_110")
        data = self.client.get(INVENTORY).json()
        self.assertEqual(data["bag_slots"], last)
        self.assertEqual(data["items"][0]["bag_ranges"], [[101, 108], [111, last - 1]])
        self.assertNotIn("bag_109", data["items"][0]["destinations"])
        self.assertEqual(data["items"][1]["bag_ranges"], [[101, 109], [111, last]])
        result = self.client.post(MOVE, {"id": bow.pk, "slot": f"bag_{last - 1}"}, content_type=JSON)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["items"][0]["slot"], f"bag_{last - 1}")

    def test_only_the_old_standard_potion_gets_the_new_label(self) -> None:
        self.contents()
        old = {**POTION, "name": "Зелье здоровья", "action_type": "FULL"}
        items = self.student.inventory.items
        items.filter(slot="pocket_1").update(snapshot=old)
        items.create(slot="bag_1", snapshot={**old, "id": 42})
        items.create(slot="bag_2", snapshot={**old, "name": "Зелье травника"})
        names = {row["slot"]: row["item"]["name"] for row in self.contents()}
        self.assertEqual(names["pocket_1"], POTION["name"])
        self.assertEqual(names["bag_1"], "Зелье здоровья")
        self.assertEqual(names["bag_2"], "Зелье травника")
        self.assertEqual(items.get(slot="pocket_1").snapshot, old)

    def test_permissions_and_ownership(self) -> None:
        session = Client()
        session.force_login(self.admin)
        for client, expected in ((Client(), 401), (session, 401), (bearer_client(player("GUEST")), 403)):
            self.assertEqual(client.get(INVENTORY).status_code, expected)
            self.assertEqual(client.post(MOVE, {}, content_type=JSON).status_code, expected)
            self.assertEqual(client.get(f"{INVENTORY}1/image/").status_code, expected)
        self.assertFalse(Inventory.objects.exists())
        student = self.contents()
        for user in (self.admin, player("TEACHER")):
            other = bearer_client(user)
            items = other.get(INVENTORY).json()["items"]
            self.assertEqual(len(items), 3)
            body = {"id": student[0]["id"], "slot": "bag_2"}
            self.assertEqual(other.post(MOVE, body, content_type=JSON).status_code, 404)
            body["id"] = items[0]["id"]
            self.assertEqual(other.post(MOVE, body, content_type=JSON).status_code, 200)
        self.assertEqual(student, self.contents())
        self.assertEqual(self.client.post(INVENTORY, {}, content_type=JSON).status_code, 405)

    def test_rejects_malformed_and_forged_data(self) -> None:
        original = self.contents()
        base = {"id": original[0]["id"], "slot": "bag_2"}
        for changes in (
            {"id": True}, {"id": 0}, {"id": "1"}, {"id": 2**64},
            {"slot": "bag_0"}, {"slot": "bag_4"}, {"slot": "armor"}, {"slot": "accessory"}, {"slot": "pocket_3"},
            {"slot": ["armor"]}, {"slot": "bag_01"}, {"slot": "bag_1 "}, {"slot": "bag_-1"},
            {"slot": "bag_1234567890"}, {"bag_slots": 100}, {"item": {}}, {"owner": self.admin.pk},
        ):
            with self.subTest(changes=changes):
                response = self.client.post(MOVE, {**base, **changes}, content_type=JSON)
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.contents(), original)

    def test_two_handed_weapon_replaces_two_small_weapons_and_back(self) -> None:
        self.move("dagger", "bag_1")
        self.student.inventory.items.create(slot="bag_2", snapshot=item(
            "sword", "Меч", "", ItemCategory.WEAPON, ActionType.QUICK, damage=2,
        ))
        self.move("dagger", "right_hand", 409)
        slots = self.move("bow", "bag_1")
        self.assertEqual((slots["dagger"], slots["sword"]), ("right_hand", "left_hand"))
        self.assertEqual(self.move("dagger", "left_hand")["sword"], "right_hand")
        slots = self.move("bow", "left_hand")
        self.assertEqual((slots["sword"], slots["dagger"]), ("bag_1", "bag_2"))

    def test_destinations_need_no_extra_queries(self) -> None:
        items = get_items(self.student.pk)
        with self.assertNumQueries(0):
            bow, potion, dagger = [destinations(items, entry, len(BAG))[0] for entry in items]
        self.assertEqual(bow, ["bag_1", "bag_2"])
        self.assertEqual(set(potion), {"pocket_2", "bag_1", "bag_2", "bag_3"})
        self.assertEqual(set(dagger), {"left_hand", "right_hand", "bag_1", "bag_2", "bag_3", "pocket_1"})

    def test_dagger_from_either_storage_slot_or_pocket_can_replace_bow(self) -> None:
        self.move("dagger", "bag_2")
        slots = self.move("dagger", "left_hand")
        self.assertEqual(slots["bow"], "bag_1")
        self.move("bow", "right_hand")
        self.move("dagger", "pocket_2")
        slots = self.move("dagger", "right_hand")
        self.assertEqual(slots["bow"], "bag_1")
        self.move("dagger", "pocket_2")
        self.move("dagger", "left_hand")
        self.move("bow", "bag_2")

    def test_pockets_never_share_a_cell_even_with_identical_potions(self) -> None:
        self.move("dagger", "bag_1")
        self.student.inventory.items.create(slot="pocket_2", snapshot={**POTION, "illustration": "elixir"})
        slots = self.move("potion", "pocket_2")
        self.assertEqual(slots["elixir"], "pocket_1")
        self.assertEqual(self.student.inventory.items.filter(slot="pocket_2").count(), 1)
        slots = self.move("dagger", "pocket_1")
        self.assertEqual(slots["elixir"], "bag_1")
        self.move("bow", "pocket_1", 409)

    def test_armor_occupies_both_slots_or_one_per_piece(self) -> None:
        self.contents()
        entries = self.student.inventory.items
        entries.filter(slot="pocket_2").delete()
        for key, slot, size in (
            ("plate", "armor_2", ItemSize.LARGE),
            ("helm", "bag_1", ItemSize.SMALL),
            ("gloves", "bag_2", ItemSize.SMALL),
        ):
            entries.create(slot=slot, snapshot=item(
                key, key, "", ItemCategory.ARMOR, ActionType.FULL, size=size, defense=2,
            ))
        self.move("helm", "armor_1", 409)
        self.move("plate", "pocket_2", 409)
        self.move("plate", "bag_3", 409)
        self.move("plate", "right_hand", 409)
        slots = self.move("plate", "bag_1")
        self.assertEqual((slots["helm"], slots["gloves"]), ("armor_1", "armor_2"))
        slots = self.move("plate", "armor_1")
        self.assertEqual((slots["helm"], slots["gloves"]), ("bag_1", "bag_2"))
        self.move("helm", "pocket_2")
        slots = self.move("gloves", "armor_2")
        self.assertEqual(slots["plate"], "bag_1")
        self.move("helm", "armor_1")

    def test_helmet_stays_on_when_switching_between_heavy_and_light_armor(self) -> None:
        self.contents()
        entries = self.student.inventory.items
        for key, slot, part, size in (
            ("plate", "armor_1", "BODY", ItemSize.LARGE),
            ("helm", "armor_3", "HELMET", ItemSize.SMALL),
            ("boots", "bag_1", "BOOTS", ItemSize.SMALL),
            ("jacket", "bag_2", "BODY", ItemSize.SMALL),
        ):
            snapshot = item(key, key, "", ItemCategory.ARMOR, ActionType.FULL, size=size, defense=2)
            entries.create(slot=slot, snapshot={**snapshot, "armor_part": part})
        self.move("boots", "armor_1", 409)
        self.move("helm", "armor_2", 409)
        self.move("plate", "armor_3", 409)
        slots = self.move("plate", "bag_1")
        self.assertEqual((slots["helm"], slots["jacket"], slots["boots"]), ("armor_3", "armor_1", "armor_2"))
        self.move("plate", "bag_2")
        slots = self.move("plate", "armor_1")
        self.assertEqual((slots["helm"], slots["jacket"], slots["boots"]), ("armor_3", "bag_2", "bag_3"))
        helm = entries.get(slot="armor_3")
        response = self.client.post(f"{INVENTORY}discard/", {"id": helm.pk}, content_type=JSON)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(entries.filter(pk=helm.pk).exists())
        self.assertEqual(entries.get(slot="armor_1").snapshot["armor_part"], "BODY")

    def test_heavy_armor_can_leave_room_for_either_helmet_or_boots(self) -> None:
        self.contents()
        entries = self.student.inventory.items
        for key, slot, part, size in (
            ("plate", "bag_1", "BODY", ItemSize.LARGE),
            ("helm", "bag_3", "HELMET", ItemSize.SMALL),
            ("boots", "armor_2", "BOOTS", ItemSize.SMALL),
        ):
            snapshot = item(key, key, "", ItemCategory.ARMOR, ActionType.FULL, size=size, defense=2)
            entries.create(slot=slot, snapshot={**snapshot, "armor_part": part})
        slots = self.move("plate", "armor_3")
        self.assertEqual((slots["plate"], slots["boots"]), ("armor_3", "armor_2"))
        slots = self.move("helm", "armor_3")
        self.assertEqual((slots["plate"], slots["boots"], slots["helm"]), ("armor_1", "bag_3", "armor_3"))
        slots = self.move("boots", "armor_2")
        self.assertEqual((slots["plate"], slots["boots"], slots["helm"]), ("armor_3", "armor_2", "bag_3"))
        self.move("boots", "bag_1")
        self.move("plate", "armor_1")
        self.move("plate", "armor_3")
        slots = self.move("helm", "armor_3")
        self.assertEqual((slots["plate"], slots["helm"]), ("armor_1", "armor_3"))
        self.move("helm", "bag_2")
        slots = self.move("boots", "armor_2")
        self.assertEqual((slots["plate"], slots["boots"]), ("armor_3", "armor_2"))

    def test_tent_requires_adjacent_bag_space(self) -> None:
        items = get_items(self.student.pk)
        tent = InventoryItem(snapshot=TENT)
        blocker = self.student.inventory.items.create(slot="bag_2", snapshot=POTION)
        self.assertIsNone(free_slot([*items, blocker], tent))
        blocker.slot = "bag_1"
        self.assertEqual(free_slot([*items, blocker], tent), "bag_2")
        blocker.delete()
        self.student.inventory.items.create(slot="bag_2", snapshot=TENT)
        self.assertEqual(next(row for row in self.contents() if row["slot"] == "bag_2")["destinations"], ["bag_1"])
        self.move("tent", "bag_1")
        self.move("tent", "pocket_1", 409)

    def test_invalid_category_and_large_item_destinations(self) -> None:
        for illustration, slot in (
            ("potion", "left_hand"), ("potion", "armor_1"), ("dagger", "armor_2"),
            ("bow", "armor_1"), ("bow", "pocket_1"), ("bow", "bag_3"),
        ):
            self.move(illustration, slot, 409)

    def test_shield_in_hand_with_dagger_and_back_to_storage(self) -> None:
        self.move("dagger", "right_hand")
        self.student.inventory.items.create(slot="pocket_2", snapshot=item(
            "shield", "Щит", "", ItemCategory.SHIELD, ActionType.QUICK, defense=3,
        ))
        self.move("shield", "armor_1", 409)
        slots = self.move("shield", "left_hand")
        self.assertEqual(slots["dagger"], "right_hand")
        slots = self.move("bow", "right_hand")
        self.assertEqual((slots["dagger"], slots["shield"]), ("bag_1", "bag_2"))

    def test_inventory_locked_only_during_accessible_fights(self) -> None:
        original = self.contents()
        group = StudyGroup.objects.create(name="Игра")
        Membership.objects.create(group=group, student=self.student)
        previous = assign(group)
        game = assign(group)
        progress = Progress.objects.create(
            assignment=game, student=self.student, position=3, visited=[0, 3], battle={"home": 3},
        )
        self.assertFalse(in_combat(self.student.pk))
        Progress.objects.create(
            assignment=previous, student=self.student, position=5, finished_at=timezone.now(),
        )
        previous.winner, previous.won_at = self.student, timezone.now()
        previous.save()
        self.assertFalse(in_combat(self.student.pk))
        previous.won_at -= timedelta(days=1)
        previous.save()
        self.assertFalse(in_combat(self.student.pk))
        previous.won_at -= timedelta(days=1)
        previous.save()
        self.assertTrue(in_combat(self.student.pk))
        self.assertFalse(in_combat(self.student.pk, exclude_assignment=game.pk))
        self.assertFalse(in_combat(self.admin.pk))
        locked = self.client.get(INVENTORY).json()
        self.assertTrue(locked["in_battle"])
        self.assertFalse(any(row["destinations"] for row in locked["items"]))
        body = {"id": original[2]["id"], "slot": "right_hand"}
        self.assertEqual(self.client.post(MOVE, body, content_type=JSON).status_code, 409)
        self.assertEqual(self.contents(), locked["items"])
        now = timezone.now()
        progress.finished_at = now
        progress.save()
        self.assertFalse(in_combat(self.student.pk))
        progress.finished_at = None
        progress.save()
        game.winner, game.won_at = self.admin, now - timedelta(days=2)
        game.save()
        self.assertFalse(in_combat(self.student.pk))
        game.won_at = now - timedelta(days=1)
        game.save()
        self.assertTrue(in_combat(self.student.pk))
        group.memberships.all().delete()
        self.assertFalse(in_combat(self.student.pk))
        Membership.objects.create(group=group, student=self.student)
        game.ended_at = now
        game.save()
        self.assertFalse(in_combat(self.student.pk))
        self.move("dagger", "right_hand")

    def test_only_owner_can_download_an_instance_image(self) -> None:
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        pk = self.contents()[0]["id"]
        url = f"{INVENTORY}{pk}/image/"
        self.assertEqual(self.client.get(url).status_code, 404)
        entry = InventoryItem.objects.get(pk=pk)
        entry.image.save("bow.png", ContentFile(b"image"))
        self.assertEqual(urlsplit(self.contents()[0]["item"]["image"]).path, url)
        self.assertEqual(bearer_client(self.admin).get(url).status_code, 404)
        response = self.client.get(url, headers={"Accept": "image/*"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(b"".join(response.streaming_content), b"image")


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentInventoryTests(RoleTransactionTestCase):
    def test_simultaneous_first_access_and_placement(self) -> None:
        owner = player("STUDENT")
        ready = Barrier(2, timeout=10)

        def fetch_ids() -> list[int]:
            try:
                ready.wait()
                return [entry.pk for entry in get_items(owner.pk)]
            finally:
                connections.close_all()

        def move_to_second_bag_cell(item_id: int) -> None:
            try:
                ready.wait()
                move_item(owner.pk, item_id, "bag_2")
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(fetch_ids) for _ in range(2)]
            first, second = [call.result() for call in calls]
            self.assertEqual(first, second)
            self.assertEqual(len(first), 3)
            list(pool.map(move_to_second_bag_cell, first[1:]))
        inventory = owner.inventory
        self.assertEqual(inventory.items.filter(slot="bag_2").count(), 1)
        self.assertEqual(inventory.items.filter(slot__in=("left_hand", "right_hand")).count(), 1)
        self.assertEqual(inventory.items.count(), 3)
