import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from .tactics import choose, learn, probabilities


class TacticsTests(TestCase):
    def setUp(self):
        self.attacks = [
            SimpleNamespace(effect="DAMAGE", speed=1),
            SimpleNamespace(effect="DAMAGE", speed=2),
            SimpleNamespace(effect="HEAL", speed=1),
        ]
        self.monster = SimpleNamespace(
            intelligence="SMART", kind="MONSTER", health=10,
            attacks=SimpleNamespace(all=lambda: self.attacks),
        )
        self.memory = {}
        self.player = {"defense": 0}
        self.battle = {"health": 10}

    def chances(self):
        return probabilities(self.monster, self.memory, self.player, self.battle)

    def record(self, index, benefit):
        learn(self.monster, self.memory, self.player, index, benefit)

    @patch("expeditions.tactics.choices", return_value=[2])
    def test_initial_weights_and_empty_list(self, sample):
        self.assertEqual(self.chances(), [100 / 3] * 3)
        self.assertEqual(choose(self.chances()), 2)
        sample.assert_called_once_with(range(3), weights=[100 / 3] * 3)
        self.attacks.clear()
        self.assertEqual(self.chances(), [])
        self.assertEqual(choose([]), -1)

    def test_only_quick_actions_fit_remaining_point(self):
        self.assertEqual(probabilities(self.monster, {}, self.player, self.battle, 1), [50, 0, 50])
        self.assertEqual(choose([0, 0, 0]), -1)

    def test_only_smart_non_mimics_learn(self):
        for kind, intelligence in (("MONSTER", "MOBILE"), ("MONSTER", "STATIC"), ("MIMIC", "SMART")):
            self.monster.kind, self.monster.intelligence = kind, intelligence
            self.record(0, 3)
            self.record(2, 0)
            self.assertEqual(self.memory, {})
            self.assertEqual(self.chances(), [100 / 3] * 3)
            used = {"uses": {"0": 1}}
            self.assertEqual(probabilities(self.monster, {}, self.player, used), [20, 40, 40])

    def test_benefit_per_time_and_armor_context_survive_json(self):
        self.record(0, 2)
        self.record(1, 2)
        chances = self.chances()
        self.assertGreater(chances[0], chances[1])
        self.assertGreater(chances[1], 100 / 3)
        self.player["defense"] = 2
        self.assertEqual(self.chances(), [100 / 3] * 3)
        self.record(0, 0)
        self.assertLess(self.chances()[0], 100 / 3)
        self.memory = json.loads(json.dumps(self.memory))
        self.player["defense"] = 0
        self.assertEqual(self.chances(), chances)

    def test_heal_is_situational_and_alternatives_stay_possible(self):
        self.battle["health"] = 6
        for _ in range(100):
            self.record(2, 4)
            self.record(1, 0)
        chances = self.chances()
        self.assertGreater(chances[2], 50)
        self.assertGreater(min(chances), 0)
        self.assertAlmostEqual(sum(chances), 100)
        self.battle["health"] = 10
        full = self.chances()
        self.assertLess(full[2], 50)
        self.record(1, 4)
        self.assertGreater(self.chances()[1], full[1])
