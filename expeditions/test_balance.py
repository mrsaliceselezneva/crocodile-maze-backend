import json
import random
from copy import deepcopy
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from catalog.models import MonsterAttack, MonsterTemplate
from catalog.starter_catalog import build_items, build_monsters
from inventory.rules import footprint
from inventory.starter import STARTER

from . import combat, dice, tactics
from .balance import PROFILES, ROUND_LIMIT, simulate


def enemy(*, boss=False, health=2):
    monster = MonsterTemplate(
        pk=1, name="Страж", health=health, intelligence="BOSS" if boss else "SMART",
        points=int(boss), coins=1,
    )
    monster._prefetched_objects_cache = {"attacks": [
        MonsterAttack(pk=1, effect="DAMAGE", value=3, speed=2),
    ]}
    return monster


def fixed_face(face):
    rng = random.Random()
    rng.randint = lambda low, high: face
    return patch("expeditions.balance.Random", return_value=rng)


class BalanceTests(SimpleTestCase):
    """SimpleTestCase также ловит незапланированные запросы к базе."""

    def test_seed_repeats_results_and_leaves_combat_and_global_random_untouched(self):
        state = random.getstate()
        original = (combat.get_items, combat._victory, dice.randint, tactics.choices, combat.randrange)
        options = dict(monster_first=False, use_potion=True, runs=50, seed=13)
        first = simulate(enemy(health=5), PROFILES[0], [], **options)
        self.assertEqual(first, simulate(enemy(health=5), PROFILES[0], [], **options))
        self.assertEqual(random.getstate(), state)
        self.assertEqual(original, (combat.get_items, combat._victory, dice.randint, tactics.choices, combat.randrange))
        self.assertGreater(first.potions_used, 0)
        self.assertEqual(first.wins + first.deaths + first.timeouts, 50)

    def test_first_attack_and_real_boss_budget(self):
        options = dict(use_potion=False, runs=3, seed=1)
        with fixed_face(15):
            ordinary = simulate(enemy(), PROFILES[0], [], monster_first=True, **options)
            caught = simulate(enemy(boss=True), PROFILES[0], [], monster_first=True, **options)
            ready = simulate(enemy(boss=True), PROFILES[0], [], monster_first=False, **options)
        self.assertEqual((ordinary.wins, ordinary.median_hp_on_win), (3, 2))
        self.assertEqual((caught.deaths, caught.median_rounds), (3, 1))
        self.assertEqual((ready.wins, ready.median_hp_on_win), (3, 5))

    def test_every_duel_has_a_fresh_single_potion_and_a_hard_limit(self):
        options = dict(monster_first=True, runs=4, seed=3)
        with fixed_face(15):
            healed = simulate(enemy(health=10), PROFILES[0], [], use_potion=True, **options)
            attacks = simulate(enemy(health=10), PROFILES[0], [], use_potion=False, **options)
        self.assertEqual((healed.potions_used, attacks.potions_used), (4, 0))
        with fixed_face(1):
            misses = simulate(enemy(), PROFILES[0], [], use_potion=True, **options)
        self.assertEqual((misses.wins, misses.deaths, misses.timeouts), (0, 0, 4))
        self.assertEqual((misses.median_rounds, misses.long_pct), (ROUND_LIMIT, 100))

    def test_real_armor_changes_both_max_health_and_incoming_damage(self):
        # Бросок 10 + 1 наносит 3 урона новичку и 1 урона героям в броне.
        # Кираса ветерана добавляет 1 HP к базовым девяти.
        with fixed_face(10):
            scores = [
                simulate(enemy(health=1), p, build_items(), monster_first=True, use_potion=False, runs=1, seed=42)
                for p in PROFILES
            ]
        self.assertEqual([score.median_hp_on_win for score in scores], [2, 6, 9])

    def test_only_training_fights_share_the_learning_history(self):
        begin = combat.engage
        memories = []

        def capture(progress, monster, home, **options):
            memories.append(combat._memory(monster, progress).copy())
            return begin(progress, monster, home, **options)

        with fixed_face(15), patch.object(combat, "engage", capture):
            monster = enemy(health=8)
            for training in (3, 0):
                simulate(
                    monster, PROFILES[0], [], monster_first=True, use_potion=False,
                    runs=4, seed=3, learned_after=training,
                )
        self.assertEqual(memories[0], {})
        self.assertTrue(memories[1])
        self.assertNotEqual(memories[1], memories[2])
        self.assertNotEqual(memories[2], memories[3])
        self.assertEqual(memories[3:7], [memories[3]] * 4)
        self.assertEqual(memories[7:], [{}] * 4)

    def test_related_objects_and_starter_are_not_modified_by_training_or_play(self):
        boss = next(m for m in build_monsters() if m.is_boss)
        items = build_items()
        templates = [*items, boss.drop_item]

        def snapshot():
            rows = [boss, *boss.attacks.all(), *templates, *(e for item in templates for e in item.effects.all())]
            return deepcopy((STARTER, [{k: v for k, v in vars(row).items() if not k.startswith("_")} for row in rows]))

        before = snapshot()
        options = dict(monster_first=True, use_potion=True, runs=8, seed=5, learned_after=4)
        first = simulate(boss, PROFILES[-1], items, **options)
        self.assertEqual(snapshot(), before)
        self.assertEqual(simulate(boss, PROFILES[-1], items, **options), first)

    def test_all_catalog_matchups_and_filters_without_database(self):
        for profile in PROFILES:
            cells = [slot for item in profile.inventory(build_items()) for slot in footprint(item, item.slot)]
            self.assertEqual(len(cells), len(set(cells)))
        output = StringIO()
        call_command("check_balance", "--runs=2", "--seed=50", "--json", stdout=output)
        data = json.loads(output.getvalue())
        rows = data["results"]
        self.assertEqual(data["learned_after"], 0)
        self.assertEqual((data["seed"], data["runs"], len(rows)), (50, 2, len(build_monsters()) * 3 * 2 * 3))
        self.assertEqual(len({r["monster"] for r in rows if r["intelligence"] == "BOSS"}), 3)
        self.assertEqual({r["initiative"] for r in rows}, {"hero", "monster"})
        self.assertEqual({r["tactic"] for r in rows}, {"attack", "potion", "magic"})
        output = StringIO()
        call_command(
            "check_balance", "--runs=2", "--seed=50", "--json", "--hero=novice",
            "--initiative=hero", "--tactic=attack", "--monster", rows[0]["monster"].upper(), "--learned-after=3",
            stdout=output,
        )
        filtered = json.loads(output.getvalue())
        self.assertEqual(filtered["learned_after"], 3)
        self.assertEqual(filtered["results"][0], rows[0])  # Статичный монстр не обучается.

    def test_invalid_requests(self):
        for arg in ("--runs=0", "--monster=нет такого противника", "--learned-after=-1"):
            with self.subTest(arg=arg), self.assertRaises(CommandError):
                call_command("check_balance", arg)
