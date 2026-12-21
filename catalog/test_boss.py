from unittest.mock import patch
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.test import TestCase

from users.models import Role, User
from users.testing import bearer_client

from .models import ItemTemplate, MonsterTemplate
from .rewards import award_victory, monster_loot
from .test_monsters import ITEMS, JSON, MONSTER, MONSTERS


class BossCatalogTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        admin = User.objects.create_user(username="boss-editor", role=Role.objects.get(code="ADMIN"))
        cls.admin = admin
        cls.shield = ItemTemplate.objects.create(
            name="Щит", category="SHIELD", defense=2, is_equippable=True, equipment_slot="hands",
        )
        cls.weapon = ItemTemplate.objects.create(
            name="Копьё", category="WEAPON", damage=5, is_equippable=True, equipment_slot="hands",
        )
        cls.boss = {
            **MONSTER, "kind": "MONSTER", "intelligence": "BOSS", "points": 8, "intellect": 10_000,
            "drop_item_id": cls.shield.pk,
        }

    def setUp(self):
        self.client = bearer_client(self.admin)

    def create(self):
        response = self.client.post(MONSTERS, self.boss, content_type=JSON)
        self.assertEqual(response.status_code, 201, response.content)
        return f"{MONSTERS}{response.json()['id']}/"

    def test_boss_intellect_defaults_to_ten_or_higher_previous_value(self):
        body = {key: value for key, value in self.boss.items() if key != "intellect"}
        new = self.client.post(MONSTERS, body, content_type=JSON)
        self.assertEqual(new.status_code, 201, new.content)
        self.assertEqual(new.json()["intellect"], 10)
        for intellect in (1, 9, 10, 23):
            with self.subTest(intellect=intellect):
                normal = self.client.post(MONSTERS, {**MONSTER, "intellect": intellect}, content_type=JSON)
                self.assertEqual(normal.json()["intellect"], intellect)
                url = f"{MONSTERS}{normal.json()['id']}/"
                change = {"intelligence": "BOSS", "drop_item_id": self.shield.pk, "points": 1}
                promoted = self.client.patch(url, change, content_type=JSON)
                self.assertEqual(promoted.status_code, 200, promoted.content)
                self.assertEqual(promoted.json()["intellect"], max(10, intellect))
                renamed = self.client.patch(url, {"name": "Страж ворот"}, content_type=JSON).json()
                self.assertEqual(renamed["intellect"], max(10, intellect))
                demoted = self.client.patch(url, {"intelligence": "SMART", "intellect": 1}, content_type=JSON)
                self.assertEqual(demoted.json()["intellect"], 1)

    def test_boss_with_explicit_low_intellect_is_rejected_on_create_and_patch(self):
        url = self.create()
        for intellect in (-1, 0, 1, 9):
            for response in (
                self.client.post(MONSTERS, {**self.boss, "intellect": intellect}, content_type=JSON),
                self.client.patch(url, {"intellect": intellect}, content_type=JSON),
            ):
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json()["intellect"], ["Интеллект босса должен быть не меньше 10."])
        self.assertEqual(MonsterTemplate.objects.get().intellect, 10_000)
        self.assertEqual(self.client.patch(url, {"intellect": 10}, content_type=JSON).json()["intellect"], 10)

    def test_edit_filter_and_sort_with_guaranteed_drop_in_every_playable_category(self):
        url = self.create()
        data = self.client.get(url).json()
        self.assertEqual({key: data[key] for key in self.boss}, self.boss)
        self.assertEqual((data["radius"], data["drop_chance"], data["drop_item_available"]), (3, 100, True))
        armor = ItemTemplate.objects.create(
            name="Доспех", category="ARMOR", armor_part="BODY", defense=5, is_equippable=True, equipment_slot="body",
        )
        spell = ItemTemplate.objects.create(name="Свиток", category="SPELL", damage=2, mana_cost=1)
        for item in (self.weapon, armor, spell, self.shield):
            change = self.client.patch(url, {"drop_item_id": item.pk}, content_type=JSON)
            self.assertEqual(change.status_code, 200, change.content)
            result = change.json()
            self.assertEqual((result["drop_item_name"], result["drop_chance"], result["points"]), (item.name, 100, 8))
        changed = self.client.patch(url, {"radius": 120, "points": 2**31 - 1}, content_type=JSON).json()
        self.assertEqual((changed["radius"], changed["points"]), (120, 2**31 - 1))
        MonsterTemplate.objects.create(name="Сова", intelligence="SMART", health=5, coins=1)
        page = self.client.get(MONSTERS, {"intelligence": "BOSS"}).json()
        self.assertEqual(page["results"], [changed])
        rows = self.client.get(MONSTERS, {"ordering": "intelligence"}).json()["results"]
        self.assertEqual([(r["intelligence"], r["points"]) for r in rows], [("SMART", 0), ("BOSS", 2**31 - 1)])

    def test_picker_excludes_legacy_and_inactive_items_before_pagination(self):
        for category in ("KEY", "OTHER", "ACCESSORY", "CONSUMABLE"):
            ItemTemplate.objects.create(name=category, category=category)
        ItemTemplate.objects.create(name="Снято", category="ARMOR", defense=1, is_active=False)
        page = self.client.get(ITEMS, {"boss_reward": "true", "page_size": 1, "ordering": "-id"}).json()
        self.assertEqual((page["count"], page["results"][0]["id"]), (2, self.weapon.pk))

    def test_existing_boss_keeps_a_legacy_potion_but_cannot_assign_it_again(self):
        potion = ItemTemplate.objects.create(name="Старый настой", category="CONSUMABLE")
        url = self.create()
        boss = MonsterTemplate.objects.get()
        MonsterTemplate.objects.filter(pk=boss.pk).update(drop_item=potion)
        patch = self.client.patch(url, {"name": "Страж", "drop_item_id": potion.pk}, content_type=JSON)
        self.assertEqual(patch.status_code, 200, patch.content)
        self.assertEqual((patch.json()["drop_chance"], patch.json()["drop_item_name"]), (100, potion.name))
        reward = award_victory(victory_id=uuid4(), player_id=self.admin.pk, monster_id=boss.pk)
        self.assertEqual(reward.item_id, potion.pk)
        self.assertEqual(self.client.patch(url, {"drop_item_id": self.shield.pk}, content_type=JSON).status_code, 200)
        self.assertEqual(self.client.patch(url, {"drop_item_id": potion.pk}, content_type=JSON).status_code, 400)

    def test_invalid_or_missing_points_and_unavailable_items_are_rejected(self):
        hidden = ItemTemplate.objects.create(name="Снято", category="ARMOR", defense=1, is_active=False)
        archived = ItemTemplate.objects.create(name="Архив", category="ARMOR", defense=1, is_active=False, is_archived=True)
        legacy = ItemTemplate.objects.create(name="Кольцо", category="ACCESSORY")
        for invalid in (
            {"radius": 0}, {"kind": "MIMIC"}, {"drop_chance": 100}, {"drop_item_id": None},
            {"drop_item_id": hidden.pk}, {"drop_item_id": archived.pk}, {"drop_item_id": legacy.pk},
            *({"points": value} for value in (None, -1, 0, "4", True, 0.1, 2**31)),
        ):
            with self.subTest(invalid=invalid):
                reply = self.client.post(MONSTERS, {**self.boss, **invalid}, content_type=JSON)
                self.assertEqual(reply.status_code, 400, reply.content)
        for field in ("points", "drop_item_id"):
            reply = self.client.post(MONSTERS, {k: v for k, v in self.boss.items() if k != field}, content_type=JSON)
            self.assertEqual(reply.status_code, 400)
            self.assertIn(field, reply.json())
        self.assertEqual(self.client.post(MONSTERS, {**MONSTER, "points": 1}, content_type=JSON).status_code, 400)
        self.assertFalse(MonsterTemplate.objects.exists())

    def test_switching_behavior_revalidates_rewards_and_clears_boss_only_fields(self):
        url = self.create()
        # Нельзя унаследовать щит босса в качестве оружия мимика.
        self.assertEqual(self.client.patch(url, {"kind": "MIMIC"}, content_type=JSON).status_code, 400)
        change = {"kind": "MIMIC", "drop_item_id": self.weapon.pk}
        mimic = self.client.patch(url, change, content_type=JSON).json()
        self.assertEqual((mimic["intelligence"], mimic["points"], mimic["drop_chance"]), ("STATIC", 0, 50))
        boss = {"kind": "MONSTER", "intelligence": "BOSS", "points": 3}
        promoted = self.client.patch(url, boss, content_type=JSON).json()
        self.assertEqual((promoted["radius"], promoted["drop_chance"], promoted["points"]), (3, 100, 3))
        normal = self.client.patch(url, {"intelligence": "SMART"}, content_type=JSON).json()
        self.assertEqual((normal["points"], normal["drop_item_id"], normal["drop_chance"]), (0, None, 0))
        self.assertEqual(self.client.patch(url, boss, content_type=JSON).status_code, 400)

    def test_item_cannot_be_removed_deactivated_or_reclassified_until_boss_changes_drop(self):
        boss_url = self.create()
        url = f"{ITEMS}{self.shield.pk}/"
        for reply in (
            self.client.patch(url, {"is_active": False}, content_type=JSON),
            self.client.patch(url, {"category": "ARMOR"}, content_type=JSON),
            self.client.delete(url), self.client.post(url + "archive/"), self.client.delete(url + "permanent/"),
        ):
            self.assertEqual(reply.status_code, 409, reply.content)
        self.shield.refresh_from_db()
        self.assertEqual((self.shield.category, self.shield.is_active, self.shield.is_archived), ("SHIELD", True, False))
        self.assertEqual(self.client.patch(url, {"name": "Круглый щит"}, content_type=JSON).status_code, 200)
        changed = self.client.patch(boss_url, {"drop_item_id": self.weapon.pk}, content_type=JSON)
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 204)

    def test_database_enforces_boss_points_radius_and_reward(self):
        self.create()
        for change in (
            {"drop_item": None}, {"points": 0}, {"radius": 0}, {"intellect": 9},
            {"intelligence": "MOBILE", "drop_item": None}, {"kind": "MIMIC"},
        ):
            with self.subTest(change=change), self.assertRaises(IntegrityError), transaction.atomic():
                MonsterTemplate.objects.update(**change)

    @patch("catalog.rewards.randbelow")
    def test_reward_snapshot_is_idempotent_and_independent_of_mimic_loot(self, random):
        self.create()
        boss = MonsterTemplate.objects.get()
        request = {"victory_id": uuid4(), "monster_id": boss.pk, "player_id": self.admin.pk}
        result = award_victory(**request, allow_weapon=False)
        self.assertEqual((result.coins, result.points, result.item_id), (8, 8, self.shield.pk))
        boss.points = 99
        boss.drop_item = self.weapon
        boss.save()
        replay = award_victory(**request)
        self.assertEqual((replay.pk, replay.points, replay.item_id), (result.pk, 8, self.shield.pk))
        self.assertEqual(monster_loot(player_id=self.admin.pk).points, 8)
        random.assert_not_called()
