from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from threading import Barrier
from urllib.parse import urlsplit

from django.core.files.base import ContentFile
from django.db import connections
from django.test import Client, TestCase, override_settings, skipUnlessDBFeature

from catalog.models import ItemTemplate
from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .models import Inventory, InventoryItem
from .rules import destinations
from .services import get_items, move_item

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
        if slot != source["slot"] and not (
            illustration == "staff" and source["slot"].endswith("_hand") and slot.endswith("_hand")
        ):
            self.assertEqual(slot in source["destinations"], expected == 200)
        if expected == 200:
            self.assertEqual(response.json(), {"items": after})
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
        self.assertEqual(len({entry["id"] for entry in student}), 8)
        self.assertEqual(
            [(entry["slot"], entry["item"]["illustration"]) for entry in student],
            [
                ("right_hand", "sword"), ("left_hand", "axe"),
                ("pocket_1", "potion"), ("pocket_1", "potion"), ("pocket_2", "dagger"),
                ("bag_1", "staff"), ("bag_3", "armor"), ("bag_5", "ring"),
            ],
        )
        self.assertEqual(student[2]["item"]["effects"], [{"code": "health", "value": 2}])
        self.assertEqual(student[5]["item"]["hands_required"], 2)
        self.assertFalse(student[5]["item"]["fits_in_pocket"])
        self.assertEqual(student[6]["item"]["defense"], 2)
        self.assertTrue(all(entry["item"]["image"] is None for entry in student))
        self.assertEqual(student, self.contents())
        admin = bearer_client(self.admin).get(INVENTORY).json()["items"]
        self.assertEqual(len(admin), 8)
        self.assertTrue({row["id"] for row in student}.isdisjoint(row["id"] for row in admin))
        self.assertEqual(ItemTemplate.objects.count(), 0)
        self.student.inventory.items.all().delete()
        self.assertEqual(self.contents(), [])
        self.assertEqual(self.admin.inventory.items.count(), 8)

    def test_permissions_and_ownership(self) -> None:
        session = Client()
        session.force_login(self.admin)
        for client, expected in (
            (Client(), 401), (session, 401),
            (bearer_client(player("TEACHER")), 403), (bearer_client(player("GUEST")), 403),
        ):
            self.assertEqual(client.get(INVENTORY).status_code, expected)
            self.assertEqual(client.post(MOVE, {}, content_type=JSON).status_code, expected)
            self.assertEqual(client.get(f"{INVENTORY}1/image/").status_code, expected)
        self.assertFalse(Inventory.objects.exists())
        student = self.contents()
        other = bearer_client(self.admin)
        body = {"id": student[0]["id"], "slot": "bag_6"}
        self.assertEqual(other.post(MOVE, body, content_type=JSON).status_code, 404)
        self.assertEqual(student, self.contents())
        self.assertEqual(self.client.post(INVENTORY, {}, content_type=JSON).status_code, 405)

    def test_rejects_malformed_and_forged_data(self) -> None:
        original = self.contents()
        base = {"id": original[0]["id"], "slot": "bag_6"}
        for changes in (
            {"id": True}, {"id": 0}, {"id": "1"}, {"id": 2**64},
            {"slot": "bag_0"}, {"slot": "bag_7"}, {"slot": "pocket_3"},
            {"slot": ["armor"]}, {"item": {}}, {"owner": self.admin.pk},
        ):
            with self.subTest(changes=changes):
                response = self.client.post(MOVE, {**base, **changes}, content_type=JSON)
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.contents(), original)

    def test_two_handed_weapon_replaces_two_small_weapons_and_back(self) -> None:
        slots = self.move("staff", "left_hand")
        self.assertEqual(slots["sword"], "bag_1")
        self.assertEqual(slots["axe"], "bag_2")
        self.move("staff", "right_hand")
        self.move("dagger", "left_hand", 409)
        self.move("sword", "left_hand", 409)
        slots = self.move("staff", "bag_1")
        self.assertEqual((slots["sword"], slots["axe"]), ("right_hand", "left_hand"))
        self.move("sword", "right_hand")

    def test_destinations_need_no_extra_queries(self) -> None:
        items = get_items(self.student.pk)
        with self.assertNumQueries(0):
            options = [destinations(items, entry) for entry in items]
        self.assertIn("armor", options[6])
        self.assertIn("accessory", options[7])

    def test_destinations_and_automatic_storage_for_two_handed_weapon(self) -> None:
        self.move("staff", "right_hand")
        staff, sword = (
            next(entry for entry in self.contents() if entry["item"]["illustration"] == key)
            for key in ("staff", "sword")
        )
        self.assertIn("bag_1", staff["destinations"])
        self.assertTrue({"left_hand", "right_hand", "pocket_1"}.isdisjoint(staff["destinations"]))
        self.assertNotIn("left_hand", sword["destinations"])
        self.move("armor", "armor")
        sword = next(entry for entry in self.contents() if entry["item"]["illustration"] == "sword")
        self.assertIn("left_hand", sword["destinations"])
        slots = self.move("sword", "left_hand")
        self.assertEqual((slots["staff"], slots["axe"]), ("bag_3", "bag_2"))

    def test_swap_between_hands_and_pocket(self) -> None:
        self.assertEqual(self.move("axe", "right_hand")["sword"], "left_hand")
        self.assertEqual(self.move("dagger", "left_hand")["sword"], "pocket_2")
        self.move("axe", "bag_6")
        self.move("sword", "right_hand")
        self.move("axe", "pocket_2")

    def test_potions_are_independent_and_share_only_with_one_more_potion(self) -> None:
        self.move("sword", "pocket_1", 409)
        self.move("potion", "pocket_2", 409)
        self.move("dagger", "bag_6")
        self.move("potion", "pocket_2")
        self.assertEqual(self.student.inventory.items.filter(slot="pocket_1").count(), 1)
        self.move("potion", "pocket_1")
        self.assertEqual(self.student.inventory.items.filter(slot="pocket_1").count(), 2)
        extra = self.student.inventory.items.get(slot="bag_6")
        extra.snapshot = {**self.contents()[2]["item"], "illustration": "elixir"}
        extra.save(update_fields=["snapshot"])
        self.move("elixir", "pocket_1", 409)
        self.move("potion", "pocket_2")
        self.move("elixir", "pocket_1")
        self.assertEqual(self.student.inventory.items.filter(slot="pocket_1").count(), 2)

    def test_bag_footprint_and_swaps(self) -> None:
        self.move("armor", "bag_6", 409)
        self.move("ring", "bag_6")
        self.move("ring", "bag_2", 409)
        self.move("ring", "bag_5")
        self.move("staff", "bag_3")
        self.assertEqual(self.move("staff", "bag_4")["ring"], "bag_3")
        self.move("staff", "bag_5")
        self.move("sword", "bag_6", 409)
        self.move("axe", "bag_4")
        self.assertEqual(self.move("sword", "bag_6")["staff"], "right_hand")

    def test_equip_and_unequip_armor_and_accessory(self) -> None:
        for illustration, slot in (
            ("potion", "left_hand"), ("sword", "armor"), ("ring", "right_hand"),
            ("armor", "accessory"), ("staff", "pocket_1"), ("armor", "pocket_2"),
        ):
            self.move(illustration, slot, 409)
        self.move("armor", "armor")
        self.move("ring", "accessory")
        self.move("armor", "bag_5")
        self.move("ring", "pocket_2", 409)
        self.move("ring", "bag_4")
        self.move("ring", "pocket_2")

    def test_only_owner_can_download_an_instance_image(self) -> None:
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        pk = self.contents()[0]["id"]
        url = f"{INVENTORY}{pk}/image/"
        self.assertEqual(self.client.get(url).status_code, 404)
        entry = InventoryItem.objects.get(pk=pk)
        entry.image.save("sword.png", ContentFile(b"image"))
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

        def move_to_six(item_id: int) -> None:
            try:
                ready.wait()
                move_item(owner.pk, item_id, "bag_6")
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(fetch_ids) for _ in range(2)]
            first, second = [call.result() for call in calls]
            self.assertEqual(first, second)
            self.assertEqual(len(first), 8)
            list(pool.map(move_to_six, first[:2]))
        inventory = owner.inventory
        self.assertEqual(inventory.items.filter(slot="bag_6").count(), 1)
        self.assertEqual(inventory.items.filter(slot__in=("left_hand", "right_hand")).count(), 1)
        self.assertEqual(inventory.items.count(), 8)
