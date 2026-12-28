import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from io import StringIO
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections, transaction
from django.test import TestCase

from catalog.models import MonsterReward, MonsterTemplate
from catalog.rewards import monster_loot
from inventory.models import InventoryItem
from inventory.services import get_items
from inventory.starter import MANA_POTION, item
from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .combat import record_victory
from .management.commands.pilot_balance import report
from .models import Assignment, PilotMetric, Progress, StudyGroup
from .pilot import PilotCounters
from .test_action_integrity import act, arena
from .test_game import assign, move, path, student
from .test_patrol import board, instance


MIDNIGHT = datetime(2027, 1, 19, 20, tzinfo=UTC)
DAY = date(2027, 1, 20)


class PilotBalanceTests(TestCase):
    def setUp(self):
        self.group = StudyGroup.objects.create(name="Секретная группа")
        self.player = student("private_handle", self.group, steps=20)
        self.client = bearer_client(self.player)
        self.bow = get_items(self.player.pk)[0]
        self.enterContext(patch("expeditions.dice.randint", return_value=15))

    def test_victory_from_existing_reward_with_no_duplicate_access_or_failed_commands(self):
        game = arena(self.group)
        self.assertEqual(move(self.client, game).status_code, 200)
        self.assertFalse(PilotMetric.objects.exists())
        invalid = act(self.client, game, revision=1, action="CAST", item_id=self.bow.pk)
        self.assertEqual(invalid.status_code, 409)
        self.assertFalse(PilotMetric.objects.exists())
        attack = dict(revision=1, action="ATTACK", item_id=self.bow.pk)
        self.assertEqual(act(self.client, game, **attack).json()["event"], "VICTORY")
        self.assertEqual(act(self.client, game, **attack).status_code, 409)
        self.assertEqual(self.client.get(path(game)).status_code, 200)
        row = PilotMetric.objects.get()
        self.assertEqual((row.event, row.template_id, row.variant, row.total), ("ATTACK", 0, "BOW", 1))
        self.assertEqual(MonsterReward.objects.count(), 1)
        data = report(row.day, row.day)
        self.assertEqual((data["totals"]["wins"], data["totals"]["win_pct"]), (1, 100))

    def test_private_victory_keeps_personal_reward_but_never_enters_pilot_report(self):
        public = arena(self.group)
        monster = MonsterTemplate.objects.get()
        teacher = User.objects.create_user(username="teacher", role=Role.objects.get(code="TEACHER"))
        personal = Assignment.objects.create(private_owner=teacher, maze=public.maze, maze_code=public.maze_code)
        for game, player in ((personal, teacher), (public, self.player)):
            run = Progress(assignment=game, student=player, position=3, battle={"home": 3})
            record_victory(run, monster)
        MonsterReward.objects.update(created_at=MIDNIGHT)
        self.assertEqual(monster_loot(player_id=teacher.pk).coins, monster.coins)
        self.assertEqual(report(DAY, DAY)["totals"]["wins"], 1)
        # Источник обеих побед сохраняется независимо от последующих изменений аккаунтов.
        teacher.role = self.player.role
        teacher.save(update_fields=["role"])
        self.assertEqual(report(DAY, DAY)["totals"]["wins"], 1)
        teacher.delete()
        self.assertEqual(MonsterReward.objects.count(), 2)
        self.assertEqual(report(DAY, DAY)["totals"]["wins"], 1)

    def test_failed_escape_and_death_are_one_outcome_and_respawn_is_not_another(self):
        game = arena(self.group)
        monster = MonsterTemplate.objects.get()
        monster.attacks.create(effect="DAMAGE", value=20, speed=2)
        self.assertEqual(move(self.client, game).status_code, 200)
        with patch("expeditions.combat.randrange", return_value=0):
            self.assertEqual(act(self.client, game, revision=1, action="FLEE").json()["position"], 0)
        self.assertEqual(move(self.client, game, "UP", 2).status_code, 200)
        with patch("expeditions.combat.randrange", return_value=99):
            self.assertEqual(act(self.client, game, revision=3, action="FLEE").json()["event"], "DEATH")
        self.assertEqual(act(self.client, game, revision=4, action="RESPAWN").status_code, 200)
        day = PilotMetric.objects.first().day
        outcome = report(day, day)["monsters"][0]
        self.assertEqual(outcome, {
            "monster_id": monster.pk, "wins": 0, "deaths": 1, "escapes": 1, "failed_escapes": 1,
            "escape_attempts": 2, "finished": 2, "win_pct": 0.0,
        })

    def test_lethal_ambush_before_first_action(self):
        monster = MonsterTemplate.objects.create(name="Призрак", intelligence="SMART", health=9, coins=5, radius=3)
        monster.attacks.create(effect="DAMAGE", value=20, speed=2)
        game = assign(self.group, board(4, [instance(2, monster)]))
        self.assertEqual(move(self.client, game, "RIGHT").json()["event"], "DEATH")
        loss = PilotMetric.objects.get()
        self.assertEqual((loss.event, loss.template_id, loss.total), ("DEATH", monster.pk, 1))

    def test_spell_and_consumed_item_use_only_template_and_allowlisted_codes(self):
        game = arena(self.group)
        scroll = item("private_art", "private_name", "private_notes", "SPELL", "QUICK",
                      damage=0, magic_effect="LUCK", mana_cost=1)
        spell = InventoryItem.objects.create(inventory_id=self.player.pk, slot="spell_1", snapshot={**scroll, "id": 7001})
        potion = InventoryItem.objects.create(inventory_id=self.player.pk, slot="bag_1", snapshot=MANA_POTION)
        move(self.client, game)
        self.assertEqual(act(self.client, game, revision=1, action="CAST", item_id=spell.pk).status_code, 200)
        self.assertEqual(act(self.client, game, revision=2, action="USE", item_id=potion.pk).status_code, 200)
        self.assertFalse(InventoryItem.objects.filter(pk=potion.pk).exists())
        output = StringIO()
        call_command("pilot_balance", "--json", stdout=output)
        data = json.loads(output.getvalue())
        self.assertEqual(data["items"], [
            {"event": "CAST", "template_id": 7001, "variant": "LUCK", "uses": 1},
            {"event": "USE", "template_id": 0, "variant": "MANA_SMALL", "uses": 1},
        ])
        self.assertIsNone(data["totals"]["win_pct"])
        self.assertNotIn("private_", output.getvalue())
        self.assertNotIn(self.group.name, output.getvalue())

    def test_single_write_rolls_back_with_game_and_day_boundaries_match_existing_rewards(self):
        stats = PilotCounters()
        stats.result("FAILED_ESCAPE", 123)
        stats.result("DEATH", 123)
        with transaction.atomic():
            with self.assertNumQueries(1):
                stats.save(MIDNIGHT)
            transaction.set_rollback(True)
        self.assertFalse(PilotMetric.objects.exists())
        stats.save(MIDNIGHT)
        for moment in (MIDNIGHT, MIDNIGHT.replace(hour=19), MIDNIGHT.replace(day=20)):
            row = MonsterReward.objects.create(
                player=self.player, victory_id=uuid4(), monster_id=123, monster_name="private_monster", coins=1,
            )
            MonsterReward.objects.filter(pk=row.pk).update(created_at=moment)
        with self.assertNumQueries(2):
            data = report(DAY, DAY)
        self.assertEqual((data["totals"]["wins"], data["totals"]["win_pct"]), (1, 50.0))
        output = StringIO()
        call_command("pilot_balance", "--end", DAY.isoformat(), stdout=output)
        self.assertIn("123\t2\t1\t1\t0\t1\t50.0", output.getvalue())
        self.assertNotIn("private_", output.getvalue())
        for start in ("bad", "2027-01-21"):
            with self.assertRaises(CommandError):
                call_command("pilot_balance", "--start", start, "--end", DAY.isoformat(), stdout=StringIO())


class ConcurrentPilotTests(RoleTransactionTestCase):
    def test_simultaneous_events_increment_the_same_counter(self):
        barrier = Barrier(2, timeout=10)

        def defeat():
            try:
                counters = PilotCounters()
                counters.result("DEATH", 1)
                barrier.wait()
                counters.save(MIDNIGHT)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(defeat) for _ in range(2)]
            for task in tasks:
                task.result()
        self.assertEqual(PilotMetric.objects.get().total, 2)
