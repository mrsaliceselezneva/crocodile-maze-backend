from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.utils.timezone import now

from catalog.models import ItemTemplate, MonsterReward
from catalog.starter_catalog import build_items
from core.management_api import StateConflict
from expeditions.models import Progress, StudyGroup
from expeditions.test_game import assign, student
from users.testing import bearer_client

from .models import SPELLBOOK
from .rules import footprint, playable_snapshot
from .services import get_inventory
from .starter import POTION, item
from .tests import INVENTORY, JSON, MOVE
from .trade import loot_offer, merchant, receive_reward, resolve_loot, trade, wallet


class SpellBookTests(TestCase):
    def setUp(self):
        group = StudyGroup.objects.create(name="Волшебники")
        player = student("student", group)
        self.owner = player.pk
        self.client = bearer_client(player)
        self.progress = Progress.objects.create(student=player, assignment=assign(group), position=2)
        self.inventory, self.starter = get_inventory(self.owner)
        self.spell = ItemTemplate.objects.create(
            name="Молния", category="SPELL", damage=4, mana_cost=2, magic_effect="THUNDER", size="LARGE",
        )

    def add_spell(self, slot):
        snapshot = item(None, "Искра", "", "SPELL", "QUICK", damage=1, mana_cost=1)
        return self.inventory.items.create(slot=slot, snapshot=snapshot)

    def reward(self):
        reward = MonsterReward.objects.create(
            player_id=self.owner, victory_id=uuid4(), monster_id=1, monster_name="Феникс",
            coins=5, points=2, item_id=self.spell.pk, item_name=self.spell.name,
        )
        return receive_reward(self.owner, reward, progress=self.progress)

    def move(self, entry, slot, status):
        reply = self.client.post(MOVE, {"id": entry.pk, "slot": slot}, content_type=JSON)
        self.assertEqual(reply.status_code, status, reply.content)

    def test_book_is_initially_empty_and_cannot_hold_equipment_or_potions(self):
        items = self.client.get(INVENTORY).json()["items"]
        self.assertTrue(all(entry["slot"] not in SPELLBOOK for entry in items))
        for entry in self.starter:
            self.move(entry, "spell_1", 409)
        small = self.add_spell("spell_1")
        self.reward()
        large = self.inventory.items.get(slot="spell_2")
        self.assertEqual(footprint(large, large.slot), ("spell_2", "spell_3"))
        self.assertEqual(large.snapshot["allowed_stats"], ["intellect"])
        self.assertFalse(large.snapshot["fits_in_pocket"])
        entries = self.client.get(INVENTORY).json()["items"]
        for entry in entries:
            for dest in entry["destinations"]:
                self.assertEqual(entry["item"]["category"] == "SPELL", dest in SPELLBOOK)
        for slot in ("bag_1", "pocket_1", "right_hand", "armor_1"):
            self.move(small, slot, 409)
        self.move(large, "spell_4", 409)
        self.move(large, "spell_3", 200)
        other = self.add_spell("spell_2")
        self.move(large, "spell_1", 200)
        for entry, slot in ((large, "spell_1"), (small, "spell_3"), (other, "spell_4")):
            entry.refresh_from_db()
            self.assertEqual(entry.slot, slot)
        self.assertFalse(self.inventory.pending.exists())

    def test_missing_adjacent_pages_does_not_spend_coins_or_stock(self):
        self.inventory.coins = 20
        self.inventory.save(update_fields=["coins"])
        self.add_spell("spell_2")
        small = self.add_spell("spell_4")
        moment = now()
        shelf = merchant(self.progress, moment)
        with self.assertRaisesMessage(StateConflict, "книге заклинаний"):
            trade(self.progress, "BUY", self.spell.pk, moment)
        self.assertEqual(merchant(self.progress, moment), shelf)
        self.assertEqual(wallet(self.owner), {"coins": 20})
        self.move(small, "spell_1", 200)
        trade(self.progress, "BUY", self.spell.pk, moment)
        entry = self.inventory.items.get(slot="spell_3")
        self.assertEqual((entry.snapshot["mana_cost"], entry.snapshot["magic_effect"]), (2, "THUNDER"))
        self.assertEqual(wallet(self.owner), {"coins": 12})
        self.assertFalse(self.inventory.items.filter(slot__startswith="bag_").exists())

    def test_guidance_is_rare_and_can_be_bought_after_shop_refresh(self):
        moment = now()
        old = merchant(self.progress, moment)
        spells = [item for item in build_items() if item.category == "SPELL"]
        for item in spells:
            item.pk = None
        ItemTemplate.objects.bulk_create(spells)
        star = next(item for item in spells if item.magic_effect == "GUIDANCE")
        self.assertEqual(merchant(self.progress, moment), old)
        self.spell.delete()
        refresh = old["resets_at"]
        with patch("inventory.trade.choices", return_value=[star.pk]) as draw:
            shelf = merchant(self.progress, refresh)
        ids, weights = draw.call_args.args[0], draw.call_args.kwargs["weights"]
        weight = weights[ids.index(star.pk)]
        self.assertAlmostEqual(weight, 1 / 150)
        self.assertLess(weight / sum(weights), 0.005)
        offer = next(row for row in shelf["buy"] if row["id"] == star.pk)
        self.assertEqual((offer["price"], offer["remaining"]), (150, 1))
        self.inventory.coins = 149
        self.inventory.save(update_fields=["coins"])
        with self.assertRaisesMessage(StateConflict, "Не хватает монет"):
            trade(self.progress, "BUY", star.pk, refresh)
        self.assertEqual(merchant(self.progress, refresh), shelf)
        self.inventory.coins = 150
        self.inventory.save(update_fields=["coins"])
        trade(self.progress, "BUY", star.pk, refresh)
        self.assertEqual(wallet(self.owner), {"coins": 0})
        entry = self.inventory.items.get(slot="spell_1")
        self.assertEqual(entry.snapshot["magic_effect"], "GUIDANCE")
        self.assertEqual(footprint(entry, entry.slot), ("spell_1", "spell_2"))

    def test_full_book_freezes_spell_and_requires_discarding_adjacent_scrolls(self):
        ids = [self.add_spell(slot).pk for slot in SPELLBOOK]
        self.reward()
        pending = self.inventory.pending.get()
        self.spell.delete()
        offer = loot_offer(pending)
        self.assertEqual((offer["category"], offer["mana_cost"], offer["magic_effect"]), ("SPELL", 2, "THUNDER"))
        self.assertEqual(wallet(self.owner), {"coins": 5})
        for discard in ([], ids[:1], ids[::2], [ids[0], self.starter[1].pk]):
            with self.assertRaises(StateConflict):
                resolve_loot(self.owner, pending, "TAKE", discard)
            self.assertEqual(self.inventory.items.count(), 7)
            self.assertTrue(self.inventory.pending.exists())
        resolve_loot(self.owner, pending, "TAKE", ids[1:3])
        entry = self.inventory.items.get(slot="spell_2")
        self.assertEqual(entry.snapshot["magic_effect"], "THUNDER")
        self.assertFalse(self.inventory.pending.exists())
        self.assertEqual(self.inventory.items.count(), 6)
        self.assertEqual(wallet(self.owner), {"coins": 5})

    def test_old_snapshots_do_not_gain_magic_or_mutate(self):
        legacy = {key: value for key, value in POTION.items() if key not in ("mana_cost", "magic_effect")}
        legacy["action_type"] = "FULL"
        self.assertEqual(playable_snapshot(legacy), POTION)
        self.assertNotIn("mana_cost", legacy)
