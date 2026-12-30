from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from django.db import connection, connections
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from catalog.models import ItemTemplate, MonsterTemplate
from inventory.models import PendingLoot
from inventory.services import get_inventory, in_combat
from inventory.trade import active_loot
from maze.models import Maze, MazeStatus
from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .game import game_list
from .group_services import MAX_STEPS
from .models import Assignment, Membership, Progress, StepBalance, StepGrant, StudyGroup

GROUPS = "/api/admin/groups/"
JSON = "application/json"


def maze(status: str = MazeStatus.READY) -> Maze:
    return Maze.objects.create(
        status=status, width=2, height=2, walls=[0] * 4,
        placements=[{"index": 0, "type": "START"}, {"index": 1, "type": "FINISH"}],
        path_length=1, camps=0, chests=0, merchants=0,
    )


class GroupApiTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        cls.student = User.objects.create_user(
            username="student", first_name="Кира", role=Role.objects.get(code="STUDENT")
        )
        cls.group = StudyGroup.objects.create(name="Вторник")
        cls.url = f"{GROUPS}{cls.group.pk}/"

    def setUp(self) -> None:
        self.client = bearer_client(self.admin)

    def post(self, url: str, data: dict[str, Any], status: int = 200) -> dict[str, Any]:
        response = self.client.post(url, data, content_type=JSON)
        self.assertEqual(response.status_code, status, response.content[:500])
        return response.json()

    def test_endpoints_require_teacher_or_admin_jwt(self) -> None:
        guest = User.objects.create_user(username="guest", role=Role.objects.get(code="GUEST"))
        clients = [(Client(), 401), (bearer_client(self.student), 403), (bearer_client(guest), 403)]
        for url, verbs in (
            (GROUPS, ("GET", "POST")),
            (self.url, ("GET", "PATCH", "DELETE")),
            (self.url + "invitations/", ("POST",)),
            (self.url + "invitations/1/", ("DELETE",)),
            (self.url + "players/", ("POST",)),
            (self.url + "players/1/", ("DELETE",)),
            (self.url + "students/", ("POST",)),
            (self.url + "students/1/", ("DELETE",)),
            (self.url + "mazes/", ("POST",)),
            (self.url + "mazes/1/", ("DELETE",)),
            (self.url + "mazes/1/positions/?assignment_id=1", ("GET",)),
            (self.url + "mazes/1/positions/?assignment_id=1&student_id=1", ("GET",)),
            (self.url + "steps/", ("POST",)),
        ):
            for verb in verbs:
                for client, expected in clients:
                    with self.subTest(url=url, verb=verb, expected=expected):
                        self.assertEqual(client.generic(verb, url).status_code, expected)
        self.assertFalse(StepGrant.objects.exists())

    def test_create_rename_search_and_paginate_groups(self) -> None:
        created = self.post(GROUPS, {"name": "  Первая группа  "}, 201)
        self.assertEqual(created, {
            "id": created["id"], "name": "Первая группа", "students": [], "players": [], "assignments": [],
            "creator": {"id": self.admin.pk, "username": "admin", "first_name": "", "last_name": ""},
            "student_count": 0, "maze_count": 0, "teacher": None, "invitations": [], "allow_squads": False,
        })
        url = f"{GROUPS}{created['id']}/"
        for name in ("", "  ", 17, "а" * 151, "пеРвая ГРУППА"):
            self.post(GROUPS, {"name": name}, 400)
        for data in ({}, {"name": "вторник"}, {"name": " ", "id": 5}):
            self.assertEqual(self.client.patch(url, data, content_type=JSON).status_code, 400)
        changed = self.client.patch(url, {"name": "Четверг"}, content_type=JSON)
        self.assertEqual(changed.json(), {**created, "name": "Четверг"})
        self.assertEqual(self.client.get(url).json(), changed.json())
        self.assertEqual(self.client.get(GROUPS, {"search": "четВ"}).json()["count"], 1)
        page = self.client.get(GROUPS, {"page": 2, "page_size": 1}).json()
        self.assertEqual(page, {"count": 2, "results": [{
            "id": self.group.pk, "name": "Вторник", "student_count": 0, "maze_count": 0, "teacher": None,
            "allow_squads": False,
            "creator": None,
        }]})
        self.assertEqual(self.client.get(GROUPS, {"page": 0}).status_code, 400)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.client.delete(url).status_code, 404)

    def test_delete_group_preserves_history_resources_and_other_assignments(self) -> None:
        personal, shared, external = maze(), maze(), maze(MazeStatus.IN_USE)
        other = StudyGroup.objects.create(name="Вторая группа")
        self.post(self.url + "students/", {"student_ids": [self.student.pk]})
        grant = {"student_id": self.student.pk, "amount": 7, "request_id": str(uuid4())}
        self.post(self.url + "steps/", grant)
        self.post(self.url + "mazes/", {"maze_ids": [personal.pk, shared.pk, external.pk]})
        other_url = f"{GROUPS}{other.pk}/"
        self.post(other_url + "mazes/", {"maze_ids": [shared.pk]})
        assignment = self.group.assignments.get(maze=personal)
        run = Progress.objects.create(
            assignment=assignment, student=self.student, position=2, moves=3, battle={"monster": 1},
        )
        inventory, items = get_inventory(self.student.pk)
        inventory.coins = 12
        inventory.save()
        self.assertTrue(in_combat(self.student.pk))
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertFalse(StudyGroup.objects.filter(pk=self.group.pk).exists())
        self.assertFalse(Membership.objects.exists())
        self.assertFalse(in_combat(self.student.pk))
        self.assertEqual(game_list(self.student)["results"], [])
        self.assertEqual(bearer_client(self.student).get(f"/api/game/{assignment.pk}/").status_code, 404)
        self.assertEqual(Assignment.objects.filter(group=None, ended_at__isnull=False).count(), 3)
        run.refresh_from_db()
        self.assertEqual((run.position, run.moves, run.assignment.group_id), (2, 3, None))
        for board in (personal, shared, external):
            board.refresh_from_db()
        self.assertEqual((personal.status, personal.revision), (MazeStatus.READY, 3))
        self.assertEqual((shared.status, external.status), (MazeStatus.IN_USE, MazeStatus.IN_USE))
        self.assertEqual(other.assignments.get().maze, shared)
        inventory.refresh_from_db()
        self.assertEqual((inventory.coins, list(inventory.items.all())), (12, items))
        self.assertIsNone(StepGrant.objects.get().group_id)
        self.post(other_url + "students/", {"student_ids": [self.student.pk]})
        self.post(other_url + "steps/", grant, 409)
        self.assertEqual(StepBalance.objects.get(student=self.student).steps, 7)
        self.assertEqual(self.client.delete(other_url).status_code, 204)
        shared.refresh_from_db()
        self.assertEqual(shared.status, MazeStatus.READY)

    def test_delete_group_releases_pending_loot_without_discarding_existing_inventory(self) -> None:
        member = Membership.objects.create(group=self.group, student=self.student)
        self.post(self.url + "mazes/", {"maze_ids": [maze().pk]})
        run = Progress.objects.create(assignment=self.group.assignments.get(), student=self.student, position=1)
        inventory, items = get_inventory(self.student.pk)
        PendingLoot.objects.create(
            inventory=inventory, progress=run, membership=member, snapshot=items[0].snapshot,
        )
        self.assertTrue(active_loot(self.student.pk, timezone.now()).exists())
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertFalse(active_loot(self.student.pk, timezone.now()).exists())
        self.assertFalse(PendingLoot.objects.exists())
        self.assertEqual(list(inventory.items.all()), items)
        self.assertEqual(bearer_client(self.student).get("/api/inventory/").status_code, 200)

    def test_add_and_remove_students_with_atomic_validation(self) -> None:
        invalid = User.objects.create_user(username="disabled", role=self.student.role, is_active=False)
        url = self.url + "students/"
        pk = self.student.pk
        for ids in ([], [pk, pk], [True], [str(pk)], [pk, self.admin.pk], [pk, invalid.pk], [pk, 2**62]):
            self.post(url, {"student_ids": ids}, 400)
        self.assertFalse(Membership.objects.exists())
        group = self.post(url, {"student_ids": [pk]})
        self.assertEqual(group["student_count"], 1)
        self.assertEqual(group["students"][0]["steps"], 0)
        self.assertEqual(group["students"][0]["first_name"], "Кира")
        self.assertIn("dice_type", group["students"][0]["avatar"])
        self.assertEqual(self.post(url, {"student_ids": [pk]}), group)
        self.assertEqual(Membership.objects.count(), 1)
        other = self.post(GROUPS, {"name": "Вторая"}, 201)
        self.post(f"{GROUPS}{other['id']}/students/", {"student_ids": [pk]})
        User.objects.filter(pk=pk).update(is_active=False)
        self.assertEqual(self.client.delete(f"{url}{pk}/").json()["students"], [])
        self.assertEqual(self.client.delete(f"{url}{pk}/").status_code, 404)
        self.assertEqual(Membership.objects.get().group_id, other["id"])

    def test_ordered_batch_is_atomic_and_retries_do_not_change_order(self) -> None:
        first, second, draft = maze(), maze(), maze(MazeStatus.DRAFT)
        url = self.url + "mazes/"
        for ids in ([first.pk, draft.pk], [first.pk, 2**62], [first.pk, first.pk], [], [True]):
            self.post(url, {"maze_ids": ids}, 400)
        self.assertFalse(Assignment.objects.exists())
        first.refresh_from_db()
        self.assertEqual(first.status, MazeStatus.READY)
        details = self.post(url, {"maze_ids": [second.pk, first.pk]})
        self.assertEqual([a["maze_id"] for a in details["assignments"]], [second.pk, first.pk])
        self.assertEqual(details["assignments"][0], {
            "id": details["assignments"][0]["id"], "maze_id": second.pk, "code": second.code, "name": second.name,
            "width": 2, "height": 2, "path_length": 1, "winner": None, "winners": [], "won_at": None,
            "closed": False, "closes_at": None, "progress": [],
        })
        self.assertEqual(self.post(url, {"maze_ids": [first.pk, second.pk]}), details)
        self.assertEqual(Assignment.objects.count(), 2)
        first.refresh_from_db()
        self.assertEqual((first.status, first.revision), (MazeStatus.IN_USE, 2))
        self.assertEqual(self.client.delete(f"/api/admin/mazes/{first.pk}/").status_code, 409)
        self.assertEqual(self.client.get(GROUPS).json()["results"][0]["maze_count"], 2)

    def test_group_closes_at_the_same_local_midnight_as_student_game(self) -> None:
        leader = User.objects.create_user(username="leader", role=self.student.role)
        self.post(self.url + "students/", {"student_ids": [self.student.pk, leader.pk]})
        self.post(self.url + "mazes/", {"maze_ids": [maze().pk, maze().pk]})
        first = Assignment.objects.order_by("pk")[0]
        midnight_utc = datetime(2026, 12, 31, 20, tzinfo=UTC)
        first.won_at = midnight_utc - timedelta(minutes=5)
        first.winner = leader
        first.save()
        Progress.objects.create(student=leader, assignment=first, position=1, moves=1, finished_at=first.won_at)
        for seconds, closed in ((-1, False), (0, False), (86399, False), (86400, True)):
            moment = midnight_utc + timedelta(seconds=seconds)
            with (
                self.subTest(moment=moment),
                patch("expeditions.group_serializers.current_time", return_value=moment),
                patch("expeditions.game.current_time", return_value=moment),
            ):
                assignments = self.client.get(self.url).json()["assignments"]
                queue = game_list(self.student)["results"]
                self.assertEqual(assignments[0]["closes_at"], "2027-01-02T00:00:00+04:00")
                self.assertEqual(assignments[0]["closed"], closed)
                self.assertEqual(assignments[0]["closed"], queue[0]["closed"])
                self.assertEqual(queue[1]["locked"], not closed)
                self.assertEqual(game_list(leader)["results"][1]["locked"], not closed)
                self.assertIsNone(assignments[1]["closes_at"])
                self.assertFalse(assignments[1]["closed"])

    def test_multiple_groups_release_only_their_own_last_assignment(self) -> None:
        ready, external = maze(), maze(MazeStatus.IN_USE)
        other = StudyGroup.objects.create(name="Другая")
        for group in (self.group, other):
            self.post(f"{GROUPS}{group.pk}/mazes/", {"maze_ids": [ready.pk, external.pk]})
        for remaining, group in ((1, self.group), (0, other)):
            for board in (ready, external):
                url = f"{GROUPS}{group.pk}/mazes/{board.pk}/"
                self.assertEqual(self.client.delete(url).status_code, 200)
                self.assertEqual(self.client.delete(url).status_code, 404)
                self.assertEqual(board.assignments.filter(ended_at=None).count(), remaining)
            ready.refresh_from_db()
            external.refresh_from_db()
            expected = (MazeStatus.IN_USE, 2) if remaining else (MazeStatus.READY, 3)
            self.assertEqual((ready.status, ready.revision), expected)
            self.assertEqual((external.status, external.revision), (MazeStatus.IN_USE, 1))
        self.assertEqual(Assignment.objects.filter(ended_at__isnull=False).count(), 4)

    def test_rejoining_restores_progress_and_unassigning_preserves_history(self) -> None:
        board = maze()
        self.post(self.url + "mazes/", {"maze_ids": [board.pk]})
        student_ids = {"student_ids": [self.student.pk]}
        self.post(self.url + "students/", student_ids)
        assignment = Assignment.objects.get()
        finished = timezone.now()
        assignment.winner = self.student
        assignment.won_at = finished
        assignment.save()
        progress = Progress.objects.create(
            student=self.student, assignment=assignment, position=1, moves=3, finished_at=finished
        )
        details = self.client.get(self.url).json()
        row = details["assignments"][0]
        self.assertEqual(row["winner"], self.student.username)
        self.assertEqual(row["winners"], [self.student.username])
        self.assertEqual(row["progress"], [{
            "student_id": self.student.pk, "moves": 3, "finished_at": row["won_at"],
        }])
        removed = self.client.delete(f"{self.url}students/{self.student.pk}/").json()
        self.assertEqual(removed["assignments"][0]["progress"], [])
        self.assertEqual(self.post(self.url + "students/", student_ids), details)
        self.assertEqual(self.client.delete(f"{self.url}mazes/{board.pk}/").json()["maze_count"], 0)
        self.assertEqual(self.client.get(GROUPS).json()["results"][0]["maze_count"], 0)
        again = self.post(self.url + "mazes/", {"maze_ids": [board.pk]})["assignments"][0]
        self.assertNotEqual(again["id"], assignment.pk)
        self.assertIsNone(again["winner"])
        self.assertEqual(again["progress"], [])
        self.client.delete(f"{self.url}mazes/{board.pk}/")
        self.assertEqual(self.client.delete(f"/api/admin/mazes/{board.pk}/").status_code, 204)
        assignment.refresh_from_db()
        self.assertIsNotNone(assignment.ended_at)
        self.assertEqual(assignment.maze_code, board.code)
        self.assertIsNone(assignment.maze_id)
        self.assertEqual(Progress.objects.get().pk, progress.pk)

    def test_grants_are_idempotent_per_request_and_balance_is_personal(self) -> None:
        other = StudyGroup.objects.create(name="Другая")
        for group in (self.group, other):
            Membership.objects.create(group=group, student=self.student)
        first = {"student_id": self.student.pk, "amount": 5, "request_id": str(uuid4())}
        url = self.url + "steps/"
        self.assertEqual(self.post(url, first)["students"][0]["steps"], 5)
        self.assertEqual(self.post(url, first)["students"][0]["steps"], 5)
        self.post(url, {**first, "amount": 9}, 409)
        other_url = f"{GROUPS}{other.pk}/steps/"
        self.post(other_url, first, 409)
        self.post(other_url, {**first, "request_id": str(uuid4())})
        self.assertEqual(self.client.get(self.url).json()["students"][0]["steps"], 10)
        self.assertEqual(StepGrant.objects.count(), 2)
        self.assertEqual(StepGrant.objects.get(request_id=first["request_id"]).administrator, self.admin)

    def test_grants_validate_membership_activity_amount_and_cap_before_commit(self) -> None:
        url = self.url + "steps/"
        data = {"student_id": self.student.pk, "amount": 1, "request_id": str(uuid4())}
        self.post(url, data, 404)
        Membership.objects.create(group=self.group, student=self.student)
        for changes in (
            {"amount": 0}, {"amount": True}, {"amount": MAX_STEPS + 1},
            {"request_id": "bad"}, {"request_id": True}, {"request_id": 1},
        ):
            self.post(url, {**data, **changes}, 400)
        User.objects.filter(pk=self.student.pk).update(is_active=False)
        self.post(url, data, 404)
        User.objects.filter(pk=self.student.pk).update(is_active=True, role=self.admin.role)
        self.post(url, data, 404)
        User.objects.filter(pk=self.student.pk).update(role=self.student.role)
        StepBalance.objects.create(student=self.student, steps=MAX_STEPS)
        self.post(url, data, 409)
        self.assertFalse(StepGrant.objects.exists())
        self.assertEqual(StepBalance.objects.get().steps, MAX_STEPS)

    def test_group_details_skip_grids_and_visit_history(self) -> None:
        second = User.objects.create_user(username="second", role=self.student.role)
        self.post(self.url + "students/", {"student_ids": [self.student.pk, second.pk]})
        self.post(self.url + "mazes/", {"maze_ids": [maze().pk, maze().pk]})
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        for query in queries.captured_queries:
            self.assertNotIn('"walls"', query["sql"])
            self.assertNotIn('"placements"', query["sql"])
            self.assertNotIn('"visited"', query["sql"])
        summary = self.client.get(GROUPS).json()["results"][0]
        self.assertEqual((summary["student_count"], summary["maze_count"]), (2, 2))

    def test_positions_require_exact_current_assignment_and_current_membership(self) -> None:
        board = maze()
        other = StudyGroup.objects.create(name="Суббота")
        for group in (self.group, other):
            Membership.objects.create(group=group, student=self.student)
            self.post(f"{GROUPS}{group.pk}/mazes/", {"maze_ids": [board.pk]})
        assignment = self.group.assignments.get()
        another = other.assignments.get()
        url = f"{self.url}mazes/{board.pk}/positions/"
        params = {"assignment_id": assignment.pk}
        for invalid in ({}, {"extra": "1", **params}, *(
            {"assignment_id": value} for value in (0, -1, "1.0", "a", "", 2**63, [assignment.pk, another.pk])
        )):
            self.assertEqual(self.client.get(url, invalid).status_code, 400, invalid)
        personal = {**params, "student_id": self.student.pk}
        for value in (0, -1, "1.0", "a", "", " 1", "１", 2**63, [self.student.pk, self.student.pk]):
            self.assertEqual(self.client.get(url, {**params, "student_id": value}).status_code, 400, value)
        self.assertEqual(self.client.get(url, {**params, "student_id": self.admin.pk}).status_code, 404)
        self.assertEqual(self.client.get(url, {**personal, "assignment_id": another.pk}).status_code, 404)
        self.assertEqual(self.client.get(url, {"assignment_id": another.pk}).status_code, 404)
        self.assertEqual(self.client.get(f"{self.url}mazes/{maze().pk}/positions/", params).status_code, 404)
        Progress.objects.create(assignment=another, student=self.student, position=3, moves=5)
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.json(), {
            "group_id": self.group.pk, "group_name": self.group.name, "maze_id": board.pk,
            "assignment_id": assignment.pk, "closed": False, "monsters": [],
            "students": [{
                "id": self.student.pk, "username": "student", "first_name": "Кира", "last_name": "",
                "avatar": self.client.get(self.url).json()["students"][0]["avatar"],
                "position": None, "moves": 0, "finished_at": None, "locked": False, "in_battle": False,
                "respawn_pending": False, "can_view_stats": True,
            }],
        })
        Progress.objects.create(assignment=assignment, student=self.student, position=0, moves=2)
        row = self.client.get(url, params).json()["students"][0]
        self.assertEqual((row["position"], row["moves"]), (0, 2))
        self.group.memberships.all().delete()
        self.assertEqual(self.client.get(url, params).json()["students"], [])
        self.assertEqual(self.client.get(url, personal).status_code, 404)
        self.assertEqual(self.client.delete(f"{self.url}mazes/{board.pk}/").status_code, 200)
        self.assertEqual(self.client.get(url, params).status_code, 404)
        Membership.objects.create(group=self.group, student=self.student)
        new = self.post(self.url + "mazes/", {"maze_ids": [board.pk]})["assignments"][0]
        self.assertEqual(self.client.get(url, params).status_code, 404)
        self.assertEqual(self.client.get(url, personal).status_code, 404)
        restarted = self.client.get(url, {"assignment_id": new["id"]}).json()["students"]
        self.assertIsNone(restarted[0]["position"])

    def test_positions_share_monsters_and_mimics_but_keep_ordinary_chests_personal(self) -> None:
        other = User.objects.create_user(username="other", role=self.student.role)
        self.post(self.url + "students/", {"student_ids": [self.student.pk, other.pk]})
        wolf = MonsterTemplate.objects.create(name="Волк", health=5, coins=1)
        mimic = MonsterTemplate.objects.create(
            name="Мимик", health=5, coins=1, kind="MIMIC",
            drop_item=ItemTemplate.objects.create(name="Зелье", category="CONSUMABLE"),
        )
        inactive = MonsterTemplate.objects.create(name="Паук", health=3, coins=2, is_active=False)
        archived = MonsterTemplate.objects.create(name="Лис", health=3, coins=2, is_active=False, is_archived=True)
        board = maze()
        board.width = board.height = 4
        board.walls = [0] * 16
        board.placements += [
            {"type": "MONSTER", "index": 2, "monster_id": wolf.pk},
            {"type": "MONSTER", "index": 3, "monster_id": wolf.pk},
            {"type": "MONSTER", "index": 4, "monster_id": mimic.pk},
            {"type": "CHEST", "index": 5},
            {"type": "MONSTER", "index": 6, "monster_id": inactive.pk},
            {"type": "MONSTER", "index": 7, "monster_id": archived.pk},
            {"type": "CHEST", "index": 8, "monster_id": mimic.pk},
            {"type": "CHEST", "index": 9, "monster_id": wolf.pk},
            {"type": "CAMP", "index": 10}, {"type": "MERCHANT", "index": 11},
            {"type": "MONSTER", "index": 12, "monster_id": 2**63 - 1},
        ]
        board.save()
        self.post(self.url + "mazes/", {"maze_ids": [board.pk]})
        game = self.group.assignments.get()
        url = f"{self.url}mazes/{board.pk}/positions/"
        params = {"assignment_id": game.pk, "student_id": self.student.pk}
        expected = [
            {"type": "MONSTER", "index": 2, "monster_id": wolf.pk},
            {"type": "MONSTER", "index": 3, "monster_id": wolf.pk},
            {"type": "CHEST", "index": 4, "monster_id": mimic.pk},
            {"type": "CHEST", "index": 5},
            {"type": "CHEST", "index": 8, "monster_id": mimic.pk},
            {"type": "MONSTER", "index": 9, "monster_id": wolf.pk},
        ]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.json()["encounters"], {"student_id": self.student.pk, "objects": [expected[3]]})
        self.assertEqual(response.json()["monsters"], [*expected[:3], *expected[4:]])
        self.assertFalse(Progress.objects.exists())
        query_count = len(queries)
        for query in queries:
            for name in ("walls", "visited", "log"):
                self.assertNotIn(f'"{name}"', query["sql"])
        game.patrols = {"2": {"at": 13, "seen": {"2": 1, "13": 5}, "radius": 4}}
        game.slain = [3, 8]
        game.slain_on = timezone.localdate()
        game.save()
        progress = Progress.objects.create(
            assignment=game, student=self.student, position=13, moves=5, battle={"home": 2},
            log=["Скрытый ход"], visited=[0, 3, 8, 13],
        )
        Progress.objects.create(assignment=game, student=other, position=4, cleared=[2, 3, 4, 5, 8, 9])
        previous = Progress.objects.values().get(pk=progress.pk)
        ordinary = self.client.get(url, {"assignment_id": game.pk}).json()
        self.assertNotIn("encounters", ordinary)
        with self.assertNumQueries(query_count):
            data = self.client.get(url, params).json()
        self.assertEqual(data, {**ordinary, "encounters": {
            "student_id": self.student.pk,
            "objects": [expected[3]],
        }})
        self.assertEqual(data["monsters"], [{**expected[0], "index": 13}, expected[2], expected[5]])
        row = next(student for student in data["students"] if student["id"] == self.student.pk)
        self.assertEqual(row["position"], 13)
        self.assertTrue(row["in_battle"])
        another = self.client.get(url, {**params, "student_id": other.pk}).json()
        self.assertEqual(another["monsters"], ordinary["monsters"])
        self.assertEqual(another["encounters"], {"student_id": other.pk, "objects": []})
        self.assertEqual(Progress.objects.values().get(pk=progress.pk), previous)
        self.assertEqual(Maze.objects.get(pk=board.pk).placements, board.placements)

    def test_positions_match_shared_queue_and_local_closure(self) -> None:
        leader = User.objects.create_user(username="leader", role=self.student.role)
        fallen = User.objects.create_user(username="fallen", role=self.student.role)
        self.post(self.url + "students/", {"student_ids": [self.student.pk, leader.pk, fallen.pk]})
        self.post(self.url + "mazes/", {"maze_ids": [maze().pk, maze().pk]})
        first, second = self.group.assignments.order_by("pk")
        midnight_utc = datetime(2026, 12, 31, 20, tzinfo=UTC)
        first.winner = leader
        first.won_at = midnight_utc - timedelta(minutes=10)
        first.save()
        Progress.objects.create(
            assignment=first, student=leader, position=1, moves=1, finished_at=first.won_at,
        )
        Progress.objects.create(
            assignment=first, student=self.student, position=2, moves=3, battle={"home": 2},
        )
        Progress.objects.create(
            assignment=first, student=fallen, position=3, moves=4, battle={"defeated": True},
        )
        for seconds, closed in ((-1, False), (0, False), (86399, False), (86400, True)):
            moment = midnight_utc + timedelta(seconds=seconds)
            with (
                self.subTest(moment=moment),
                patch("expeditions.group_services.timezone.now", return_value=moment),
                patch("expeditions.game.current_time", return_value=moment),
            ):
                for index, game in enumerate((first, second)):
                    url = f"{self.url}mazes/{game.maze_id}/positions/"
                    data = self.client.get(url, {"assignment_id": game.pk}).json()
                    self.assertEqual(data["closed"], closed and game == first)
                    rows = {r["id"]: r for r in data["students"]}
                    for child in (self.student, leader):
                        summary = game_list(child)["results"][index]
                        self.assertEqual(rows[child.pk]["locked"], summary["locked"])
                    if game == first:
                        self.assertTrue(rows[leader.pk]["finished_at"])
                        self.assertEqual(rows[self.student.pk]["in_battle"], not closed)
                        self.assertFalse(rows[self.student.pk]["respawn_pending"])
                        self.assertFalse(rows[fallen.pk]["in_battle"])
                        self.assertEqual(rows[fallen.pk]["respawn_pending"], not closed)
                        self.assertEqual(rows[fallen.pk]["position"], 3)
                        self.assertEqual(rows[self.student.pk]["position"], 2)

    def test_positions_request_count_is_constant_and_skips_large_fields(self) -> None:
        board = maze()
        self.post(self.url + "mazes/", {"maze_ids": [board.pk]})
        assignment = self.group.assignments.get()
        url = f"{self.url}mazes/{board.pk}/positions/"
        params = {"assignment_id": assignment.pk}
        Membership.objects.create(group=self.group, student=self.student)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200)
        for query in queries:
            for name in ("walls", "visited", "log"):
                self.assertNotIn(f'"{name}"', query["sql"])
        for index in range(10):
            child = User.objects.create_user(username=f"user{index}", role=self.student.role)
            Membership.objects.create(group=self.group, student=child)
            Progress.objects.create(assignment=assignment, student=child, position=1, moves=2)
        with self.assertNumQueries(len(queries)):
            rows = self.client.get(url, params).json()["students"]
        self.assertEqual(len(rows), 11)

    def test_schema_includes_only_group_operations(self) -> None:
        schema = SchemaGenerator().get_schema(public=True)
        assert schema is not None
        models = schema["components"]["schemas"]
        for model in ("GroupRow", "GroupDetail"):
            self.assertTrue(models[model]["properties"]["creator"]["readOnly"])
        self.assertNotIn("creator", models["GroupWrite"]["properties"])
        self.assertNotIn("players", models["GroupWrite"]["properties"])
        self.assertNotIn("players", models["GroupRow"]["properties"])
        self.assertTrue(models["GroupDetail"]["properties"]["players"]["readOnly"])
        paths = schema["paths"]
        self.assertEqual(set(paths[GROUPS]), {"post", "get"})
        self.assertEqual(set(paths[GROUPS + "{id}/"]), {"patch", "get", "delete"})
        for suffix, method in (
            ("mazes/", "post"), ("mazes/{maze_id}/", "delete"),
            ("mazes/{maze_id}/positions/", "get"),
            ("invitations/", "post"), ("invitations/{invitation_id}/", "delete"),
            ("players/", "post"), ("players/{user_id}/", "delete"),
            ("students/", "post"), ("students/{student_id}/", "delete"), ("steps/", "post"),
        ):
            operation = paths[GROUPS + "{id}/" + suffix][method]
            self.assertEqual(operation["security"], [{"jwtAuth": []}])
            self.assertTrue({"200", "401", "403", "404"} <= operation["responses"].keys())


class ConcurrentGrantsTests(RoleTransactionTestCase):
    def test_concurrent_grants_share_a_balance_and_ignore_a_repeated_request(self) -> None:
        admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        student = User.objects.create_user(username="student", role=Role.objects.get(code="STUDENT"))
        first, second = (StudyGroup.objects.create(name=label) for label in ("А", "Б"))
        for group in (first, second):
            Membership.objects.create(group=group, student=student)
        barrier = Barrier(3)

        def send(grant: tuple[int, str, int]) -> int:
            group_id, key, amount = grant
            data = {"student_id": student.pk, "amount": amount, "request_id": key}
            try:
                barrier.wait(timeout=10)
                return bearer_client(admin).post(
                    f"{GROUPS}{group_id}/steps/", data, content_type=JSON
                ).status_code
            finally:
                connections.close_all()

        request = (first.pk, str(uuid4()), 3)
        with ThreadPoolExecutor(max_workers=3) as pool:
            codes = list(pool.map(send, [request, request, (second.pk, str(uuid4()), 5)]))
        self.assertEqual(codes, [200] * 3)
        self.assertEqual(StepBalance.objects.get(student=student).steps, 8)
        self.assertEqual(StepGrant.objects.count(), 2)
