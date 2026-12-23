from unittest.mock import patch
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.test import TestCase

from users.models import Role, User

from .models import ItemTemplate, MonsterReward, MonsterRewardShare, MonsterTemplate
from .pricing import safe_chest_odds
from .rewards import MonsterLoot, award_victory, monster_loot


class MonsterRewardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role = Role.objects.get(code="STUDENT")
        cls.player = User.objects.create_user(username="hunter", role=role)
        cls.other = User.objects.create_user(username="scout", role=role)
        cls.monster = MonsterTemplate.objects.create(name="Страж", health=8, coins=15)
        cls.item = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", damage=13, is_equippable=True, equipment_slot="hands",
        )
        cls.mimic = MonsterTemplate.objects.create(
            name="Мимик", health=4, coins=7, kind="MIMIC", drop_item=cls.item
        )

    def test_safe_chest_odds_follow_weapon_price_in_hundredths_of_a_percent(self):
        item = self.item
        item.damage = 1
        for rarity, odds in [("COMMON", 500), ("UNCOMMON", 250), ("RARE", 166), ("EPIC", 125), ("LEGENDARY", 100)]:
            item.rarity = rarity
            self.assertEqual(safe_chest_odds(item), odds)
        item.damage = 6
        self.assertEqual(safe_chest_odds(item), 80)
        item.is_active = False
        self.assertEqual(safe_chest_odds(item), 0)
        self.assertEqual(safe_chest_odds(None), 0)

    def setUp(self):
        self.victory = {
            "victory_id": uuid4(), "player_id": self.player.pk, "monster_id": self.mimic.pk,
        }

    @patch("catalog.rewards.randbelow")
    def test_coins_for_every_monster_and_one_item_per_success(self, roll):
        roll.side_effect = [24, 25, 99]
        ordinary = award_victory(
            victory_id=uuid4(), player_id=self.player.pk, monster_id=self.monster.pk
        )
        self.assertEqual((ordinary.coins, ordinary.item_id), (15, None))
        winner = award_victory(**self.victory)
        self.assertEqual((winner.coins, winner.item_id), (7, self.item.pk))
        miss = award_victory(**{**self.victory, "victory_id": uuid4()})
        self.assertEqual((miss.coins, miss.item_id), (7, None))
        self.assertEqual(award_victory(**{**self.victory, "victory_id": miss.pk}), miss)
        ItemTemplate.objects.filter(pk=self.item.pk).update(damage=1)
        guaranteed = award_victory(**{**self.victory, "victory_id": uuid4()})
        self.assertEqual(guaranteed.item_id, self.item.pk)
        self.assertEqual(roll.call_count, 3)
        roll.assert_called_with(100)
        self.assertEqual(monster_loot(player_id=self.player.pk), MonsterLoot(36, {self.item.pk: 2}))
        self.assertEqual(monster_loot(player_id=self.other.pk), MonsterLoot(0, {}))

    @patch("catalog.rewards.randbelow", return_value=0)
    def test_retry_after_catalog_changes_preserves_history_and_never_rerolls(self, roll):
        reward = award_victory(**self.victory)
        item_id = self.item.pk
        self.mimic.delete()
        self.item.delete()
        same = award_victory(**self.victory)
        self.assertEqual(same.pk, reward.pk)
        self.assertEqual((same.monster_name, same.item_id, same.item_name), ("Мимик", item_id, "Меч"))
        self.assertEqual(monster_loot(player_id=self.player.pk), MonsterLoot(7, {item_id: 1}))
        roll.assert_called_once_with(100)
        for change in ({"player_id": self.other.pk}, {"monster_id": self.monster.pk}):
            with self.assertRaises(ValueError):
                award_victory(**{**self.victory, **change})
        self.assertEqual(MonsterReward.objects.count(), 1)

    @patch("catalog.rewards.randbelow")
    def test_looted_mimic_still_awards_coins_and_retry_will_not_roll(self, roll):
        reward = award_victory(**self.victory, allow_weapon=False)
        self.assertEqual((reward.coins, reward.item_id), (7, None))
        self.assertEqual(award_victory(**self.victory), reward)
        roll.assert_not_called()

    @patch("catalog.rewards.randbelow")
    def test_unavailable_item_does_not_cancel_coins(self, roll):
        ItemTemplate.objects.filter(pk=self.item.pk).update(is_active=False, is_archived=True)
        reward = award_victory(**self.victory)
        self.assertEqual((reward.coins, reward.item_id), (7, None))
        roll.assert_not_called()

    @patch("catalog.rewards.randbelow")
    def test_legacy_non_weapon_does_not_drop_even_with_high_legacy_chance(self, roll):
        item = ItemTemplate.objects.create(name="Зелье", category="CONSUMABLE")
        MonsterTemplate.objects.filter(pk=self.mimic.pk).update(drop_item=item, legacy_drop_chance=100)
        reward = award_victory(**self.victory)
        self.assertEqual((reward.coins, reward.item_id), (7, None))
        roll.assert_not_called()

    def test_no_rewards_for_rolled_back_victories_or_inactive_monsters(self):
        with transaction.atomic():
            award_victory(**self.victory)
            transaction.set_rollback(True)
        MonsterTemplate.objects.filter(pk=self.mimic.pk).update(is_active=False)
        with self.assertRaises(MonsterTemplate.DoesNotExist):
            award_victory(**self.victory)
        self.assertFalse(MonsterReward.objects.exists())

    @patch("catalog.rewards.randbelow", return_value=0)
    def test_loot_combines_solo_and_shared_victories_without_counting_a_partner_item(self, roll):
        award_victory(**self.victory)
        for owner in (self.player, self.other):
            shared = award_victory(victory_id=uuid4(), player_id=owner.pk, monster_id=self.mimic.pk)
            shared.shares.create(player=self.player, coins=4, points=0)
            shared.shares.create(player=self.other, coins=3, points=0)
        self.assertEqual(MonsterReward.objects.count(), 3)
        self.assertEqual(roll.call_count, 3)
        item_id = self.item.pk
        self.mimic.delete()
        self.item.delete()
        self.assertEqual(monster_loot(player_id=self.player.pk), MonsterLoot(15, {item_id: 2}))
        self.assertEqual(monster_loot(player_id=self.other.pk), MonsterLoot(6, {item_id: 1}))
        with self.assertRaises(IntegrityError), transaction.atomic():
            MonsterRewardShare.objects.create(reward=shared, player=self.other, coins=1, points=0)
