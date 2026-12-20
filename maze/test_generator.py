from collections import Counter, deque
from unittest import TestCase

from .generator import generate


class GeneratorTests(TestCase):
    def assert_map(self, board: dict, width: int, height: int, minimum: int) -> None:
        self.assertEqual((board["width"], board["height"]), (width, height))
        size = width * height
        self.assertEqual(len(board["walls"]), size)

        # Читаем именно итоговые биты стен, не используя стек или путь генератора.
        neighbors = [[] for _ in range(size)]
        for i, mask in enumerate(board["walls"]):
            self.assertIn(mask, range(4))
            for bit, step, border in ((1, 1, i % width == width - 1), (2, width, i >= size - width)):
                if border:
                    self.assertFalse(mask & bit)
                elif not mask & bit:
                    neighbors[i].append(i + step)
                    neighbors[i + step].append(i)
        self.assertEqual(sum(map(len, neighbors)), 2 * (size - 1))

        objects = board["objects"]
        indices = {obj["index"] for obj in objects}
        self.assertEqual(len(indices), len(objects))
        self.assertTrue(all(0 <= index < size for index in indices))
        start, = (obj["index"] for obj in objects if obj["type"] == "START")
        finish, = (obj["index"] for obj in objects if obj["type"] == "FINISH")
        queue = deque([start])
        distance = {start: 0}
        while queue:
            cell = queue.popleft()
            for target in neighbors[cell]:
                if target not in distance:
                    distance[target] = distance[cell] + 1
                    queue.append(target)
        self.assertEqual(len(distance), size)
        self.assertGreaterEqual(distance[finish], minimum)

    def test_quick_generation_on_even_odd_and_narrow_fields(self):
        for width, height in ((2, 2), (2, 17), (11, 2), (8, 8), (9, 6), (8, 11), (13, 9)):
            for minimum in (1, width * height // 2, width * height - 1):
                for seed in range(4):
                    with self.subTest(width=width, height=height, minimum=minimum, seed=seed):
                        board = generate(width, height, minimum, seed=seed)
                        self.assertEqual(len(board["objects"]), 2)
                        self.assert_map(board, width, height, minimum)

    def test_large_maps_and_longest_possible_path(self):
        for width, height, minimum in ((120, 80, 8000), (200, 200, 39999)):
            with self.subTest(width=width, height=height):
                self.assert_map(generate(width, height, minimum, seed=76), width, height, minimum)

    def test_full_generation_can_fill_every_remaining_cell(self):
        board = generate(
            4, 3, 10, camps=1, merchants=1,
            mimics=[{"monster_id": 7, "count": 2}, {"monster_id": 3, "count": 1}],
            monsters=[{"monster_id": 45, "count": 3}, {"monster_id": 8, "count": 2}],
            seed=14,
        )
        self.assert_map(board, 4, 3, 10)
        self.assertEqual(
            Counter((obj["type"], obj.get("monster_id")) for obj in board["objects"]),
            {
                ("START", None): 1, ("FINISH", None): 1, ("CAMP", None): 1,
                ("CHEST", 7): 2, ("CHEST", 3): 1, ("MERCHANT", None): 1,
                ("MONSTER", 45): 3, ("MONSTER", 8): 2,
            },
        )

    def test_seed_reproduces_both_walls_and_placements(self):
        for minimum in (10, 79):
            with self.subTest(minimum=minimum):
                board = generate(8, 10, minimum, camps=8, seed=0)
                other = generate(8, 10, minimum, camps=8, seed=1)
                self.assertEqual(generate(8, 10, minimum, camps=8, seed=0), board)
                self.assertNotEqual(other["walls"], board["walls"])

    def test_long_narrow_maps_have_different_routes(self):
        for width in (2, 3):
            with self.subTest(width=width):
                layouts = {
                    tuple(generate(width, 51, width * 51 - 1, seed=seed)["walls"])
                    for seed in range(12)
                }
                self.assertGreater(len(layouts), 1)

    def test_impossible_parameters_are_rejected(self):
        for args in ((1, 3, 2), (2, 201, 2), (2, 2, 0), (2, 2, 4), (2, 2, 1, -1), (2, 2, 1, 1, 2)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                generate(*args)
