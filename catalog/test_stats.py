from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase

from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .models import ItemTemplate, MonsterAttack, MonsterTemplate
from .stats import STAT_CODES, attack_stats, weapon_stats
from .test_monsters import BLOCK, MONSTER, MONSTERS
from .tests import ITEMS, JSON, SWORD


class CombatStatsTests(TestCase):
    def setUp(self):
        admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        self.client = bearer_client(admin)

    def test_weapon_defaults_by_name_and_explicit_configuration_survive_legacy_edits(self):
        for name, expected in (
            ("Стальной клинок", ["strength"]), ("Длинный ЛУК", ["dexterity"]),
            ("Кинжал разведчика", ["strength", "dexterity"]), ("Посох", ["intellect"]),
        ):
            result = self.client.post(ITEMS, {**SWORD, "name": name}, content_type=JSON)
            self.assertEqual(result.status_code, 201, result.content)
            self.assertEqual(result.json()["allowed_stats"], expected)
        url = f"{ITEMS}{result.json()['id']}/"
        selected = ["dexterity", "intellect", "strength"]
        response = self.client.patch(url, {"allowed_stats": selected}, content_type=JSON)
        self.assertEqual(response.json()["allowed_stats"], selected)
        renamed = self.client.patch(url, {"name": "Клинок"}, content_type=JSON)
        self.assertEqual(renamed.json()["allowed_stats"], selected)
        shield = self.client.patch(url, {"category": "SHIELD", "defense": 1}, content_type=JSON)
        self.assertEqual(shield.json()["allowed_stats"], [])
        weapon = self.client.patch(url, {"category": "WEAPON", "damage": 2}, content_type=JSON)
        self.assertEqual(weapon.json()["allowed_stats"], ["strength"])

    def test_mimic_profile_and_legacy_patch_preserve_configured_attack_and_id(self):
        item = ItemTemplate.objects.create(
            name="Посох", category="WEAPON", damage=1, is_equippable=True, equipment_slot="hands",
        )
        hit = {"effect": "FIRE", "speed": 1, "value": 4}
        selected = ["strength", "dexterity"]
        payload = {
            **MONSTER, "kind": "MIMIC", "drop_item_id": item.pk,
            "strength": 6, "dexterity": 3, "attacks": [{**hit, "allowed_stats": selected}, BLOCK],
        }
        response = self.client.post(MONSTERS, payload, content_type=JSON)
        self.assertEqual(response.status_code, 201, response.content)
        result = response.json()
        self.assertEqual([result[stat] for stat in STAT_CODES], [6, 3, 1])
        self.assertEqual(result["intelligence"], "STATIC")
        url = f"{MONSTERS}{result['id']}/"
        original = list(MonsterAttack.objects.values_list("pk", flat=True))
        patch = self.client.patch(url, {"intellect": 5, "attacks": [hit, BLOCK]}, content_type=JSON)
        self.assertEqual(patch.status_code, 200, patch.content)
        self.assertEqual(patch.json()["attacks"], result["attacks"])
        self.assertEqual(list(MonsterAttack.objects.values_list("pk", flat=True)), original)
        self.assertEqual([patch.json()[stat] for stat in STAT_CODES], [6, 3, 5])
        change = {"attacks": [{**hit, "allowed_stats": ["intellect"]}, BLOCK]}
        self.assertEqual(self.client.patch(url, change, content_type=JSON).status_code, 200)
        self.assertEqual(attack_stats(MonsterAttack.objects.first()), ["intellect"])
        self.assertEqual(self.client.get(url).json()["attacks"][0]["allowed_stats"], ["intellect"])

    def test_reject_invalid_types_ranges_and_unavailable_stats_atomically(self):
        result = self.client.post(MONSTERS, MONSTER, content_type=JSON).json()
        url = f"{MONSTERS}{result['id']}/"
        self.assertEqual([result[stat] for stat in STAT_CODES], [1, 1, 1])
        for code in STAT_CODES:
            for value in (0, 2**31, True, 2.0, "4", None):
                self.assertEqual(self.client.patch(url, {code: value}, content_type=JSON).status_code, 400)
            with self.assertRaises(IntegrityError), transaction.atomic():
                MonsterTemplate.objects.update(**{code: 0})
        for stats in ([], ["strength", "strength"], ["STR"], ["Dexterity"], [None], [1], "strength", None):
            with self.subTest(stats=stats):
                item = {**SWORD, "allowed_stats": stats}
                self.assertEqual(self.client.post(ITEMS, item, content_type=JSON).status_code, 400)
                action = {**MONSTER["attacks"][0], "allowed_stats": stats}
                patch = {"name": "Отмена", "attacks": [action]}
                self.assertEqual(self.client.patch(url, patch, content_type=JSON).status_code, 400)
        for effect in ("HEAL", "DEFENSE"):
            bad = {**BLOCK, "effect": effect, "allowed_stats": ["strength"]}
            patch = {"attacks": [MONSTER["attacks"][0], bad]}
            self.assertEqual(self.client.patch(url, patch, content_type=JSON).status_code, 400)
        potion = {"name": "Настой", "category": "CONSUMABLE", "allowed_stats": ["dexterity"]}
        self.assertEqual(self.client.post(ITEMS, potion, content_type=JSON).status_code, 400)
        self.assertEqual(self.client.get(url).json(), result)
        self.assertFalse(ItemTemplate.objects.exists())

    def test_large_monster_values_survive_read_and_partial_update(self):
        maximum = 2**31 - 1
        fields = {code: maximum for code in (*STAT_CODES, "health", "defense", "coins", "radius")}
        actions = [{**action, "value": maximum} for action in MONSTER["attacks"]]
        payload = {**MONSTER, **fields, "attacks": actions}
        response = self.client.post(MONSTERS, payload, content_type=JSON)
        self.assertEqual(response.status_code, 201, response.content)
        url = f"{MONSTERS}{response.json()['id']}/"
        changed = self.client.patch(url, {"intelligence": "SMART", "intellect": 7}, content_type=JSON)
        self.assertEqual(changed.status_code, 200, changed.content)
        saved = self.client.get(url).json()
        self.assertEqual({key: saved[key] for key in fields}, {**fields, "intellect": 7})
        self.assertEqual(saved["attacks"], actions)
        for field in fields:
            with self.subTest(field=field):
                self.assertEqual(self.client.patch(url, {field: maximum + 1}, content_type=JSON).status_code, 400)
        self.assertEqual(self.client.get(url).json(), saved)

    def test_large_item_values_and_fractional_effects_are_preserved(self):
        maximum = 2**31 - 1
        for category, field in (("WEAPON", "damage"), ("ARMOR", "defense"), ("SHIELD", "defense")):
            with self.subTest(category=category):
                payload = {
                    "name": "Артефакт", "category": category, field: maximum,
                    "effects": [{"code": "health", "value": 2_500_000.25}],
                }
                response = self.client.post(ITEMS, payload, content_type=JSON)
                self.assertEqual(response.status_code, 201, response.content)
                url = f"{ITEMS}{response.json()['id']}/"
                self.assertEqual(self.client.patch(url, {field: maximum + 1}, content_type=JSON).status_code, 400)
                saved = self.client.get(url).json()
                self.assertEqual(saved[field], maximum)
                self.assertEqual(saved["effects"], payload["effects"])

    def test_legacy_snapshot_prefers_illustration_unless_explicitly_configured(self):
        staff = {"category": "WEAPON", "illustration": "staff", "name": "Лук"}
        self.assertEqual(weapon_stats(staff), ["intellect"])
        self.assertEqual(weapon_stats({**staff, "allowed_stats": ["strength"]}), ["strength"])
        self.assertEqual(weapon_stats({**staff, "category": "SHIELD"}), [])
        self.assertEqual(attack_stats({"effect": "POISON"}), ["dexterity"])
        self.assertEqual(attack_stats({"effect": "HEAL", "allowed_stats": ["strength"]}), [])


class CombatStatsMigrationTests(RoleTransactionTestCase):
    def test_wider_fields_preserve_existing_stats_and_attack_ids(self):
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        before = MigrationExecutor(connection).migrate([("catalog", "0011_combat_stats")]).apps
        monster = before.get_model("catalog", "MonsterTemplate").objects.create(
            name="Волк", health=5, coins=1, radius=20, strength=6, dexterity=4, intellect=2,
        )
        hit = before.get_model("catalog", "MonsterAttack").objects.create(
            monster=monster, value=2, effect="DAMAGE", speed=1, allowed_stats=["dexterity"],
        )
        after = MigrationExecutor(connection).migrate([("catalog", "0012_monster_numeric_fields")]).apps
        row = after.get_model("catalog", "MonsterTemplate").objects.filter(pk=monster.pk)
        self.assertEqual(row.values_list("radius", *STAT_CODES).get(), (20, 6, 4, 2))
        self.assertEqual(row.get().attacks.get(pk=hit.pk).allowed_stats, ["dexterity"])
        row.update(radius=40_000, strength=100_000, dexterity=99_999, intellect=200_000)
        self.assertEqual(row.values_list("radius", *STAT_CODES).get(), (40_000, 100_000, 99_999, 200_000))

    def test_migration_preserves_existing_ids_and_fills_only_damaging_items_and_attacks(self):
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        before = MigrationExecutor(connection).migrate([("catalog", "0010_quick_potions")]).apps
        items = before.get_model("catalog", "ItemTemplate").objects
        for name in ("Лук", "Старый кинжал", "Посох мага", "Меч"):
            items.create(
                name=name, category="WEAPON", damage=2, is_equippable=True, equipment_slot="hands",
            )
        items.create(name="Настой", category="CONSUMABLE")
        wolf = before.get_model("catalog", "MonsterTemplate").objects.create(name="Волк", health=5, coins=1)
        actions = before.get_model("catalog", "MonsterAttack").objects
        ids = [
            actions.create(monster=wolf, effect=effect, value=2, speed=1).pk
            for effect in ("DAMAGE", "POISON", "COLD_DAMAGE", "FIRE", "HEAL", "DEFENSE")
        ]
        MigrationExecutor(connection).migrate([("catalog", "0011_combat_stats")])
        self.assertEqual(list(ItemTemplate.objects.order_by("pk").values_list("allowed_stats", flat=True)), [
            ["dexterity"], ["strength", "dexterity"], ["intellect"], ["strength"], [],
        ])
        self.assertEqual(MonsterTemplate.objects.values_list(*STAT_CODES).get(pk=wolf.pk), (1, 1, 1))
        self.assertEqual(list(MonsterAttack.objects.values_list("id", "allowed_stats")), list(zip(ids, [
            ["strength"], ["dexterity"], ["intellect"], ["intellect"], [], [],
        ])))
