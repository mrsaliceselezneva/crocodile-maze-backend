from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management import call_command
from django.core.management.base import CommandError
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

    def test_seed_matches_duels_including_drops_stats_and_art(self):
        self.load()
        self.assertEqual(ItemTemplate.objects.count(), 37)
        self.assertEqual(MonsterTemplate.objects.count(), 19)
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
        self.assertEqual(len(files), 56)

    def test_incompatible_existing_drop_aborts_the_whole_import(self):
        old = ItemTemplate.objects.create(name="Каменный молот", category="CONSUMABLE")
        with self.assertRaises(CommandError):
            self.load()
        self.assertEqual(list(ItemTemplate.objects.all()), [old])
        self.assertFalse(MonsterTemplate.objects.exists())
        self.assertFalse(list(self.root.rglob("*.png")))
