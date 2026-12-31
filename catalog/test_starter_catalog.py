from importlib import import_module
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from PIL import Image

from .models import ItemTemplate, MonsterTemplate
from .starter_catalog import build_items, build_monsters


class StarterCatalogTests(TestCase):
    def setUp(self):
        media = TemporaryDirectory()
        self.addCleanup(media.cleanup)
        self.root = Path(media.name)
        self.enterContext(self.settings(MEDIA_ROOT=media.name))

    def load(self):
        call_command("seed_catalog", stdout=StringIO())

    def test_necromancy_upgrade_only_extends_an_existing_catalog_once(self):
        install = import_module("catalog.migrations.0021_necromancy_catalog").install
        editor = connection.schema_editor()
        install(apps, editor)
        self.assertFalse(ItemTemplate.objects.exists())
        self.assertFalse(MonsterTemplate.objects.exists())
        earlier = MonsterTemplate.objects.create(name="Страж", health=5, coins=1)
        install(apps, editor)
        spells = list(ItemTemplate.objects.order_by("pk"))
        enemy = MonsterTemplate.objects.exclude(pk=earlier.pk).get()
        self.assertEqual(enemy.name, "Некромант")
        self.assertEqual(list(enemy.attacks.values_list("effect", "allowed_stats")), [
            ("DRAIN", ["intellect"]), ("POISON", ["dexterity"]), ("DEFENSE", []),
        ])
        self.assertCountEqual([row.magic_effect for row in spells], ["DRAIN", "BONE", "RAISE"])
        for row in [enemy, *spells]:
            with Image.open(row.image.path) as art:
                art.verify()
        ItemTemplate.objects.filter(pk=spells[0].pk).update(is_archived=True, is_active=False)
        MonsterTemplate.objects.filter(pk=enemy.pk).update(health=15)
        install(apps, editor)
        self.assertEqual(ItemTemplate.objects.count(), 3)
        self.assertTrue(ItemTemplate.objects.get(pk=spells[0].pk).is_archived)
        self.assertEqual(MonsterTemplate.objects.exclude(pk=earlier.pk).get().health, 15)
        self.assertEqual(len(list(self.root.rglob("*.png"))), 4)

    def test_upgrade_adds_druid_spells_and_preserves_custom_text(self):
        install = import_module("catalog.migrations.0023_druid_spells").install
        editor = connection.schema_editor()
        install(apps, editor)
        self.assertFalse(ItemTemplate.objects.exists())
        MonsterTemplate.objects.create(name="Страж", health=5, coins=1)
        import_module("catalog.migrations.0021_necromancy_catalog").install(apps, editor)
        ItemTemplate.objects.filter(magic_effect="RAISE").update(description="Авторский текст")
        install(apps, editor)
        install(apps, editor)
        for _ in range(2):
            import_module("catalog.migrations.0024_forged_and_banshee").install(apps, editor)
        for effect in ("RAISE", "ENT", "WOLF", "GOLEM", "FORGED", "BANSHEE"):
            item = ItemTemplate.objects.get(magic_effect=effect)
            self.assertEqual((item.damage, item.mana_cost, item.category), (0, 0 if effect == "FORGED" else 5, "SPELL"))
            with Image.open(item.image.path) as art:
                art.verify()
            if effect == "RAISE":
                self.assertEqual(item.description, "Авторский текст")
            else:
                expected = next(i for i in build_items() if i.magic_effect == effect)
                self.assertEqual((item.name, item.description), (expected.name, expected.description))

    def test_guidance_upgrade_preserves_edits_and_archived_scrolls(self):
        install = import_module("catalog.migrations.0026_guidance").install
        editor = connection.schema_editor()
        install(apps, editor)
        self.assertFalse(ItemTemplate.objects.exists())
        ItemTemplate.objects.create(name="Зелье", category="CONSUMABLE")
        install(apps, editor)
        spell = ItemTemplate.objects.get(magic_effect="GUIDANCE")
        expected = next(i for i in build_items() if i.magic_effect == "GUIDANCE")
        for key in ("name", "description", "category", "rarity", "size", "damage", "mana_cost", "allowed_stats",
                    "action_type", "is_usable", "is_active"):
            self.assertEqual(getattr(spell, key), getattr(expected, key))
        with Image.open(spell.image.path) as art:
            art.verify()
        ItemTemplate.objects.filter(pk=spell.pk).update(name="Звезда", is_active=False, is_archived=True)
        install(apps, editor)
        spell = ItemTemplate.objects.get(magic_effect="GUIDANCE")
        self.assertEqual((spell.name, spell.is_archived), ("Звезда", True))
        self.assertEqual(len(list(self.root.rglob("*.png"))), 1)

    def test_upgrade_adds_mimics_once_with_matching_drops_and_attacks(self):
        install = import_module("catalog.migrations.0022_new_mimics").install
        editor = connection.schema_editor()
        install(apps, editor)
        self.assertFalse(MonsterTemplate.objects.exists())
        self.load()
        expected = build_monsters()[-3:]
        MonsterTemplate.objects.filter(name__in=[m.name for m in expected]).delete()
        install(apps, editor)
        install(apps, editor)
        for model in expected:
            actual = MonsterTemplate.objects.get(name=model.name)
            for key in ("kind", "intelligence", "radius", "description", "health", "defense",
                        "strength", "dexterity", "intellect", "coins"):
                self.assertEqual(getattr(actual, key), getattr(model, key))
            self.assertEqual(actual.drop_item.name, model.drop_item.name)
            self.assertEqual(list(actual.attacks.values_list("effect", "value", "speed", "allowed_stats")),
                             [(a.effect, a.value, a.speed, a.allowed_stats) for a in model.attacks.all()])
            with Image.open(actual.image.path) as art:
                art.verify()

    def test_seed_matches_duels_including_drops_stats_and_art(self):
        self.load()
        self.assertEqual(ItemTemplate.objects.count(), 43)
        self.assertEqual(MonsterTemplate.objects.count(), 22)
        for example in [*build_items(), *build_monsters()]:
            row = type(example).objects.get(name=example.name)
            with Image.open(row.image.path) as art:
                self.assertEqual(art.mode, "RGBA")
                alpha_min, alpha_max = art.getchannel("A").getextrema()
                self.assertEqual(alpha_min, 0)
                self.assertGreaterEqual(alpha_max, 254)
                self.assertGreaterEqual(min(art.size), 240)
                # Одна почти квадратная ячейка, а не лист со всеми рисунками.
                self.assertLess(max(art.size) / min(art.size), 1.25, row.name)
                # Если срез прошёл по соседнему рисунку, у края останутся непрозрачные пиксели.
                solid = art.getchannel("A").point(lambda alpha: 255 if alpha >= 128 else 0)
                left, top, right, bottom = solid.getbbox()
                self.assertGreater(min(left, top, art.width - right, art.height - bottom), 0, row.name)
            if isinstance(row, ItemTemplate):
                for key in ["rarity", "size", "category", "damage", "defense", "action_type",
                            "allowed_stats", "mana_cost", "magic_effect", "armor_part", "equipment_slot", "is_equippable"]:
                    self.assertEqual(getattr(example, key), getattr(row, key), (row.name, key))
                self.assertEqual(list(row.effects.values_list("code", "value")),
                                 [(e.code, e.value) for e in example.effects.all()])
            else:
                for key in ["kind", "intelligence", "radius", "health", "defense", "strength",
                            "dexterity", "intellect", "coins", "points", "drop_chance"]:
                    self.assertEqual(getattr(example, key), getattr(row, key), (row.name, key))
                self.assertEqual(str(row.drop_item), str(example.drop_item))
                self.assertEqual(list(row.attacks.values_list("effect", "value", "speed", "allowed_stats")),
                                 [(a.effect, a.value, a.speed, a.allowed_stats) for a in example.attacks.all()])

    def test_repeat_does_not_replace_edits_or_duplicate_files(self):
        self.load()
        files = set(self.root.rglob("*.png"))
        MonsterTemplate.objects.filter(intelligence="BOSS").update(health=42)
        self.load()
        self.assertEqual(MonsterTemplate.objects.filter(health=42).count(), 3)
        self.assertEqual(set(self.root.rglob("*.png")), files)
        self.assertEqual(len(files), 65)

    def test_incompatible_existing_drop_aborts_the_whole_import(self):
        old = ItemTemplate.objects.create(name="Каменный молот", category="CONSUMABLE")
        with self.assertRaises(CommandError):
            self.load()
        self.assertEqual(list(ItemTemplate.objects.all()), [old])
        self.assertFalse(MonsterTemplate.objects.exists())
        self.assertFalse(list(self.root.rglob("*.png")))
