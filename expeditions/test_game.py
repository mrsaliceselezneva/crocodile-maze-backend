from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from importlib import import_module
from threading import Barrier
from typing import Any
from unittest.mock import patch

from django.apps import apps
from django.db import connection, connections
from django.test import Client, TestCase, skipUnlessDBFeature
from django.utils import timezone

from catalog.models import ItemTemplate, MonsterTemplate
from maze.models import Maze, MazeStatus
from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .game_rules import destination, exit_mask
from .models import Assignment, Membership, Progress, StepBalance, StudentStats, StudyGroup

GAMES = "/api/game/"
SUMMARY = {
    "id", "group_id", "group_name", "code", "width", "height", "path_length",
    "moves", "started", "finished_at", "winner", "winners", "won_at", "closes_at", "closed", "locked",
}


def student(name: str, *groups: StudyGroup, steps: int | None = None) -> User:
    role, _ = Role.objects.get_or_create(code=Role.Code.STUDENT)
    user = User.objects.create_user(username=name, role=role)
    for group in groups:
        Membership.objects.create(student=user, group=group)
    if steps is not None:
        StepBalance.objects.create(student=user, steps=steps)
    return user


def assign(group: StudyGroup, maze: Maze | None = None) -> Assignment:
    # 3 (костёр) — 4 — 5 (финиш)
    # 0 (старт)  | 1 (костёр) — 2 (торговец)
    if maze is None:
        maze = Maze.objects.create(
            width=3, height=2, walls=[1, 0, 0, 0, 0, 0], status=MazeStatus.IN_USE,
            camps=2, chests=0, merchants=1, path_length=3,
            placements=[
                {"index": 0, "type": "START"}, {"index": 5, "type": "FINISH"},
                {"index": 1, "type": "CAMP"}, {"index": 3, "type": "CAMP"},
                {"index": 2, "type": "MERCHANT"},
            ],
        )
    return Assignment.objects.create(group=group, maze=maze, maze_code=maze.code)


def path(assignment: Assignment) -> str:
    return f"{GAMES}{assignment.pk}/"


def start(client: Client, assignment: Assignment, **data):
    return client.post(path(assignment) + "start/", data, content_type="application/json")


def move(client: Client, assignment: Assignment, direction: str = "UP", revision: int = 0):
    return client.post(
        path(assignment) + "move/", {"direction": direction, "revision": revision},
        content_type="application/json",
    )


def camp_answer(client: Client, assignment: Assignment, revision: int, action: str = "SAVE_CAMP", **extra):
    return client.post(
        path(assignment) + "action/", {"action": action, "revision": revision, **extra},
        content_type="application/json",
    )


class GameTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.group = StudyGroup.objects.create(name="Первая")
        cls.first = assign(cls.group)
        cls.alice = student("alice", cls.group, steps=10)
        cls.bob = student("bob", cls.group)

    def setUp(self) -> None:
        self.client = bearer_client(self.alice)
        self.bob_client = bearer_client(self.bob)

    def step(self, direction: str, revision: int, client: Client | None = None) -> dict[str, Any]:
        response = move(client or self.client, self.first, direction, revision)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_only_students_with_valid_bearer_and_current_membership(self) -> None:
        clients = [(Client(), 401)]
        for role in ("ADMIN", "GUEST", "TEACHER"):
            user = User.objects.create_user(username=role, role=Role.objects.get(code=role))
            clients.append((bearer_client(user), 403))
        for client, expected in clients:
            self.assertEqual(client.get(GAMES).status_code, expected)
            self.assertEqual(client.get(path(self.first)).status_code, expected)
            self.assertEqual(start(client, self.first).status_code, expected)
            self.assertEqual(move(client, self.first).status_code, expected)
        unauthorized = bearer_client(student("outsider"))
        self.assertEqual(unauthorized.get(GAMES).json(), {"steps": 0, "results": []})
        self.assertEqual(unauthorized.get(path(self.first)).status_code, 404)
        self.assertEqual(start(unauthorized, self.first).status_code, 404)
        self.assertEqual(move(unauthorized, self.first).status_code, 404)
        self.assertFalse(Progress.objects.exists())

    def test_get_discloses_only_own_state_and_does_not_start_progress(self) -> None:
        listing = self.client.get(GAMES).json()
        self.assertEqual(listing["steps"], 10)
        self.assertEqual(len(listing["results"]), 1)
        row = listing["results"][0]
        self.assertEqual(set(row), SUMMARY)
        self.assertEqual(row["id"], self.first.pk)
        self.assertEqual(row["group_name"], self.group.name)
        self.assertEqual(row["winners"], [])
        self.assertFalse(row["locked"])
        self.assertFalse(row["started"])
        response = self.client.get(path(self.first))
        self.assertIn("no-store", response.headers["Cache-Control"])
        state = response.json()
        hero = state.pop("hero")
        self.assertEqual((hero["health"], hero["max_health"], hero["coins"]), (5, 5, 0))
        self.assertEqual(state, {
            **row, "steps": 10, "revision": 0, "position": 0, "facing": "UP", "checkpoint": None,
            "camp_pending": False, "camping": False, "rest_at": None,
            "respawn_pending": False, "movement_locked_until": None,
            "directions": ["UP"], "cell": "START", "visited": [0], "visited_exits": [1],
            "memory": [{"index": 0, "path": 0}],
            "tracks": [], "fallen": False, "after_victory": False,
            "event": None, "encounter": None,
            "log": [], "rolls": [], "shop": None, "battle": None, "can_open": False,
        })
        self.assertFalse(Progress.objects.exists())

    def test_start_credits_once_even_without_balance_or_moves_and_survives_rejoining(self):
        maze = self.first.maze
        maze.width, maze.height = 24, 11
        maze.walls = [0] * (maze.width * maze.height)
        maze.save()
        self.assertEqual(self.bob_client.get(path(self.first)).json()["steps"], 0)
        entered = start(self.bob_client, self.first).json()
        self.assertTrue(entered["started"])
        self.assertEqual((entered["position"], entered["moves"], entered["revision"], entered["steps"]), (0, 0, 0, 3))
        self.assertEqual(self.bob_client.get(path(self.first)).json(), entered)
        self.assertEqual(start(self.bob_client, self.first).json(), entered)
        self.assertEqual(self.bob_client.get(GAMES).json()["steps"], 3)
        self.assertEqual(self.bob_client.get(GAMES + "rewards/").json()["steps"], 3)
        self.assertTrue(self.bob_client.get(GAMES).json()["results"][0]["started"])
        self.group.memberships.filter(student=self.bob).delete()
        self.assertEqual(start(self.bob_client, self.first).status_code, 404)
        Membership.objects.create(student=self.bob, group=self.group)
        self.assertEqual(start(self.bob_client, self.first).json(), entered)
        self.assertEqual(start(self.client, self.first).json()["steps"], 13)
        self.assertFalse(StudentStats.objects.exists())

    def test_start_rejects_spoofing_locked_maps_and_overflow_without_marking_progress(self):
        for data in ({"steps": 500}, {"student_id": self.bob.pk}):
            self.assertEqual(start(self.client, self.first, **data).status_code, 400)
        self.assertEqual(start(self.client, assign(self.group)).status_code, 409)
        StepBalance.objects.filter(student=self.alice).update(steps=2_147_483_647)
        self.assertEqual(start(self.client, self.first).status_code, 409)
        self.assertFalse(Progress.objects.exists())
        self.assertEqual(StepBalance.objects.get().steps, 2_147_483_647)

    def test_pending_camp_cannot_start_another_game_or_receive_another_bonus(self):
        group = StudyGroup.objects.create(name="Вторая группа")
        Membership.objects.create(group=group, student=self.bob)
        other = assign(group)
        self.assertEqual(start(self.bob_client, self.first).json()["steps"], 1)
        self.assertEqual(move(self.bob_client, self.first).json()["steps"], 0)
        self.assertEqual(start(self.bob_client, other).status_code, 409)
        self.assertEqual(start(self.bob_client, self.first).json()["steps"], 0)
        self.assertEqual(camp_answer(self.bob_client, self.first, 1).status_code, 200)
        self.assertEqual(start(self.bob_client, other).json()["steps"], 1)

    def test_forbidden_moves_repeat_and_invalid_requests_never_cost_steps(self) -> None:
        for data in (
            {}, {"direction": "UP"}, {"direction": "DIAGONAL", "revision": 0},
            {"direction": "UP", "revision": 0, "student_id": self.bob.pk},
            {"direction": "UP", "revision": 0, "facing": "LEFT"},
            {"direction": "RIGHT", "revision": 0, "position": 5},
            *({"direction": "UP", "revision": value} for value in (True, -1, 0.5, "0", None)),
        ):
            response = self.client.post(path(self.first) + "move/", data, content_type="application/json")
            self.assertEqual(response.status_code, 400, data)
        for direction in ("LEFT", "DOWN", "RIGHT"):
            self.assertEqual(move(self.client, self.first, direction).status_code, 409)
        self.assertEqual(move(self.client, self.first, revision=1).status_code, 409)
        self.assertEqual(move(self.bob_client, self.first).status_code, 409)
        self.assertFalse(StepBalance.objects.filter(student=self.bob).exists())
        self.assertFalse(Progress.objects.exists())
        result = self.step("UP", 0)
        self.assertEqual(result["steps"], 9)
        self.assertEqual(move(self.client, self.first, "RIGHT", 0).status_code, 409)
        self.assertEqual(self.client.get(path(self.first)).json(), {**result, "event": None})

    def test_facing_follows_successful_absolute_moves_including_revisits(self) -> None:
        route = (
            ("UP", 3, ["DOWN", "RIGHT"]),
            ("RIGHT", 4, ["DOWN", "LEFT", "RIGHT"]),
            ("LEFT", 3, ["DOWN", "RIGHT"]),
            ("DOWN", 0, ["UP"]),
        )
        revision = 0
        for direction, position, exits in route:
            state = self.step(direction, revision)
            if state["camp_pending"]:
                state = camp_answer(self.client, self.first, state["revision"]).json()
            revision = state["revision"]
            self.assertEqual(
                (state["position"], state["facing"], state["directions"]), (position, direction, exits),
            )
            self.assertEqual(self.client.get(path(self.first)).json(), {**state, "event": None})
        self.assertEqual(state["visited_exits"], [1, 10, 14])
        self.assertEqual(move(self.client, self.first, "RIGHT", revision).status_code, 409)
        self.assertEqual(move(self.client, self.first, "UP", revision - 1).status_code, 409)
        self.assertEqual(self.client.get(path(self.first)).json(), {**state, "event": None})
        self.assertEqual(self.bob_client.get(path(self.first)).json()["facing"], "UP")

    def test_walls_are_bidirectional_and_rows_do_not_wrap(self) -> None:
        maze = self.first.maze
        self.assertEqual([exit_mask(maze, i) for i in range(6)], [1, 9, 5, 10, 14, 6])
        self.assertIsNone(destination(maze, 1, "LEFT"))
        self.assertIsNone(destination(maze, 2, "RIGHT"))
        self.assertIsNone(destination(maze, 3, "LEFT"))
        maze.walls[2] = 2
        self.assertIsNone(destination(maze, 2, "UP"))
        self.assertIsNone(destination(maze, 5, "DOWN"))
        self.assertEqual(destination(maze, 3, "DOWN"), 0)

    def test_checkpoints_revisits_and_independent_students(self) -> None:
        first = self.step("UP", 0)
        self.assertEqual((first["checkpoint"], first["event"]), (None, "CAMP"))
        self.assertEqual(camp_answer(self.client, self.first, 1).json()["checkpoint"], 3)
        second = self.step("RIGHT", 2)
        self.assertEqual((second["cell"], second["event"]), ("EMPTY", "MOVE"))
        self.assertEqual(second["checkpoint"], 3)
        self.assertEqual(self.step("DOWN", 3)["checkpoint"], 3)
        self.assertEqual(camp_answer(self.client, self.first, 4).json()["checkpoint"], 1)
        self.assertEqual(self.step("RIGHT", 5)["cell"], "MERCHANT")
        again = self.step("LEFT", 6)
        self.assertTrue(again["camp_pending"])
        self.assertEqual(again["visited"], [0, 3, 4, 1, 2])
        self.assertEqual(again["visited_exits"], [1, 10, 14, 9, 5])
        self.assertEqual(again["moves"], 5)
        self.assertEqual(again["steps"], 5)
        other = self.bob_client.get(path(self.first)).json()
        self.assertEqual((other["moves"], other["checkpoint"], other["visited"]), (0, None, [0]))
        self.assertEqual(other["steps"], 0)
        self.assertEqual(other["directions"], ["UP"])

    def test_removal_revokes_access_and_new_assignment_starts_at_zero(self) -> None:
        self.step("UP", 0)
        self.group.memberships.filter(student=self.alice).delete()
        self.assertEqual(self.client.get(GAMES).json()["results"], [])
        self.assertEqual(move(self.client, self.first, "RIGHT", 1).status_code, 404)
        self.assertEqual(self.client.get(path(self.first)).status_code, 404)
        Membership.objects.create(group=self.group, student=self.alice)
        self.assertEqual(self.client.get(path(self.first)).json()["position"], 3)
        self.assertEqual(start(self.client, self.first).json()["steps"], 9)
        self.first.ended_at = timezone.now()
        self.first.save(update_fields=["ended_at"])
        self.assertEqual(move(self.client, self.first, "RIGHT", 1).status_code, 404)
        self.assertEqual(self.client.get(path(self.first)).status_code, 404)
        new = assign(self.group, self.first.maze)
        state = self.client.get(path(new)).json()
        self.assertEqual((state["steps"], state["position"], state["revision"]), (9, 0, 0))
        self.assertEqual(start(self.client, new).json()["steps"], 10)

    @patch("expeditions.game.current_time", return_value=datetime(2026, 12, 31, 19, 58, tzinfo=UTC))
    def test_queue_waits_until_second_midnight_even_after_everyone_finishes(self, clock) -> None:
        second = assign(self.group)
        third = assign(self.group)
        group = StudyGroup.objects.create(name="Другая")
        Membership.objects.create(student=self.alice, group=group)
        independent = assign(group, self.first.maze)
        listing = self.client.get(GAMES).json()["results"]
        self.assertEqual([r["id"] for r in listing], [self.first.pk, second.pk, third.pk, independent.pk])
        self.assertEqual([r["locked"] for r in listing], [False, True, True, False])
        self.assertEqual(self.client.get(path(second)).status_code, 409)
        self.assertEqual(move(self.client, second).status_code, 409)
        self.assertEqual(self.client.get(path(independent)).status_code, 200)
        self.step("UP", 0)
        self.assertEqual(camp_answer(self.client, self.first, 1).status_code, 200)
        self.step("RIGHT", 2)
        done = self.step("RIGHT", 3)
        self.assertEqual(done["winner"], self.alice.username)
        self.assertEqual(done["winners"], [self.alice.username])
        self.assertEqual(done["won_at"], done["finished_at"])
        self.assertEqual(done["won_at"], "2026-12-31T23:58:00+04:00")
        self.assertEqual(done["event"], "FINISH")
        self.assertEqual(move(self.client, self.first, "LEFT", 4).status_code, 409)
        self.assertEqual(self.client.get(path(self.first)).json(), {**done, "event": None})
        self.assertEqual(start(self.client, self.first).json()["steps"], done["steps"])
        self.assertEqual(self.client.get(path(second)).status_code, 409)
        self.assertEqual(start(self.client, second).status_code, 409)
        self.assertEqual(move(self.client, second).status_code, 409)
        self.assertEqual(self.client.get(path(third)).status_code, 409)
        self.assertEqual(self.bob_client.get(path(second)).status_code, 409)
        StepBalance.objects.create(student=self.bob, steps=3)
        clock.return_value += timedelta(minutes=2)
        self.assertEqual(self.bob_client.get(path(second)).status_code, 409)
        self.assertEqual(self.client.get(path(second)).status_code, 409)
        self.step("UP", 0, self.bob_client)
        self.assertEqual(camp_answer(self.bob_client, self.first, 1).status_code, 200)
        self.step("RIGHT", 2, self.bob_client)
        other = self.step("RIGHT", 3, self.bob_client)
        self.assertNotEqual(other["finished_at"], done["finished_at"])
        self.assertEqual((other["closed"], other["closes_at"]), (False, "2027-01-02T00:00:00+04:00"))
        self.assertEqual(other["closes_at"], done["closes_at"])
        self.assertEqual(other["winner"], self.alice.username)
        self.assertEqual(other["won_at"], done["won_at"])
        self.assertEqual(self.bob_client.get(path(second)).status_code, 409)
        second.ended_at = timezone.now()
        second.save(update_fields=["ended_at"])
        self.assertEqual(self.client.get(path(third)).status_code, 409)
        clock.return_value += timedelta(days=1)
        self.assertEqual(self.client.get(path(third)).status_code, 200)
        self.assertEqual(self.bob_client.get(path(third)).status_code, 200)

    @patch("expeditions.game.current_time", return_value=datetime(2026, 12, 31, 19, 59, tzinfo=UTC))
    def test_second_midnight_closes_one_map_for_winner_and_unfinished_students(self, clock) -> None:
        second = assign(self.group)
        third = assign(self.group)
        self.step("UP", 0)
        self.assertEqual(camp_answer(self.client, self.first, 1).status_code, 200)
        self.step("RIGHT", 2)
        result = self.step("RIGHT", 3)
        self.assertEqual(result["closes_at"], "2027-01-02T00:00:00+04:00")
        StepBalance.objects.create(student=self.bob, steps=4)
        clock.return_value = datetime(2027, 1, 1, 19, 59, 59, 999999, tzinfo=UTC)
        self.step("UP", 0, self.bob_client)
        self.assertEqual(self.bob_client.get(GAMES).json()["camp_assignment_id"], self.first.pk)
        self.assertEqual(self.bob_client.get(path(second)).status_code, 409)
        self.assertEqual(self.client.get(path(second)).status_code, 409)
        self.assertEqual(move(self.bob_client, third).status_code, 409)
        clock.return_value += timedelta(microseconds=1)
        self.assertEqual(move(self.bob_client, self.first, "RIGHT", 1).status_code, 409)
        self.assertEqual(start(self.bob_client, self.first).status_code, 409)
        self.assertEqual(start(bearer_client(student("late", self.group)), self.first).status_code, 409)
        listing = self.bob_client.get(GAMES).json()
        self.assertEqual(listing["steps"], 3)
        self.assertEqual([row["closed"] for row in listing["results"]], [True, False, False])
        self.assertEqual([row["locked"] for row in listing["results"]], [False, False, True])
        self.assertEqual(start(self.bob_client, second).json()["steps"], 4)
        self.assertEqual(start(self.client, second).json()["steps"], 8)
        self.assertEqual(move(self.client, second).status_code, 200)
        self.assertEqual(camp_answer(self.client, second, 1).status_code, 200)
        for revision in (2, 3):
            result = move(self.client, second, "RIGHT", revision)
        self.assertEqual(result.json()["closes_at"], "2027-01-04T00:00:00+04:00")
        self.assertEqual(start(self.client, third).status_code, 409)
        clock.return_value += timedelta(days=10)
        self.assertEqual(start(self.bob_client, third).json()["steps"], 5)
        self.assertEqual(self.bob_client.get(path(self.first)).json()["position"], 3)
        self.assertFalse(Progress.objects.filter(student__username="late").exists())

    def test_winner_migration_keeps_previous_results_and_deadlines(self) -> None:
        migration = import_module("expeditions.migrations.0026_assignment_winners")
        self.first.winner = self.alice
        self.first.won_at = timezone.now() - timedelta(days=2)
        self.first.save()
        deadline = self.first.closes_at
        next_map = assign(self.group)
        migration.copy_winners(apps, connection.schema_editor())
        self.assertEqual(list(self.alice.won_assignments.all()), [self.first])
        self.assertFalse(next_map.winners.exists())
        self.first.refresh_from_db()
        self.assertEqual(self.first.closes_at, deadline)
        next_map.won_at = timezone.now()
        next_map.save()
        next_map.winners.add(self.alice, self.bob)
        migration.restore_single_winners(apps, connection.schema_editor())
        next_map.refresh_from_db()
        self.assertEqual(next_map.winner_id, min(self.alice.pk, self.bob.pk))

    @patch("expeditions.game.current_time", return_value=datetime(2026, 12, 31, 20, tzinfo=UTC))
    def test_extra_day_migration_preserves_already_open_queue(self, clock) -> None:
        # Первый финиш был до границы суток, второй — уже в новом игровом дне.
        second, third = assign(self.group), assign(self.group)
        self.first.won_at = clock.return_value - timedelta(microseconds=1)
        self.first.winner = self.alice
        self.first.save()
        second.won_at = clock.return_value
        second.winner = self.alice
        second.save()
        migration = import_module("expeditions.migrations.0023_extra_day")
        with patch.object(migration, "now", return_value=clock.return_value):
            migration.keep_closed_maps(apps, connection.schema_editor())
        first_row, second_row, third_row = self.bob_client.get(GAMES).json()["results"]
        self.assertEqual(first_row["closes_at"], "2027-01-01T00:00:00+04:00")
        self.assertTrue(first_row["closed"])
        self.assertFalse(second_row["locked"])
        self.assertEqual(second_row["closes_at"], "2027-01-03T00:00:00+04:00")
        self.assertTrue(third_row["locked"])
        self.assertIsNone(third_row["closes_at"])
        self.assertEqual(start(self.bob_client, self.first).status_code, 409)
        self.assertEqual(start(self.bob_client, second).status_code, 200)
        self.assertEqual(start(self.bob_client, third).status_code, 409)

    def test_encounters_only_reveal_the_current_monster_or_opened_mimic(self) -> None:
        self.enterContext(patch("expeditions.chests.randbelow", return_value=9999))
        self.enterContext(patch("expeditions.dice.randint", return_value=15))
        wolf = MonsterTemplate.objects.create(name="Волк", health=1, coins=1)
        wolf.attacks.create(effect="DAMAGE", value=2, speed=1)
        weapon = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", damage=13, is_equippable=True, equipment_slot="hands",
        )
        mimic = MonsterTemplate.objects.create(
            name="Мимик", kind="MIMIC", health=1, coins=2, drop_item=weapon
        )
        maze = self.first.maze
        maze.placements = maze.placements[:2] + [
            {"index": 3, "type": "MONSTER", "monster_id": wolf.pk},
            {"index": 4, "type": "MONSTER", "monster_id": mimic.pk},
            {"index": 1, "type": "CHEST"},
        ]
        maze.save(update_fields=["placements"])
        self.assertIsNone(self.client.get(path(self.first)).json()["encounter"])
        first = self.step("UP", 0)
        self.assertEqual(first["encounter"], {
            "name": "Волк", "kind": "MONSTER", "intelligence": "MOBILE", "radius": 3,
            "health": 1, "defense": 0, "coins": 1, "points": 0, "has_image": False,
            "strength": 1, "dexterity": 1, "intellect": 1,
            "attacks": [{"effect": "DAMAGE", "description": "", "value": 2, "speed": 1, "allowed_stats": ["strength"]}],
            "drop_item_name": None, "drop_item_available": False, "drop_chance": 0,
        })
        def action(revision: int, name: str, **extra):
            response = self.client.post(
                path(self.first) + "action/", {"revision": revision, "action": name, **extra},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()

        self.assertEqual(action(1, "ATTACK", item_id=first["hero"]["weapons"][0]["id"])["event"], "VICTORY")
        closed = self.step("RIGHT", 2)
        self.assertTrue(closed["can_open"])
        self.assertIsNone(closed["encounter"])
        chest = action(3, "OPEN")
        self.assertEqual(chest["cell"], "CHEST")
        self.assertEqual(chest["encounter"]["kind"], "MIMIC")
        self.assertEqual(chest["encounter"]["drop_item_name"], "Меч")
        self.assertEqual(chest["encounter"]["drop_chance"], 25)
        self.assertEqual(action(4, "ATTACK", item_id=first["hero"]["weapons"][0]["id"])["event"], "VICTORY")
        old = self.step("DOWN", 5)
        self.assertEqual(old["cell"], "CHEST")
        self.assertIsNone(old["encounter"])


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentGameTests(RoleTransactionTestCase):
    def setUp(self) -> None:
        self.group = StudyGroup.objects.create(name="Параллель")
        self.game = assign(self.group)

    @staticmethod
    def race(*moves: tuple[User, Assignment, str | None, int]) -> list:
        barrier = Barrier(len(moves), timeout=10)

        def simultaneous(args: tuple[User, Assignment, str | None, int]):
            try:
                user, game, direction, revision = args
                client = bearer_client(user)
                barrier.wait()
                if direction is None:
                    return start(client, game)
                return move(client, game, direction, revision)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(moves)) as pool:
            return list(pool.map(simultaneous, moves))

    def test_parallel_starts_and_first_move_only_credit_once(self) -> None:
        player = student("student", self.group)
        opening = (player, self.game, None, 0)
        replies = self.race(opening, opening)
        self.assertEqual([reply.json()["steps"] for reply in replies], [1, 1])
        self.assertEqual(Progress.objects.get(student=player).moves, 0)
        move_up = (player, self.game, "UP", 0)
        replies = self.race(opening, move_up, move_up)
        self.assertCountEqual([reply.status_code for reply in replies], [200, 200, 409])
        self.assertEqual(Progress.objects.get(student=player).moves, 1)
        self.assertEqual(StepBalance.objects.get(student=player).steps, 0)

    def test_parallel_first_move_is_charged_once(self) -> None:
        player = student("student", self.group, steps=2)
        request = (player, self.game, "UP", 0)
        replies = self.race(request, request)
        self.assertCountEqual([r.status_code for r in replies], [200, 409])
        self.assertEqual(StepBalance.objects.get(student=player).steps, 1)
        self.assertEqual(Progress.objects.get(student=player).moves, 1)

    def test_only_one_group_can_consume_the_last_step(self) -> None:
        other = StudyGroup.objects.create(name="Вторая группа")
        second = assign(other, self.game.maze)
        player = student("student", self.group, other, steps=1)
        replies = self.race((player, self.game, "UP", 0), (player, second, "UP", 0))
        self.assertCountEqual([r.status_code for r in replies], [200, 409])
        self.assertEqual(StepBalance.objects.get(student=player).steps, 0)
        self.assertEqual(Progress.objects.get(student=player).moves, 1)

    def test_two_simultaneous_finishes_have_a_single_winner(self) -> None:
        a = student("first", self.group, steps=3)
        b = student("second", self.group, steps=3)
        for player in (a, b):
            Progress.objects.create(
                student=player, assignment=self.game, position=4, moves=2, visited=[0, 3, 4]
            )
        replies = self.race((a, self.game, "RIGHT", 2), (b, self.game, "RIGHT", 2))
        self.game.refresh_from_db()
        self.assertIn(self.game.winner_id, [a.pk, b.pk])
        self.assertEqual(Progress.objects.filter(finished_at__isnull=False).count(), 2)
        for response in replies:
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["winner"], self.game.winner.username)
