from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.test.utils import CaptureQueriesContext

from users.models import Role, User
from users.testing import bearer_client

from .models import ItemTemplate, MonsterAttack, MonsterTemplate
from .tests import ITEMS, JSON, png

MONSTERS = "/api/admin/monsters/"
BITE = {"description": "Кусает за руку", "effect": "DAMAGE", "value": 7, "speed": 1, "allowed_stats": ["strength"]}
BLOCK = {"description": "", "effect": "DEFENSE", "value": 2, "speed": 2, "allowed_stats": []}
MONSTER = {"name": "Волк", "health": 10, "coins": 8, "attacks": [BITE, BLOCK]}


class MonsterCatalogTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        cls.item = ItemTemplate.objects.create(
            name="Клинок", category="WEAPON", damage=2, is_equippable=True, equipment_slot="hands",
        )
        cls.mimic = {"kind": "MIMIC", "drop_item_id": cls.item.pk}

    def setUp(self) -> None:
        self.client = bearer_client(self.admin)

    def create(self, **fields: Any) -> str:
        response = self.client.post(MONSTERS, {**MONSTER, **fields}, content_type=JSON)
        self.assertEqual(response.status_code, 201, response.content)
        return f"{MONSTERS}{response.json()['id']}/"

    def test_generator_can_read_attacks_imported_without_characteristics(self):
        url = self.create(attacks=[{"effect": "FIRE", "speed": 2, "value": 2}])
        monster = MonsterTemplate.objects.get()
        monster.attacks.update(allowed_stats=[])
        for row in (self.client.get(url).json(), self.client.get(MONSTERS).json()["results"][0]):
            self.assertEqual(row["attacks"][0]["allowed_stats"], ["intellect"])
        self.assertEqual(monster.attacks.get().allowed_stats, [])

    def test_only_admin_can_modify_monsters_and_teachers_can_read(self) -> None:
        url = self.create()
        clients = [(Client(), 401)]
        for role in ("GUEST", "STUDENT"):
            user = User.objects.create_user(username=role, role=Role.objects.get(code=role))
            clients.append((bearer_client(user), 403))
        teacher = bearer_client(
            User.objects.create_user(username="teacher", role=Role.objects.get(code="TEACHER"))
        )
        self.assertEqual(teacher.get(url).json(), self.client.get(url).json())
        for path, methods in (
            (MONSTERS, ("GET", "POST")),
            (url, ("GET", "PUT", "PATCH", "DELETE")),
            (url + "archive/", ("POST",)),
            (url + "restore/", ("POST",)),
            (url + "permanent/", ("DELETE",)),
            (url + "image/", ("GET", "PUT", "DELETE")),
        ):
            for method in methods:
                if method != "GET":
                    self.assertEqual(teacher.generic(method, path).status_code, 403)
                for client, expected in clients:
                    with self.subTest(path=path, method=method, expected=expected):
                        self.assertEqual(client.generic(method, path).status_code, expected)

    def test_create_and_update_actions_without_losing_order_or_stats(self) -> None:
        url = self.create()
        data = self.client.get(url).json()
        self.assertEqual({key: data[key] for key in MONSTER}, MONSTER)
        for field in ("created_at", "updated_at"):
            self.assertTrue(data[field].endswith("+04:00"))
        self.assertEqual(
            (data["kind"], data["intelligence"], data["defense"]), ("MONSTER", "MOBILE", 0)
        )
        self.assertTrue(data["is_active"])
        self.assertFalse(data["is_archived"] or data["drop_item_available"])
        self.assertIsNone(data["drop_item_name"])
        self.assertIsNone(data["drop_item_id"])
        self.assertEqual(data["drop_chance"], 0)

        patch = self.client.patch(url, {"defense": 2, "intelligence": "SMART"}, content_type=JSON)
        self.assertEqual(patch.status_code, 200, patch.content)
        self.assertEqual(patch.json()["attacks"], MONSTER["attacks"])
        self.assertEqual(patch.json()["intelligence"], "SMART")
        self.assertEqual(patch.json()["defense"], 2)

        replacement = {**MONSTER, "name": "Серый волк", "attacks": [BLOCK, BITE, BITE]}
        response = self.client.put(url, replacement, content_type=JSON)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["attacks"], replacement["attacks"])
        self.assertEqual(self.client.get(url).json()["attacks"], replacement["attacks"])
        self.assertEqual(MonsterAttack.objects.count(), 3)
        self.assertEqual(response.json()["id"], data["id"])

    def test_unchanged_actions_keep_ids_for_learned_behavior(self) -> None:
        url = self.create(intelligence="SMART")
        before = list(MonsterAttack.objects.values_list("id", flat=True))
        block = {key: value for key, value in BLOCK.items() if key != "description"}
        patch = {"name": "Хитрый волк", "radius": 4, "attacks": [BITE, block]}
        updated = self.client.patch(url, patch, content_type=JSON)
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(updated.json()["radius"], 4)
        self.assertEqual(list(MonsterAttack.objects.values_list("id", flat=True)), before)
        self.client.patch(url, {"attacks": [block, BITE]}, content_type=JSON)
        self.assertEqual(MonsterAttack.objects.count(), 2)
        self.assertFalse(MonsterAttack.objects.filter(pk__in=before).exists())

    def test_actions_allow_optional_description_and_repeated_effects(self) -> None:
        heal = {"effect": "HEAL", "value": 9, "speed": 2, "description": "а" * 150, "allowed_stats": []}
        for effect, stat in (
            ("DAMAGE", "strength"), ("COLD_DAMAGE", "intellect"), ("FIRE", "intellect"), ("POISON", "dexterity"),
        ):
            with self.subTest(effect=effect):
                attack = {"effect": effect, "value": 3, "speed": 1}
                url = self.create(attacks=[attack, heal])
                expected = {**attack, "description": "", "allowed_stats": [stat]}
                self.assertEqual(self.client.get(url).json()["attacks"], [expected, heal])
                change = {"attacks": [attack, attack, BLOCK, heal]}
                result = self.client.patch(url, change, content_type=JSON)
                self.assertEqual(result.status_code, 200, result.content)
                self.assertEqual(result.json()["attacks"], [expected, expected, BLOCK, heal])

    def test_default_radius_and_actions_on_partial_update(self) -> None:
        legacy = {"effect": "DAMAGE", "value": 4, "speed": 2}
        url = self.create(attacks=[legacy])
        initial = self.client.get(url).json()
        self.assertEqual(initial["radius"], 3)
        self.assertEqual(initial["attacks"], [{**legacy, "description": "", "allowed_stats": ["strength"]}])
        actions = [BITE, BLOCK, BITE]
        changed = self.client.patch(url, {"radius": 20, "attacks": actions}, content_type=JSON)
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertEqual(changed.json()["attacks"], actions)
        self.assertEqual(changed.json()["radius"], 20)
        other = self.client.patch(url, {"intelligence": "SMART", "coins": 5}, content_type=JSON)
        self.assertEqual(other.json()["radius"], 20)
        self.assertEqual(other.json()["attacks"], actions)
        self.client.patch(url, {"attacks": [legacy]}, content_type=JSON)
        saved = self.client.get(url).json()
        self.assertEqual(saved["radius"], 20)
        self.assertEqual(saved["attacks"], initial["attacks"])

    def test_radius_changes_with_movement_and_mimic_kind(self) -> None:
        url = self.create(intelligence="SMART", radius=1)
        self.assertEqual(self.client.get(url).json()["radius"], 1)
        for change, expected in (
            ({"intelligence": "STATIC"}, 0),
            ({"intelligence": "MOBILE"}, 3),
            ({"radius": 6}, 6),
            (self.mimic, 0),
            ({"radius": 9, "intelligence": "SMART"}, 0),
            ({"kind": "MONSTER", "intelligence": "SMART"}, 3),
            ({"intelligence": "STATIC", "radius": 4}, 0),
            ({"intelligence": "MOBILE", "radius": 12}, 12),
        ):
            with self.subTest(change=change):
                result = self.client.patch(url, change, content_type=JSON)
                self.assertEqual(result.status_code, 200, result.content)
                self.assertEqual(result.json()["radius"], expected)
                self.assertEqual(self.client.get(url).json()["radius"], expected)

    def test_invalid_radius_and_manual_chances_keep_template_unchanged(self) -> None:
        url = self.create(radius=7)
        before = self.client.get(url).json()
        changes = [{"radius": value} for value in (0, -1, 2**31, 1.5, "1", True, None)]
        for field in ("weight", "chance"):
            changes.append({"attacks": [BITE, {**BLOCK, field: 1}]})
        for change in changes:
            with self.subTest(change=change):
                result = self.client.patch(url, {"name": "Другое", **change}, content_type=JSON)
                self.assertEqual(result.status_code, 400, result.content)
                self.assertEqual(self.client.get(url).json(), before)

    def test_invalid_templates_and_actions_are_not_saved(self) -> None:
        for bad in (
            {"name": " "},
            {"name": "а" * 151},
            {"kind": "OTHER"},
            {"intelligence": "OTHER"},
            {"coins": 0},
            {"coins": "2"},
            {"health": False},
            {"health": 0},
            {"defense": -1},
            {"coins": 2147483648},
            {"defense": 0.1},
            {"drop_item_id": self.item.pk},
            {"drop_chance": 1},
            {"is_archived": True},
            {"is_active": 1},
            {"image": "url"},
            {"drop_item_name": "Зелье"},
            {"drop_item_available": True},
            {"attacks": []},
            {"attacks": [BLOCK]},
            {"attacks": [BLOCK, {**BLOCK, "effect": "HEAL"}]},
            {"attacks": {}},
            {"attacks": [{**BITE, "effect": "FAST"}]},
        ):
            with self.subTest(bad=bad):
                response = self.client.post(MONSTERS, {**MONSTER, **bad}, content_type=JSON)
                self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(MonsterTemplate.objects.exists())
        url = self.create()
        before = self.client.get(url).json()
        for bad in (
            {},
            {"speed": 1},
            {"effect": "DAMAGE", "value": 3},
            {"effect": "DAMAGE", "speed": 1},
            {**BITE, "speed": 0},
            {**BITE, "speed": 3},
            {**BITE, "speed": "1"},
            {**BITE, "speed": False},
            {**BITE, "name": "Укус"},
            {**BITE, "description": "а" * 151},
            {**BITE, "description": None},
            {**BITE, "description": 12},
            {**BITE, "value": 0},
            {**BITE, "value": "3"},
            {**BITE, "value": 2147483648},
            {**BITE, "extra": 1},
        ):
            with self.subTest(bad=bad):
                patch = {"name": "Не сохранять", "attacks": [BITE, bad]}
                result = self.client.patch(url, patch, content_type=JSON)
                self.assertEqual(result.status_code, 400, result.content)
                self.assertEqual(self.client.get(url).json(), before)

    def test_mimic_always_uses_static_intelligence(self) -> None:
        url = self.create(**self.mimic, intelligence="SMART")
        self.assertEqual(self.client.get(url).json()["intelligence"], "STATIC")
        patch = self.client.patch(url, {"intelligence": "MOBILE"}, content_type=JSON)
        self.assertEqual(patch.json()["intelligence"], "STATIC")
        change = {"kind": "MONSTER", "intelligence": "SMART"}
        normal = self.client.patch(url, change, content_type=JSON)
        self.assertEqual(normal.json()["intelligence"], "SMART")
        mimic = self.client.patch(url, self.mimic, content_type=JSON)
        self.assertEqual(mimic.json()["intelligence"], "STATIC")
        self.assertEqual(self.client.get(url).json()["intelligence"], "STATIC")

    def test_mimic_requires_active_weapon_and_rejects_manual_percent(self) -> None:
        inactive = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", damage=1, is_equippable=True, equipment_slot="hands", is_active=False,
        )
        potion = ItemTemplate.objects.create(name="Зелье", category="CONSUMABLE")
        armor = ItemTemplate.objects.create(name="Броня", category="ARMOR", defense=1)
        url = self.create()
        for invalid in (
            {"drop_item_id": None},
            {"drop_item_id": inactive.pk},
            {"drop_item_id": armor.pk},
            {"drop_item_id": potion.pk},
            {"drop_item_id": True},
            {"drop_item_id": 9999999},
            {"drop_item_id": [self.item.pk]},
            {"drop_chance": 0},
            {"drop_chance": 25},
            {"legacy_drop_chance": 25},
            {"drop_chance": 101},
            {"drop_chance": -1},
            {"drop_chance": 10.1},
            {"drop_chance": True},
        ):
            with self.subTest(invalid=invalid):
                request = {**self.mimic, **invalid}
                response = self.client.patch(url, request, content_type=JSON)
                self.assertEqual(response.status_code, 400, response.content)
        response = self.client.patch(url, self.mimic, content_type=JSON)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["drop_chance"], 80)
        self.assertNotIn("legacy_drop_chance", response.json())
        self.assertEqual(response.json()["drop_item_name"], self.item.name)
        self.assertTrue(response.json()["drop_item_available"])
        normal = self.client.patch(url, {"kind": "MONSTER"}, content_type=JSON).json()
        self.assertIsNone(normal["drop_item_id"])
        self.assertIsNone(normal["drop_item_name"])
        self.assertEqual(normal["drop_chance"], 0)
        self.assertEqual(normal["coins"], MONSTER["coins"])

    def test_mimic_and_picker_share_live_price_and_nonzero_chance_for_rare_drops(self):
        url = self.create(**self.mimic)
        self.item.effects.create(code="health", value=2)
        for rarity, damage, price, chance in (
            ("COMMON", 2, 7, 57), ("EPIC", 3, 20, 20), ("LEGENDARY", 2**31 - 1, 2**31 + 20, 1),
        ):
            ItemTemplate.objects.filter(pk=self.item.pk).update(rarity=rarity, damage=damage)
            picker = self.client.get(f"{ITEMS}{self.item.pk}/").json()
            self.assertEqual((picker["merchant_price"], picker["mimic_chance"]), (price, chance))
            self.assertEqual(self.client.get(url).json()["drop_chance"], chance)
            self.assertEqual(self.client.get(MONSTERS).json()["results"][0]["drop_chance"], chance)

    def test_historical_item_link_is_preserved_but_does_not_give_a_drop(self):
        potion = ItemTemplate.objects.create(name="Зелье", category="CONSUMABLE")
        url = self.create(**self.mimic)
        MonsterTemplate.objects.update(drop_item=potion, legacy_drop_chance=100)
        previous = self.client.patch(url, {"coins": 5}, content_type=JSON).json()
        self.assertEqual(previous["drop_item_id"], potion.pk)
        self.assertFalse(previous["drop_item_available"])
        self.assertEqual(previous["drop_chance"], 0)
        updated = self.client.patch(url, {"drop_item_id": self.item.pk}, content_type=JSON).json()
        self.assertEqual(updated["drop_chance"], 80)

    def test_archived_item_keeps_links_but_cannot_be_chosen_for_new_mimics(self) -> None:
        url = self.create(**self.mimic)
        item_url = f"{ITEMS}{self.item.pk}/"
        self.assertEqual(self.client.delete(item_url).status_code, 204)
        self.assertEqual(self.client.delete(item_url + "permanent/").status_code, 409)
        updated = self.client.patch(url, {**self.mimic, "coins": 4}, content_type=JSON)
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(updated.json()["drop_item_id"], self.item.pk)
        self.assertEqual(updated.json()["drop_item_name"], self.item.name)
        self.assertFalse(updated.json()["drop_item_available"])
        invalid = self.client.post(MONSTERS, {**MONSTER, **self.mimic}, content_type=JSON)
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("drop_item_id", invalid.json())
        self.assertEqual(self.client.post(item_url + "restore/").status_code, 204)
        self.assertFalse(self.client.get(url).json()["drop_item_available"])
        self.client.patch(item_url, {"is_active": True, "name": "Мана"}, content_type=JSON)
        active = self.client.get(url).json()
        self.assertTrue(active["drop_item_available"])
        self.assertEqual(active["drop_item_name"], "Мана")
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.client.delete(item_url + "permanent/").status_code, 409)
        self.assertEqual(self.client.delete(url + "permanent/").status_code, 204)
        self.assertEqual(self.client.delete(item_url + "permanent/").status_code, 204)

    def test_search_filters_ordering_and_pagination(self) -> None:
        self.create()
        self.create(**self.mimic, name="Сундук", intelligence="STATIC", description="Тайник")
        self.create(**self.mimic, name="Бочка", intelligence="STATIC", is_active=False)
        query = {"kind": "MIMIC", "intelligence": "STATIC", "ordering": "name"}
        data = self.client.get(MONSTERS, {**query, "page_size": 1, "page": 2}).json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["results"][0]["name"], "Сундук")
        for extra in ({"search": "таЙник"}, {"search": "сундук"}, {"is_active": "true"}):
            filtered = self.client.get(MONSTERS, {**query, **extra}).json()
            self.assertEqual(filtered["count"], 1)
            self.assertEqual(filtered["results"][0]["name"], "Сундук")
        for field in ("kind", "intelligence", "is_archived", "ordering"):
            self.assertEqual(self.client.get(MONSTERS, {field: "OTHER"}).status_code, 400)
        with CaptureQueriesContext(connection) as queries:
            self.client.get(MONSTERS, {"page_size": 1})
        with self.assertNumQueries(len(queries)):
            self.client.get(MONSTERS, {"page_size": 3})

    def test_intelligence_ordering_uses_levels_and_stable_id_ties(self) -> None:
        self.create(name="Ворон", intelligence="SMART")
        self.create(name="Волк", intelligence="MOBILE")
        self.create(name="Сундук", **self.mimic)
        self.create(name="Башня", intelligence="STATIC")
        for ordering, expected in (
            ("intelligence", ["Сундук", "Башня", "Волк", "Ворон"]),
            ("-intelligence", ["Ворон", "Волк", "Сундук", "Башня"]),
        ):
            data = self.client.get(MONSTERS, {"ordering": ordering}).json()
            self.assertEqual([row["name"] for row in data["results"]], expected)

    def test_archive_restore_and_permanent_delete_with_image(self) -> None:
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))
        url = self.create()
        image_url = url + "image/"
        file = SimpleUploadedFile("wolf.png", png(), content_type="image/png")
        body = encode_multipart(BOUNDARY, {"image": file})
        response = self.client.put(image_url, body, content_type=MULTIPART_CONTENT)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(urlsplit(response.json()["image"]).path, image_url)
        image = MonsterTemplate.objects.get().image
        self.assertTrue(image.name.startswith("monsters/"))
        self.assertEqual(self.client.post(url + "archive/").status_code, 204)
        self.assertEqual(self.client.get(MONSTERS).json()["count"], 0)
        self.assertEqual(self.client.get(MONSTERS, {"is_archived": "true"}).json()["count"], 1)
        self.assertEqual(self.client.patch(url, {"health": 3}, content_type=JSON).status_code, 409)
        self.assertEqual(self.client.delete(image_url).status_code, 409)
        self.assertEqual(self.client.post(url + "restore/").status_code, 204)
        self.assertFalse(self.client.get(url).json()["is_active"])
        loaded = self.client.get(image_url, HTTP_ACCEPT="image/png")
        self.assertEqual(b"".join(loaded.streaming_content), png())
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.delete(url + "permanent/").status_code, 204)
        self.assertFalse(image.storage.exists(image.name))
        self.assertFalse(MonsterAttack.objects.exists())
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_replacing_and_removing_a_shared_image_keeps_the_archived_owner(self) -> None:
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))
        self.item.image.save("shared.png", ContentFile(png()))
        shared = self.item.image
        first = self.create()
        second = self.create()
        MonsterTemplate.objects.update(image=shared.name)
        self.assertEqual(self.client.delete(second).status_code, 204)

        upload = SimpleUploadedFile("new.png", png(23, 12), content_type="image/png")
        body = encode_multipart(BOUNDARY, {"image": upload})
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.put(
                f"{ITEMS}{self.item.pk}/image/", body, content_type=MULTIPART_CONTENT
            )
            self.assertEqual(result.status_code, 200, result.content)
        self.assertTrue(shared.storage.exists(shared.name))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.delete(first + "image/").status_code, 204)
        self.assertTrue(shared.storage.exists(shared.name))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.delete(second + "permanent/").status_code, 204)
            self.assertTrue(shared.storage.exists(shared.name))
        self.assertFalse(shared.storage.exists(shared.name))

    def test_permanent_delete_checks_the_other_catalog_after_commit(self) -> None:
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))
        self.item.image.save("shared.png", ContentFile(png()))
        shared = self.item.image
        url = self.create()
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.delete(f"{ITEMS}{self.item.pk}/permanent/")
            self.assertEqual(result.status_code, 204)
            # Другой владелец появляется в той же транзакции уже после удаления предмета.
            MonsterTemplate.objects.update(image=shared.name)
        self.assertTrue(shared.storage.exists(shared.name))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.delete(url + "image/").status_code, 204)
        self.assertFalse(shared.storage.exists(shared.name))

    def test_database_guards_reward_and_combat_stats(self) -> None:
        self.create(**self.mimic)
        for bad in (
            {"coins": 0},
            {"kind": "MONSTER"},
            {"drop_item": None},
            {"legacy_drop_chance": 101},
            {"radius": 1},
            {"intelligence": "MOBILE"},
            {"intelligence": "SMART"},
        ):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError), transaction.atomic():
                MonsterTemplate.objects.update(**bad)
        for bad in ({"speed": 0}, {"speed": 3}, {"effect": "OTHER"}):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError), transaction.atomic():
                MonsterAttack.objects.update(**bad)
        moving = MonsterTemplate.objects.create(name="Лиса", health=2, coins=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            MonsterTemplate.objects.filter(pk=moving.pk).update(radius=0)


class MonsterActionMigrationTests(TestCase):
    def test_migration_keeps_legacy_percent_and_links_to_non_weapons(self) -> None:
        before = MigrationExecutor(connection).migrate([("catalog", "0013_itemtemplate_armor_part")]).apps
        item = before.get_model("catalog", "ItemTemplate").objects.create(name="Настой", category="CONSUMABLE")
        old = before.get_model("catalog", "MonsterTemplate").objects.create(
            name="Сундук", health=3, coins=2, kind="MIMIC", intelligence="STATIC", radius=0,
            drop_item=item, drop_chance=37,
        )
        connection.check_constraints()
        after = MigrationExecutor(connection).migrate([("catalog", "0014_mimic_weapons")]).apps
        saved = after.get_model("catalog", "MonsterTemplate").objects.get(pk=old.pk)
        self.assertEqual((saved.drop_item_id, saved.legacy_drop_chance), (item.pk, 37))

    def test_known_types_and_action_weights_migrate_without_changing_order(self) -> None:
        before = MigrationExecutor(connection).migrate([("catalog", "0006_monster_actions")]).apps
        monsters = before.get_model("catalog", "MonsterTemplate").objects
        attacks = before.get_model("catalog", "MonsterAttack").objects
        for level in ("STATIC", "MOBILE", "SMART"):
            monster = monsters.create(name=level, intelligence=level, health=7, coins=2)
            attacks.create(monster=monster, effect="DAMAGE", speed=1, value=2)
        item = before.get_model("catalog", "ItemTemplate").objects.create(
            name="Кольцо", category="ACCESSORY"
        )
        monsters.create(
            name="Мимик", health=4, coins=3, kind="MIMIC", intelligence="STATIC",
            drop_item=item, drop_chance=25, is_active=False, is_archived=True,
        )
        attack_ids = list(attacks.order_by("pk").values_list("pk", flat=True))
        connection.check_constraints()
        after = MigrationExecutor(connection).migrate([("catalog", "0007_monster_behavior")]).apps
        rows = after.get_model("catalog", "MonsterTemplate").objects.order_by("pk")
        self.assertEqual(list(rows.values_list("radius", flat=True)), [0, 3, 3, 0])
        actions = after.get_model("catalog", "MonsterAttack").objects.order_by("pk")
        self.assertEqual(list(actions.values_list("pk", "weight")), [(pk, 1) for pk in attack_ids])

    def test_existing_actions_keep_identity_order_and_descriptions(self) -> None:
        before = MigrationExecutor(connection).migrate([("catalog", "0005_monster_rewards")]).apps
        items = before.get_model("catalog", "ItemTemplate").objects
        monsters = before.get_model("catalog", "MonsterTemplate").objects
        attacks = before.get_model("catalog", "MonsterAttack").objects
        item = items.create(name="Зелье", category="CONSUMABLE")
        mimic = monsters.create(
            name="Сундук",
            health=20,
            coins=6,
            kind="MIMIC",
            intelligence="SMART",
            drop_item=item,
            drop_chance=31,
            is_active=False,
            is_archived=True,
        )
        other = monsters.create(name="Страж", health=40, coins=11, intelligence="SMART")
        expected = []
        for speed, effect in ((1, "DAMAGE"), (2, "DEFENSE"), (7, "DAMAGE")):
            action = attacks.create(
                monster=mimic, name=f"Приём {speed}", effect=effect, value=9, speed=speed
            )
            expected.append((action.pk, action.name, effect, 9, min(speed, 2)))

        connection.check_constraints()
        after = MigrationExecutor(connection).migrate([("catalog", "0006_monster_actions")]).apps
        updated = after.get_model("catalog", "MonsterTemplate").objects
        saved = updated.get(pk=mimic.pk)
        self.assertEqual(saved.intelligence, "STATIC")
        self.assertTrue(saved.is_archived)
        self.assertEqual((saved.drop_item_id, saved.drop_chance, saved.coins), (item.pk, 31, 6))
        self.assertEqual(updated.get(pk=other.pk).intelligence, "SMART")
        self.assertEqual(
            list(saved.attacks.values_list("pk", "description", "effect", "value", "speed")),
            expected,
        )
