from unittest.mock import patch

from django.test import TestCase
from django.utils.timezone import now

from catalog.models import MonsterTemplate
from inventory.models import InventoryItem
from inventory.services import get_items
from inventory.starter import BOW, DAGGER, LARGE_POTION
from users.testing import bearer_client

from .maneuvers import load, options
from .models import Progress, StudyGroup
from .patrol import Passages, advance, footprints, mark_victory
from .test_action_integrity import act
from .test_game import assign, move, path, student
from .test_patrol import board, instance


class TracksTests(TestCase):
    def setUp(self):
        self.group = StudyGroup.objects.create(name="Лес")
        self.user = student("explorer", self.group, steps=20)
        self.client = bearer_client(self.user)
        self.wolf = MonsterTemplate.objects.create(name="Волк", health=9, coins=1, intelligence="MOBILE", radius=4)
        self.wolf.attacks.create(effect="DAMAGE", value=8, speed=2)
        self.game = assign(self.group, board(6, [instance(1, self.wolf)]))

    def test_trail_records_real_steps_and_disappears_after_victory(self):
        maze = self.game.maze
        scout = Progress(assignment=self.game, student=self.user, position=0)
        with patch("expeditions.patrol.choice", side_effect=[2, 3, 4]):
            advance(maze, scout)
            self.assertEqual(footprints(self.game, 1), [{"direction": "RIGHT", "age": 1}])
            advance(maze, scout, fights={2})
            self.assertEqual(footprints(self.game, 1), [{"direction": "RIGHT", "age": 1}])
            advance(maze, scout)
            advance(maze, scout)
        self.assertEqual(footprints(self.game, 1), [])
        self.assertEqual(footprints(self.game, 2), [{"direction": "RIGHT", "age": 2}])
        self.assertEqual(footprints(self.game, 3), [{"direction": "RIGHT", "age": 1}])
        self.assertEqual(footprints(self.game, 4), [])
        mark_victory(self.game, 1, now())
        self.assertEqual(footprints(self.game, 3), [])

    def test_closed_passages_block_patrols_and_tracks_are_local(self):
        maze = self.game.maze
        maze.doors_enabled = True
        maze.doors = [{"a": 1, "b": 2, "key": 6, "symbol": "SUN"}]
        self.assertNotIn(2, Passages(maze, set()).neighbors(1))
        self.assertNotIn(1, Passages(maze, set()).neighbors(2))
        self.game.patrols = {"1": {"at": 3, "seen": {}, "tracks": [[1, 2], [2, 3]]}}
        self.game.save()
        self.assertEqual(self.client.get(path(self.game)).json()["tracks"], [])
        scout = Progress.objects.create(assignment=self.game, student=self.user, position=2, visited=[0, 1, 2])
        data = self.client.get(path(self.game)).json()
        self.assertEqual(data["tracks"], [{"direction": "RIGHT", "age": 1}])
        self.assertNotIn("patrols", data)
        self.assertEqual(scout.position, 2)

    @patch("expeditions.dice.randint", return_value=15)
    def test_skeleton_stays_for_group_after_respawn_without_personal_data(self, die):
        self.assertFalse(move(self.client, self.game, "RIGHT").json()["fallen"])
        death = act(self.client, self.game, revision=1, action="END_TURN").json()
        self.assertEqual(death["event"], "DEATH")
        self.assertTrue(death["fallen"])
        self.assertFalse(act(self.client, self.game, revision=2, action="RESPAWN").json()["fallen"])
        other = bearer_client(student("scout", self.group, steps=5))
        self.assertTrue(move(other, self.game, "RIGHT").json()["fallen"])
        self.game.refresh_from_db()
        self.assertEqual(self.game.fallen_cells, [1])
        self.assertEqual(assign(StudyGroup.objects.create(name="Горы"), self.game.maze).fallen_cells, [])


class ManeuverTests(TestCase):
    def test_only_large_gear_counts_once_and_packed_items_weigh_less(self):
        gear = [
            InventoryItem(slot="right_hand", snapshot=BOW), InventoryItem(slot="pocket_1", snapshot=DAGGER),
            InventoryItem(slot="armor_2", snapshot={"size": "LARGE"}),
            InventoryItem(slot="bag_4", snapshot=LARGE_POTION),
            InventoryItem(slot="spell_1", snapshot={"size": "LARGE"}),
        ]
        self.assertEqual(load(gear), (2, 1))
        odds = options({"intellect": 1, "strength": 1, "dexterity": 3, "load": load(gear)}, MonsterTemplate(dexterity=3), {})
        self.assertEqual((odds["dodge_chance"], odds["flee_chance"]), (53, 27))

    def test_difference_in_dexterity_tapers_and_never_guarantees_success(self):
        for diff, change in [(0, 0), (3, 15), (-5, -25), (6, 26), (100, 35), (-100, -35)]:
            with self.subTest(diff=diff):
                result = options({"intellect": 1, "strength": 1, "dexterity": 101 + diff, "load": (0, 0)}, MonsterTemplate(dexterity=101), {})
                self.assertEqual(result["maneuvers"]["dodge_bonus"], change)
                self.assertTrue(5 <= result["dodge_chance"] <= 95)
                self.assertTrue(5 <= result["flee_chance"] <= 95)

    @patch("expeditions.dice.randint", return_value=15)
    @patch("expeditions.combat.randrange", return_value=62)
    def test_dodge_roll_uses_the_bow_stowed_by_the_second_action(self, roll, die):
        group = StudyGroup.objects.create(name="Щит")
        user = student("hero", group, steps=5)
        api = bearer_client(user)
        wolf = MonsterTemplate.objects.create(name="Волк", health=8, coins=1, intelligence="STATIC")
        wolf.attacks.create(effect="DAMAGE", value=2, speed=2)
        game = assign(group, board(3, [instance(1, wolf)]))
        bow, _, dagger = get_items(user.pk)
        self.assertEqual(move(api, game, "RIGHT").json()["battle"]["dodge_chance"], 60)
        act(api, game, action="DODGE", revision=1)
        result = act(api, game, action="SWAP", revision=2, item_id=dagger.pk, hand_id=bow.pk).json()
        self.assertEqual((result["battle"]["dodge_chance"], result["battle"]["flee_chance"]), (63, 37))
        self.assertTrue(result["rolls"][0]["dodged"])
        roll.assert_called_once_with(100)
