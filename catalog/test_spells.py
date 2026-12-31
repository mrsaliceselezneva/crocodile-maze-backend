from importlib import import_module

from django.apps import apps
from django.db import IntegrityError, connection, transaction
from django.test import TestCase

from users.models import Role, User
from users.testing import bearer_client

from .models import ELEMENTS, UTILITY_SPELLS, ItemTemplate
from .tests import ITEMS, JSON


SPELL = {"name": "Искра", "category": "SPELL", "damage": 5, "mana_cost": 3}


class StormStaffMigrationTests(TestCase):
    def test_only_unchanged_original_staff_receives_thunder(self):
        template = dict(
            name="Посох грозы", description="В синем кристалле грохочет далёкий гром.",
            image="items/storm.png", category="WEAPON", rarity="RARE", size="LARGE",
            action_type="FULL", damage=4, allowed_stats=["intellect"],
            is_equippable=True, equipment_slot="hands",
        )
        original = ItemTemplate.objects.create(**template)
        custom = ItemTemplate.objects.create(**{**template, "damage": 7})
        update = import_module("catalog.migrations.0017_enchant_storm_staff").enchant_starter_staff
        for _ in range(2):
            update(apps, connection.schema_editor())
        original.refresh_from_db()
        custom.refresh_from_db()
        self.assertEqual((original.magic_effect, original.mana_cost), ("THUNDER", 2))
        self.assertEqual((custom.magic_effect, custom.mana_cost), ("", 0))


class SpellCatalogTests(TestCase):
    def setUp(self):
        admin = User.objects.create_user(username="wizard", role=Role.objects.get(code="ADMIN"))
        self.client = bearer_client(admin)

    def create(self, data):
        reply = self.client.post(ITEMS, data, content_type=JSON)
        self.assertEqual(reply.status_code, 201, reply.content)
        return reply.json()

    def test_spell_defaults_and_optional_element(self):
        initial = self.create(SPELL)
        self.assertEqual(
            (initial["size"], initial["magic_effect"], initial["effects"], initial["merchant_price"]),
            ("SMALL", "", [], 6),
        )
        self.assertEqual(initial["allowed_stats"], ["intellect"])
        self.assertTrue(initial["is_usable"])
        self.assertFalse(initial["fits_in_pocket"] or initial["is_equippable"] or initial["hands_required"])
        self.assertEqual(initial["mimic_chance"], 0)
        url = f"{ITEMS}{initial['id']}/"
        for element in ELEMENTS:
            patch = {"size": "LARGE", "magic_effect": element, "action_type": "FULL"}
            changed = self.client.patch(url, patch, content_type=JSON).json()
            self.assertEqual((changed["size"], changed["action_type"]), ("LARGE", "QUICK"))
            self.assertEqual((changed["magic_effect"], changed["mana_cost"], changed["merchant_price"]), (element, 3, 8))
        page = self.client.get(ITEMS, {"category": "SPELL", "boss_reward": "true"}).json()
        self.assertEqual(page["results"], [changed])

    def test_only_utility_scrolls_can_have_zero_damage(self):
        for effect in UTILITY_SPELLS:
            with self.subTest(effect=effect):
                data = {**SPELL, "magic_effect": effect}
                self.assertEqual(self.client.post(ITEMS, data, content_type=JSON).status_code, 400)
                item = self.create({**data, "damage": 0})
                self.assertEqual((item["damage"], item["magic_effect"]), (0, effect))
                if effect in ("GOLEM", "RAISE", "BANSHEE", "ENT", "WOLF", "FORGED"):
                    self.assertEqual(item["mana_cost"], 0 if effect == "FORGED" else 5)
                url = f"{ITEMS}{item['id']}/"
                self.assertEqual(self.client.patch(url, {"magic_effect": "FIRE"}, content_type=JSON).status_code, 400)
                change = {"magic_effect": "FIRE", "damage": 2}
                self.assertEqual(self.client.patch(url, change, content_type=JSON).json()["damage"], 2)
                target = self.client.patch(url, {"magic_effect": effect}, content_type=JSON)
                self.assertEqual(target.json()["damage"], 0)
                gear = {**data, "category": "WEAPON"}
                self.assertEqual(self.client.post(ITEMS, gear, content_type=JSON).status_code, 400)
                with self.assertRaises(IntegrityError), transaction.atomic():
                    ItemTemplate.objects.filter(pk=item["id"]).update(damage=1)

    def test_guidance_has_fixed_cost_rarity_and_size(self):
        overrides = {"mana_cost": 1, "rarity": "COMMON", "size": "SMALL"}
        item = self.create({"name": "Звезда", "category": "SPELL", "magic_effect": "GUIDANCE", **overrides})
        edited = self.client.patch(f"{ITEMS}{item['id']}/", overrides, content_type=JSON).json()
        for row in (item, edited):
            self.assertEqual((row["damage"], row["mana_cost"], row["merchant_price"]), (0, 5, 150))
            self.assertEqual((row["rarity"], row["size"]), ("LEGENDARY", "LARGE"))

    def test_invalid_spell_does_not_change_catalog(self):
        for patch in (
            {"damage": None}, {"damage": 0}, {"defense": 1}, {"mana_cost": 0}, {"mana_cost": -1},
            {"mana_cost": True}, {"mana_cost": 2**31}, {"mana_cost": "2"}, {"magic_effect": "ICE"},
            {"magic_effect": None}, {"allowed_stats": ["strength"]}, {"effects": [{"code": "mana", "value": 2}]},
        ):
            with self.subTest(patch=patch):
                reply = self.client.post(ITEMS, {**SPELL, **patch}, content_type=JSON)
                self.assertEqual(reply.status_code, 400, reply.content)
        for key in ("damage", "mana_cost"):
            data = {field: value for field, value in SPELL.items() if field != key}
            self.assertEqual(self.client.post(ITEMS, data, content_type=JSON).status_code, 400)
        self.assertFalse(ItemTemplate.objects.exists())

    def test_equipment_enchantments_and_passive_mana_are_independent(self):
        for category in ("WEAPON", "SHIELD", "ARMOR"):
            stat = "damage" if category == "WEAPON" else "defense"
            body = {"category": category, "name": category, stat: 3, "effects": [{"code": "mana", "value": 1}]}
            plain = self.create(body)
            self.assertEqual((plain["effects"], plain["merchant_price"]), (body["effects"], 8))
            url = f"{ITEMS}{plain['id']}/"
            for patch in ({"magic_effect": "FIRE"}, {"mana_cost": 1}):
                self.assertEqual(self.client.patch(url, patch, content_type=JSON).status_code, 400)
            enchant = {"magic_effect": "THUNDER", "mana_cost": 2}
            item = self.client.patch(url, enchant, content_type=JSON).json()
            self.assertEqual(item["merchant_price"], 9)
            self.assertEqual(item["mimic_chance"], 44 if category == "WEAPON" else 0)
            self.assertEqual(item["effects"], body["effects"])
            self.assertEqual(self.client.patch(url, {"mana_cost": 0}, content_type=JSON).status_code, 400)
            cleared = self.client.patch(url, {"magic_effect": ""}, content_type=JSON).json()
            self.assertEqual((cleared["mana_cost"], cleared["merchant_price"]), (0, 8))

    def test_database_guards_spell_and_enchantment_properties(self):
        spell = ItemTemplate.objects.create(**SPELL)
        for patch in (
            {"damage": None}, {"damage": 0}, {"mana_cost": 0}, {"magic_effect": "ICE"}, {"allowed_stats": ["strength"]},
            {"is_usable": False}, {"action_type": "FULL"},
        ):
            with self.subTest(patch=patch), self.assertRaises(IntegrityError), transaction.atomic():
                ItemTemplate.objects.filter(pk=spell.pk).update(**patch)
        armor = ItemTemplate.objects.create(name="Латы", category="ARMOR", defense=1)
        for patch in ({"mana_cost": 1}, {"magic_effect": "FIRE"}):
            with self.assertRaises(IntegrityError), transaction.atomic():
                ItemTemplate.objects.filter(pk=armor.pk).update(**patch)
