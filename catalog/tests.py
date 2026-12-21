from io import BytesIO
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.http import StreamingHttpResponse
from django.test import Client, TestCase, override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.test.utils import CaptureQueriesContext
from PIL import Image

from users.models import Role, User
from users.testing import bearer_client

from .models import ItemTemplate
from .services import can_hold_weapons


ITEMS = "/api/admin/items/"
JSON = "application/json"
SWORD = {
    "name": "Клинок",
    "description": "Увеличивает урон от холода",
    "category": "WEAPON",
    "rarity": "RARE",
    "action_type": "FULL",
    "size": "LARGE",
    "damage": 7,
    "effects": [{"code": "damage", "value": 2.5}, {"code": "speed", "value": -1}],
    "is_active": True,
}


def png(width: int = 18, height: int = 14) -> bytes:
    data = BytesIO()
    Image.new("RGB", (width, height), "green").save(data, "PNG")
    return data.getvalue()


class ItemCatalogTests(TestCase):
    admin: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = User.objects.create_user(
            username="catalog_admin", role=Role.objects.get(code="ADMIN")
        )

    def setUp(self) -> None:
        self.client = bearer_client(self.admin)
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))

    def create(self, **changes: Any) -> str:
        response = self.client.post(ITEMS, {**SWORD, **changes}, content_type=JSON)
        self.assertEqual(response.status_code, 201, response.content)
        pk = response.json()["id"]
        self.assertIsInstance(pk, int)
        return f"{ITEMS}{pk}/"

    def page(self, **params: str | int) -> dict[str, Any]:
        response = self.client.get(ITEMS, params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def upload(self, image_url: str, *contents: bytes) -> int:
        files = [
            SimpleUploadedFile("item.png", data, content_type="image/png") for data in contents
        ]
        body = encode_multipart(BOUNDARY, {"image": files})
        return self.client.put(image_url, body, content_type=MULTIPART_CONTENT).status_code

    def test_only_admin_with_bearer_token_can_access_any_action(self) -> None:
        url = self.create()
        session = Client()
        session.force_login(self.admin)
        clients = [(Client(), 401), (session, 401)]
        for role in ("GUEST", "STUDENT", "TEACHER"):
            user = User.objects.create_user(
                username=role, role=Role.objects.get(code=role), is_staff=True
            )
            clients.append((bearer_client(user), 403))
        for path, methods in (
            (ITEMS, ("GET", "POST")),
            (url, ("GET", "PUT", "PATCH", "DELETE")),
            (url + "archive/", ("POST",)),
            (url + "restore/", ("POST",)),
            (url + "image/", ("GET", "PUT", "DELETE")),
        ):
            for method in methods:
                for client, expected in clients:
                    with self.subTest(path=path, method=method, expected=expected):
                        self.assertEqual(client.generic(method, path).status_code, expected)

    def test_create_patch_and_replace_preserve_the_item_identity(self) -> None:
        url = self.create()
        item = self.client.get(url).json()
        self.assertEqual({key: item[key] for key in SWORD}, SWORD)
        self.assertEqual(item["merchant_price"], 22)
        self.assertEqual(self.client.get(ITEMS).json()["results"][0]["merchant_price"], 22)
        self.assertIsNone(item["image"])
        self.assertFalse(item["is_archived"])
        self.assertTrue(item["created_at"] and item["updated_at"])
        patch = self.client.patch(url, {"name": "Меч"}, content_type=JSON)
        self.assertEqual(patch.status_code, 200)
        self.assertEqual(patch.json()["name"], "Меч")
        self.assertEqual(self.client.get(url).json()["effects"], SWORD["effects"])
        cleared = self.client.patch(url, {"effects": []}, content_type=JSON)
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["merchant_price"], 18)
        self.assertEqual(self.client.get(url).json()["effects"], [])
        replacement = {**SWORD, "name": "Лук", "effects": [{"code": "range", "value": 3}]}
        self.assertEqual(self.client.put(url, replacement, content_type=JSON).status_code, 200)
        saved = self.client.get(url).json()
        self.assertEqual(saved["id"], item["id"])
        self.assertEqual({key: saved[key] for key in replacement}, replacement)
        self.assertEqual(ItemTemplate.objects.count(), 1)

    def test_minimal_template_uses_defaults_and_accepts_new_effect_codes(self) -> None:
        body = {"name": "Щит", "category": "SHIELD", "defense": 1}
        response = self.client.post(ITEMS, body, content_type=JSON)
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual((data["rarity"], data["action_type"], data["effects"]), ("COMMON", "QUICK", []))
        self.assertEqual(data["merchant_price"], 4)
        for field in ("created_at", "updated_at"):
            self.assertTrue(data[field].endswith("+04:00"))
        self.assertEqual(data["size"], "SMALL")
        self.assertTrue(data["fits_in_pocket"])
        self.assertEqual(data["hands_required"], 1)
        self.assertNotIn("action_cost", data)
        self.assertTrue(data["is_equippable"])
        self.assertEqual(data["equipment_slot"], "hands")
        self.assertFalse(data["is_usable"])
        self.assertNotIn("max_stack", data)
        url = f"{ITEMS}{data['id']}/"
        effects = [{"code": "unlock_gate_1", "value": 1}]
        changed = self.client.patch(url, {"effects": effects}, content_type=JSON)
        self.assertEqual(changed.json()["effects"], effects)
        self.assertEqual(self.client.patch(url, {}, content_type=JSON).status_code, 400)

    def test_invalid_item_properties(self) -> None:
        for bad in (
            {"name": "  "},
            {"category": "UNKNOWN"},
            {"rarity": "UNKNOWN"},
            {"max_stack": 3},
            {"category": "KEY"},
            {"category": "OTHER"},
            {"is_usable": True},
            {"is_equippable": False},
            {"damage": None},
            {"damage": 0},
            {"damage": True},
            {"defense": 2},
            {"action_cost": 1},
            {"merchant_price": 1},
            {"action_type": "SLOW"},
            {"action_type": 2},
            {"size": "MEDIUM"},
            {"size": False},
            {"hands_required": 1},
            {"fits_in_pocket": True},
            {"equipment_slot": "off_hand"},
            {"armor_part": "HELMET"},
            {"name": 123},
            {"is_active": "false"},
            {"is_archived": True},
            {"unknown": "extra"},
            {"equipment_slot": ""},
            {"equipment_slot": "two words"},
        ):
            with self.subTest(bad=bad):
                result = self.client.post(ITEMS, {**SWORD, **bad}, content_type=JSON)
                self.assertEqual(result.status_code, 400)
        self.assertFalse(ItemTemplate.objects.exists())

    def test_accessories_are_hidden_and_cannot_be_created(self) -> None:
        old = ItemTemplate.objects.create(name="Кольцо", category="ACCESSORY")
        self.assertEqual(self.client.get(f"{ITEMS}{old.pk}/").status_code, 404)
        self.assertEqual(self.client.get(ITEMS).json()["results"], [])
        self.assertEqual(self.client.post(
            ITEMS, {"name": "Кольцо", "category": "ACCESSORY"}, content_type=JSON
        ).status_code, 400)

    def test_category_determines_slot_and_stats_on_changes(self) -> None:
        url = self.create(size="SMALL")
        weapon = self.client.get(url).json()
        self.assertEqual(weapon["equipment_slot"], "hands")
        self.assertEqual(weapon["hands_required"], 1)
        self.assertTrue(weapon["fits_in_pocket"])
        self.assertTrue(weapon["is_equippable"])
        self.assertFalse(weapon["is_usable"])
        self.assertIsNone(weapon["defense"])
        for bad in ({"category": "ARMOR"}, {"equipment_slot": "body"}, {"defense": 1}):
            self.assertEqual(self.client.patch(url, bad, content_type=JSON).status_code, 400)
        self.assertEqual(self.client.get(url).json(), weapon)
        for category, slot, stat in (
            ("ARMOR", "body", {"defense": 6}),
            ("SPELL", "", {"damage": 2, "mana_cost": 1}),
            ("WEAPON", "hands", {"damage": 5}),
        ):
            body = {"category": category, "action_type": "QUICK", **stat}
            updated = self.client.patch(url, body, content_type=JSON)
            self.assertEqual(updated.status_code, 200, updated.content)
            data = self.client.get(url).json()
            self.assertEqual(data["equipment_slot"], slot)
            self.assertEqual(data["is_equippable"], bool(slot))
            self.assertEqual(data["is_usable"], category == "SPELL")
            self.assertEqual(data["damage"], stat.get("damage"))
            self.assertEqual(data["defense"], stat.get("defense"))
            self.assertEqual(data["action_type"], "QUICK")
            self.assertEqual(data["size"], "SMALL")
            self.assertEqual(data["hands_required"], 1 if category == "WEAPON" else 0)
            self.assertEqual(data["fits_in_pocket"], category != "SPELL")

    def test_armor_parts_sizes_and_legacy_edits(self) -> None:
        data = {"name": "Кираса", "category": "ARMOR", "defense": 1}
        created = self.client.post(ITEMS, data, content_type=JSON)
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual((created.json()["armor_part"], created.json()["size"]), ("BODY", "LARGE"))
        url = f"{ITEMS}{created.json()['id']}/"
        for part in ("HELMET", "BOOTS"):
            updated = self.client.patch(url, {"armor_part": part}, content_type=JSON)
            self.assertEqual(updated.status_code, 200, updated.content)
            self.assertEqual((updated.json()["armor_part"], updated.json()["size"]), (part, "SMALL"))
            self.assertEqual(self.client.patch(url, {"size": "LARGE"}, content_type=JSON).status_code, 400)
        for invalid in ("", "NO_PART", 1):
            response = self.client.post(ITEMS, {**data, "armor_part": invalid}, content_type=JSON)
            self.assertEqual(response.status_code, 400)
        legacy = ItemTemplate.objects.create(name="Старая броня", category="ARMOR", defense=2)
        updated = self.client.patch(f"{ITEMS}{legacy.pk}/", {"defense": 1}, content_type=JSON)
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(updated.json()["armor_part"], "")

    def test_shields_require_defense_and_can_share_hands_with_small_weapons(self) -> None:
        data = {"name": "Щит", "category": "SHIELD"}
        for bad in ({}, {"damage": 1, "defense": 1}, {"defense": 0}, {"defense": None}):
            self.assertEqual(self.client.post(ITEMS, {**data, **bad}, content_type=JSON).status_code, 400)
        response = self.client.post(ITEMS, {**data, "defense": 4}, content_type=JSON)
        self.assertEqual(response.status_code, 201, response.content)
        shield = response.json()
        self.assertEqual((shield["equipment_slot"], shield["hands_required"]), ("hands", 1))
        self.assertEqual((shield["size"], shield["action_type"]), ("SMALL", "QUICK"))
        self.assertEqual(self.page(category="SHIELD", equipment_slot="hands")["count"], 1)
        item = ItemTemplate.objects.get(pk=shield["id"])
        self.assertTrue(can_hold_weapons(item, ItemTemplate(category="WEAPON", size="SMALL")))
        self.assertFalse(can_hold_weapons(item, ItemTemplate(category="WEAPON", size="LARGE")))

    def test_weapon_size_controls_occupancy_without_a_preferred_hand(self) -> None:
        small = ItemTemplate(category="WEAPON", size="SMALL")
        other = ItemTemplate(category="WEAPON", size="SMALL")
        large = ItemTemplate(category="WEAPON", size="LARGE")
        self.assertTrue(can_hold_weapons(small))
        self.assertTrue(can_hold_weapons(large))
        self.assertTrue(can_hold_weapons(small, other))
        self.assertFalse(can_hold_weapons(small, other, small))
        self.assertFalse(can_hold_weapons(large, small))
        self.assertFalse(can_hold_weapons(small, large))
        self.assertFalse(can_hold_weapons(large, large))
        self.assertFalse(can_hold_weapons(ItemTemplate(category="ARMOR", size="SMALL")))

    def test_size_and_action_are_independent_for_equipment(self) -> None:
        for category in ("WEAPON", "SHIELD", "ARMOR"):
            with self.subTest(category=category):
                url = self.create(
                    category=category, damage=3 if category == "WEAPON" else None,
                    defense=2 if category in ("SHIELD", "ARMOR") else None,
                )
                large = self.client.get(url).json()
                self.assertEqual(large["hands_required"], 2 if category in ("WEAPON", "SHIELD") else 0)
                self.assertFalse(large["fits_in_pocket"])
                resized = self.client.patch(url, {"size": "SMALL"}, content_type=JSON).json()
                self.assertEqual(resized["action_type"], "FULL")
                self.assertTrue(resized["fits_in_pocket"])
                self.assertEqual(resized["hands_required"], 1 if category in ("WEAPON", "SHIELD") else 0)
                changed = self.client.patch(url, {"action_type": "QUICK"}, content_type=JSON).json()
                self.assertEqual(changed["size"], "SMALL")
                self.assertEqual(changed["action_type"], "QUICK")
        self.assertEqual(self.page(size="SMALL", action_type="QUICK")["count"], 3)
        self.assertEqual(self.page(size="LARGE")["count"], 0)

    def test_legacy_potions_remain_quick_but_are_no_longer_in_the_catalog(self) -> None:
        body = {"name": "Зелье", "category": "CONSUMABLE"}
        legacy = ItemTemplate.objects.create(**body, action_type="FULL")
        self.assertEqual(legacy.action_type, "QUICK")
        self.assertEqual(self.page()["count"], 0)
        self.assertEqual(self.client.get(f"{ITEMS}{legacy.pk}/").status_code, 404)
        self.assertEqual(self.client.post(ITEMS, body, content_type=JSON).status_code, 400)
        self.assertEqual(self.client.get(ITEMS, {"category": legacy.category}).status_code, 400)
        self.assertEqual(self.client.patch(self.create(), body, content_type=JSON).status_code, 400)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ItemTemplate.objects.filter(category="CONSUMABLE").update(action_type="FULL")

    def test_removed_categories_cannot_be_chosen_for_new_items(self) -> None:
        for category in ("KEY", "OTHER"):
            data = {"category": category, "name": "Старый предмет"}
            self.assertEqual(self.client.post(ITEMS, data, content_type=JSON).status_code, 400)
            self.assertEqual(self.client.get(ITEMS, {"category": category}).status_code, 400)
            original = ItemTemplate.objects.create(**data)
            url = f"{ITEMS}{original.pk}/"
            self.assertEqual(self.client.get(url).status_code, 200)
            result = self.client.patch(url, {"category": "SPELL", "damage": 1, "mana_cost": 1}, content_type=JSON)
            self.assertTrue(result.json()["is_usable"])

    def test_invalid_effects_never_partially_update_the_item(self) -> None:
        url = self.create()
        before = self.client.get(url).json()
        for effects in (
            [{"code": "hp", "value": 1}, {"code": "hp", "value": 2}],
            [{"code": "bad code", "value": 1}],
            [{"code": "hp", "value": "invalid"}],
            [{"code": "hp", "value": "1"}],
            [{"code": "hp", "value": True}],
            [{"code": "hp", "value": 1, "extra": 0}],
            [{"code": "hp"}],
            [{"value": 1}],
        ):
            with self.subTest(effects=effects):
                patch = {"name": "Не сохранять", "effects": effects}
                self.assertEqual(self.client.patch(url, patch, content_type=JSON).status_code, 400)
                self.assertEqual(self.client.get(url).json(), before)

    def test_search_filters_and_ordering_are_applied_before_pagination(self) -> None:
        self.create()
        self.create(name="Арбалет", description="Дальний бой", rarity="EPIC", is_active=False)
        self.create(
            name="Гримуар холода",
            description="Замедляет",
            category="SPELL",
            size="SMALL",
            damage=2, mana_cost=1, effects=[],
        )
        for filters, names in (
            ({"search": "ХоЛоДа"}, ["Гримуар холода", "Клинок"]),
            ({"category": "WEAPON"}, ["Арбалет", "Клинок"]),
            ({"rarity": "EPIC"}, ["Арбалет"]),
            ({"is_active": "false"}, ["Арбалет"]),
            ({"is_usable": "true"}, ["Гримуар холода"]),
            ({"is_equippable": "true"}, ["Арбалет", "Клинок"]),
            ({"category": "WEAPON", "rarity": "RARE", "is_active": "true"}, ["Клинок"]),
        ):
            with self.subTest(filters=filters):
                data = self.page(ordering="name", **filters)
                self.assertEqual(data["count"], len(names))
                self.assertEqual([row["name"] for row in data["results"]], names)
        for page, name in enumerate(("Гримуар холода", "Клинок"), start=1):
            data = self.page(search="холода", ordering="-id", page=page, page_size=1)
            self.assertEqual(data["count"], 2)
            self.assertEqual([row["name"] for row in data["results"]], [name])

    def test_query_count_is_independent_of_items_with_effects_on_page(self) -> None:
        for i in range(5):
            self.create(name=f"Клинок {i}")
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(len(self.page(page_size=1)["results"]), 1)
        with self.assertNumQueries(len(queries)):
            self.assertEqual(len(self.page(page_size=5)["results"]), 5)

    def test_invalid_filters_and_page_limits(self) -> None:
        self.assertEqual(self.page(page_size=100)["count"], 0)
        for key in (
            "category",
            "rarity",
            "ordering",
            "size",
            "action_type",
            "is_archived",
            "is_active",
            "is_usable",
            "is_equippable",
            "page",
            "page_size",
        ):
            with self.subTest(key=key):
                self.assertEqual(self.client.get(ITEMS, {key: "invalid"}).status_code, 400)
        for params in ({"page": 0}, {"page_size": 0}, {"page_size": 101}):
            with self.subTest(params=params):
                self.assertEqual(self.client.get(ITEMS, params).status_code, 400)

    def test_archiving_hides_and_locks_item_and_restore_does_not_republish(self) -> None:
        url = self.create()
        self.assertEqual(self.client.post(url + "archive/").status_code, 204)
        self.assertEqual(self.page()["count"], 0)
        self.assertEqual(self.page(is_archived="true")["count"], 1)
        archived = self.client.get(url).json()
        self.assertTrue(archived["is_archived"])
        self.assertFalse(archived["is_active"])
        for write in (self.client.patch, self.client.put):
            self.assertEqual(write(url, SWORD, content_type=JSON).status_code, 409)
        self.assertEqual(self.client.post(url + "restore/").status_code, 204)
        restored = self.page(is_archived="false")["results"][0]
        self.assertEqual(restored["id"], archived["id"])
        self.assertFalse(restored["is_active"])
        self.assertFalse(restored["is_archived"])
        self.assertEqual(
            self.client.patch(url, {"is_active": True}, content_type=JSON).status_code, 200
        )
        self.assertEqual(self.page(is_active="true")["count"], 1)

    def test_unpublishing_is_not_archiving_and_delete_is_soft(self) -> None:
        url = self.create()
        self.assertEqual(
            self.client.patch(url, {"is_active": False}, content_type=JSON).status_code, 200
        )
        self.assertEqual(self.page(is_active="false")["count"], 1)
        self.assertEqual(self.page(is_archived="true")["count"], 0)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.page()["count"], 0)
        self.assertTrue(self.client.get(url).json()["is_archived"])
        self.assertEqual(self.client.post(url + "restore/").status_code, 204)
        self.assertEqual(self.client.get(url).json()["effects"], SWORD["effects"])

    def test_invalid_or_multiple_images_leave_the_previous_upload_untouched(self) -> None:
        url = self.create()
        image_url = url + "image/"
        original = png(4096, 1)
        self.assertEqual(self.upload(image_url, original), 200)
        self.assertEqual(urlsplit(self.client.get(url).json()["image"]).path, image_url)
        before = ItemTemplate.objects.get().image
        assert before.name
        for files in (
            (b"not an image",),
            (png(), png(24, 24)),
            (png(4097, 1),),
            (png(1, 4097),),
            (png().ljust(5 * 1024 * 1024 + 1, b"\0"),),
        ):
            with self.subTest(sizes=[len(file) for file in files]):
                self.assertEqual(self.upload(image_url, *files), 400)
                self.assertEqual(ItemTemplate.objects.get().image.name, before.name)
                with before.storage.open(before.name) as saved:
                    self.assertEqual(saved.read(), original)

    def test_image_replacement_and_deletion_cleanup_only_after_commit(self) -> None:
        url = self.create()
        image_url = url + "image/"
        limit = png(16, 16).ljust(5 * 1024 * 1024, b"\0")
        self.assertEqual(self.upload(image_url, limit), 200)
        first = ItemTemplate.objects.get().image
        assert first.name
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.upload(image_url, png()), 200)
            self.assertTrue(first.storage.exists(first.name))
        second = ItemTemplate.objects.get().image
        assert second.name
        self.assertNotEqual(second.name, first.name)
        self.assertFalse(first.storage.exists(first.name))
        self.assertEqual(Client().get(image_url).status_code, 401)
        self.assertEqual(self.client.post(url + "archive/").status_code, 204)
        self.assertEqual(self.upload(image_url, png()), 409)
        self.assertEqual(self.client.delete(image_url).status_code, 409)
        self.assertEqual(self.client.post(url + "restore/").status_code, 204)
        self.assertEqual(self.client.get(image_url, HTTP_ACCEPT="image/jpeg").status_code, 406)
        response = self.client.get(image_url, HTTP_ACCEPT="image/png")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        content = (
            b"".join(response.streaming_content)
            if isinstance(response, StreamingHttpResponse)
            else response.content
        )
        with Image.open(BytesIO(content)) as picture:
            self.assertEqual(picture.size, (18, 14))
            picture.verify()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.delete(image_url).status_code, 204)
            self.assertTrue(second.storage.exists(second.name))
        self.assertFalse(second.storage.exists(second.name))
        self.assertEqual(self.client.get(image_url).status_code, 404)
        self.assertIsNone(self.client.get(url).json()["image"])

    def test_image_type_comes_from_contents_instead_of_filename(self) -> None:
        url = self.create() + "image/"
        for fmt in ("JPEG", "WEBP"):
            with self.subTest(fmt=fmt):
                source = BytesIO()
                Image.new("RGB", (4, 8), "blue").save(source, fmt)
                self.assertEqual(self.upload(url, source.getvalue()), 200)
                response = self.client.get(url, HTTP_ACCEPT="image/*")
                self.assertEqual(response["Content-Type"], f"image/{fmt.lower()}")
                self.assertIn("no-store", response["Cache-Control"])
                self.assertIsInstance(response, StreamingHttpResponse)
                if isinstance(response, StreamingHttpResponse):
                    self.assertEqual(b"".join(response.streaming_content), source.getvalue())
