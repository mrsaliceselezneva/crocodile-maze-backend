import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from .tactics import choose, learn, probabilities


class TacticsTests(TestCase):
    def setUp(self):
        self.attacks = [
            SimpleNamespace(effect="DAMAGE", weight=1, speed=1),
            SimpleNamespace(effect="DAMAGE", weight=1, speed=2),
            SimpleNamespace(effect="HEAL", weight=2, speed=1),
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
        learn(self.monster, self.memory, self.player, self.battle, index, benefit)

    @patch("expeditions.tactics.choices", return_value=[2])
    def test_initial_weights_and_empty_list(self, sample):
        self.assertEqual(self.chances(), [25, 25, 50])
        self.assertEqual(choose(self.chances()), 2)
        sample.assert_called_once_with(range(3), weights=[25, 25, 50])
        self.attacks.clear()
        self.assertEqual(self.chances(), [])
        self.assertEqual(choose([]), -1)

    def test_only_smart_non_mimics_learn(self):
        for kind, intelligence in (("MONSTER", "MOBILE"), ("MONSTER", "STATIC"), ("MIMIC", "SMART")):
            self.monster.kind, self.monster.intelligence = kind, intelligence
            self.record(0, 3)
            self.record(2, 0)
            self.assertEqual(self.memory, {})
            self.assertEqual(self.chances(), [25, 25, 50])

    def test_benefit_per_time_and_armor_context_survive_json(self):
        self.record(0, 2)
        self.record(1, 2)
        chances = self.chances()
        self.assertGreater(chances[0], chances[1])
        self.assertGreater(chances[1], 25)
        self.player["defense"] = 2
        self.assertEqual(self.chances(), [25, 25, 50])
        self.record(0, 0)
        self.assertLess(self.chances()[0], 25)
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
