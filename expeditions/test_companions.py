from datetime import UTC, datetime, timedelta
from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import TestCase

from catalog.starter_catalog import ITEMS
from inventory.models import CompanionItem, InventoryItem
from inventory.rules import playable_snapshot
from inventory.services import get_items
from users.testing import bearer_client

from .companions import daily_upkeep
from .game_rules import midnight
from .models import Membership, Progress, StepBalance, StudentStats, StudyGroup
from .stats import stats_state
from .steps import daily_steps
from .test_game import GAMES, assign, path, student

NIGHT = datetime(2027, 1, 19, 20, tzinfo=UTC)
DAY = midnight(NIGHT).date()
YESTERDAY = DAY - timedelta(days=1)


class CompanionTests(TestCase):
    def setUp(self):
        one = StudyGroup.objects.create(name="Первая")
        two = StudyGroup.objects.create(name="Вторая")
        self.a, self.b = assign(one), assign(two)
        self.user = student("student", one, two, steps=6)
        self.api = bearer_client(self.user)
        self.home = Progress.objects.create(assignment=self.a, student=self.user, position=0, visited=[0])
        self.other = Progress.objects.create(assignment=self.b, student=self.user, position=0, visited=[0])
        self.clock = self.enterContext(patch("expeditions.game.current_time", return_value=NIGHT))
        self.enterContext(patch("django.utils.timezone.now", return_value=NIGHT))
        get_items(self.user.pk)
        self.scroll = InventoryItem.objects.create(
            inventory_id=self.user.pk, slot="spell_1", snapshot={**ITEMS["call_ent"], "id": None, "illustration": None},
        )

    def state(self, game=None):
        return self.api.get(path(game or self.a)).json()

    def act(self, action, *, game=None, status=200, **kwargs):
        data = {"action": action, "revision": self.state(game)["revision"], **kwargs}
        response = self.api.post(path(game or self.a) + "action/", data, content_type="application/json")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def give(self, kind, **values):
        Progress.objects.filter(pk=self.home.pk).update(companion=kind, companion_day=YESTERDAY, **values)

    def test_only_one_across_maps_and_no_summon_with_previous_items(self):
        self.act("RAISE", item_id=self.scroll.pk, status=409)
        hero = self.act("SUMMON", item_id=self.scroll.pk)["hero"]
        self.assertEqual((hero["mana"], hero["companion"]["kind"]), (0, "ENT"))
        self.act("SUMMON", game=self.b, item_id=self.scroll.pk, status=409)
        self.act("DISMISS", game=self.b, status=409)
        item = CompanionItem.objects.create(inventory_id=self.user.pk, slot="bag_1", snapshot=ITEMS["hammer"])
        self.assertIsNone(self.act("DISMISS")["hero"]["companion"])
        self.act("SUMMON", game=self.b, item_id=self.scroll.pk, status=409)
        self.assertEqual(self.state(self.b)["hero"]["mana"], 5)
        item.delete()
        self.act("SUMMON", item_id=self.scroll.pk, status=409)  # Не хватает маны на первой карте.
        self.act("SUMMON", game=self.b, item_id=self.scroll.pk)
        self.assertEqual(Progress.objects.filter(companion="ENT").count(), 1)

    def test_daily_ent_charge_once_across_maps_and_missed_nights(self):
        self.give("ENT")
        self.clock.return_value = NIGHT - timedelta(seconds=1)
        self.assertEqual(self.state()["steps"], 6)
        self.clock.return_value = NIGHT
        self.assertEqual(self.api.get(GAMES).json()["steps"], 5)
        self.assertEqual(self.state()["steps"], 5)
        self.assertEqual(self.state(self.b)["steps"], 5)
        self.assertEqual(StepBalance.objects.get(student=self.user).steps, 6)
        daily_upkeep(NIGHT)
        daily_upkeep(NIGHT)
        self.assertEqual(StepBalance.objects.get(student=self.user).steps, 5)
        daily_upkeep(NIGHT + timedelta(days=2))
        self.assertEqual(StepBalance.objects.get(student=self.user).steps, 3)
        daily_upkeep(NIGHT + timedelta(days=10))
        self.assertEqual(StepBalance.objects.get(student=self.user).steps, 0)

    def test_dismiss_from_tent_charges_today_even_before_daily_worker(self):
        StepBalance.objects.filter(student=self.user).update(steps=0)
        StudentStats.objects.create(student=self.user, dexterity=10, dexterity_day=YESTERDAY)
        self.give("ENT", tent_day=YESTERDAY)
        self.assertEqual(self.act("DISMISS")["steps"], 0)
        daily_steps(DAY)
        daily_upkeep(NIGHT)
        self.assertEqual(self.state()["steps"], 0)
        self.assertIsNone(self.state()["hero"]["companion"])
        daily_steps(DAY + timedelta(days=1))
        self.assertEqual(self.state()["steps"], 1)

    def test_no_charge_after_access_lost_or_map_finished(self):
        self.give("ENT")
        Membership.objects.filter(group=self.a.group, student=self.user).delete()
        daily_upkeep(NIGHT)
        self.act("SUMMON", game=self.b, item_id=self.scroll.pk)
        Membership.objects.create(group=self.a.group, student=self.user)
        self.assertIsNone(self.state()["hero"]["companion"])
        Progress.objects.filter(pk=self.other.pk).update(finished_at=NIGHT)
        daily_upkeep(NIGHT + timedelta(days=1))
        self.assertEqual(StepBalance.objects.get(student=self.user).steps, 6)

    def test_skeleton_pays_after_camp_rest_in_stats_reads_and_first_action(self):
        self.give("SKELETON", wounds=4, position=3, camp_day=YESTERDAY)
        self.assertEqual(stats_state(self.user.pk, self.a.pk)["health"], 4)
        self.assertEqual(self.state()["hero"]["health"], 4)
        self.assertEqual(self.act("DISMISS")["hero"]["health"], 4)
        daily_upkeep(NIGHT)
        self.assertEqual(self.state()["hero"]["health"], 4)

    def test_skeleton_daily_floor_and_no_duplicate_tent_rest(self):
        self.give("SKELETON", wounds=3)
        daily_upkeep(NIGHT + timedelta(days=4))
        self.home.refresh_from_db()
        self.assertEqual(self.home.wounds, 4)
        self.give("SKELETON", tent_day=YESTERDAY, mana_spent=4)
        daily_upkeep(NIGHT)
        self.assertEqual((self.state()["hero"]["health"], self.state()["hero"]["mana"]), (4, 5))
        self.assertEqual(self.act("DISMISS")["hero"]["health"], 4)
        self.assertEqual(self.state()["hero"]["health"], 4)

    def test_legacy_raise_and_one_skeleton_migrate(self):
        old = {**ITEMS["raise"], "mana_cost": 1}
        self.assertEqual(playable_snapshot(old)["mana_cost"], 5)
        self.assertEqual(old["mana_cost"], 1)
        Progress.objects.filter(student=self.user).update(skeleton_turns=1)
        Progress.objects.filter(pk=self.home.pk).update(battle={"remaining": 1})
        migration = import_module("expeditions.migrations.0036_companion")
        migration.keep_skeletons(apps, connection.schema_editor())
        self.home.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual((self.home.companion, self.home.battle["companion_remaining"]), ("SKELETON", 2))
        self.assertEqual((self.home.skeleton_turns, self.other.skeleton_turns, self.other.companion), (0, 0, ""))

    def test_banshee_only_on_victory_spot_and_her_price_increases(self):
        self.scroll.snapshot.update(ITEMS["call_banshee"])
        self.scroll.save()
        self.act("SUMMON", item_id=self.scroll.pk, status=409)
        Progress.objects.filter(pk=self.home.pk).update(after_victory=True)
        hero = self.act("SUMMON", item_id=self.scroll.pk)["hero"]
        self.assertEqual((hero["companion"]["daily_cost"], hero["mana"]), (1, 0))
        self.assertFalse(self.state()["after_victory"])
        Progress.objects.filter(pk=self.home.pk).update(banshee_saves=2)
        daily_upkeep(NIGHT + timedelta(days=1))
        daily_upkeep(NIGHT + timedelta(days=1))
        self.home.refresh_from_db()
        self.assertEqual(self.home.wounds, 3)
        self.assertEqual(self.state()["hero"]["companion"]["daily_cost"], 3)
        self.act("DISMISS")
        self.home.refresh_from_db()
        self.assertEqual(self.home.banshee_saves, 0)

    def test_victory_window_expires_on_movement(self):
        Progress.objects.filter(pk=self.home.pk).update(after_victory=True)
        response = self.api.post(path(self.a) + "move/", {"revision": 0, "direction": "UP"},
                                 content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["after_victory"])

    def test_forged_consumes_mana_once_after_rest_and_never_owes_mana(self):
        self.give("FORGED", forged_attack=3, forged_defense=4, tent_day=YESTERDAY, mana_spent=5)
        self.assertEqual(stats_state(self.user.pk, self.a.pk)["mana"], 4)
        daily_upkeep(NIGHT)
        self.assertEqual(self.state()["hero"]["mana"], 4)
        daily_upkeep(NIGHT)
        self.assertEqual(self.state()["hero"]["mana"], 4)
        Progress.objects.filter(pk=self.home.pk).update(tent_day=None, tent_rest_day=None)
        daily_upkeep(NIGHT + timedelta(days=12))
        self.home.refresh_from_db()
        self.assertEqual(self.home.mana_spent, 5)
