from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from inventory.services import in_combat
from maze.models import Maze, MazeStatus
from maze.tests import DRAFT, JSON, MAZES, READY, START
from users.models import Role, User
from users.testing import bearer_client

from .group_services import assign_mazes, unassign_maze
from .models import Assignment, AssignmentWin, Membership, Progress, StepBalance, StudyGroup
from .test_game import GAMES, camp_answer, move, path, start, student


class PersonalGameTests(TestCase):
    def setUp(self):
        self.teacher = User.objects.create_user(username="teacher", role=Role.objects.get(code="TEACHER"))
        self.admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        self.group = StudyGroup.objects.create(name="Поход", teacher=self.teacher, creator=self.admin, allow_squads=True)
        self.child = student("pupil", self.group, steps=10)
        self.client = bearer_client(self.teacher)
        self.staff = bearer_client(self.admin)
        self.pupil = bearer_client(self.child)
        self.layout = {**READY, "name": "Башня", "objects": [
            START, {"type": "CAMP", "index": 1}, {"type": "FINISH", "index": 2},
        ]}
        self.create(self.staff, DRAFT)
        self.maze = self.create(self.client, self.layout)
        self.url = f"{MAZES}{self.maze.pk}/"
        for user in (self.admin, self.teacher):
            StepBalance.objects.create(student=user, steps=10)

    def create(self, client, data):
        response = client.post(MAZES, data, content_type=JSON)
        self.assertEqual(response.status_code, 201, response.content)
        return Maze.objects.get(pk=response.json()["id"])

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_personal_access_uses_current_role_and_assignment_without_creating_memberships(self):
        other = self.create(self.staff, READY)
        self.assertEqual(self.ok(self.client.get(GAMES))["results"], [])
        self.assertEqual(self.ok(self.staff.get(GAMES))["results"], [])
        self.assertEqual(self.ok(self.pupil.get(GAMES))["results"], [])
        self.assertEqual(start(self.client, other).status_code, 404)
        self.assertEqual(start(self.staff, Maze.objects.get(status="DRAFT")).status_code, 404)
        assign_mazes(self.group, [other.pk])
        shared = self.group.assignments.get()
        state = self.ok(self.client.get(path(shared)))
        self.assertEqual((state["id"], state["group_id"], state["group_name"]), (shared.pk, self.group.pk, "Поход"))
        self.assertTrue(state["can_manage"])
        self.assertFalse(state["started"] or state["camp_pending"])
        self.assertFalse(self.teacher.private_games.exists())
        self.ok(start(self.client, shared))
        self.assertEqual(self.client.get(GAMES + "invitations/").status_code, 403)
        self.assertEqual(self.client.post(path(shared) + "squad/", {}, content_type=JSON).status_code, 403)
        self.assertEqual(Membership.objects.count(), 1)
        private = self.teacher.private_games.get()
        self.assertEqual(self.pupil.get(path(private)).status_code, 404)
        private.progress.update(battle={"health": 2})
        self.assertTrue(in_combat(self.teacher.pk))
        unassign_maze(self.group, other.pk)
        self.assertFalse(in_combat(self.teacher.pk))
        self.assertEqual(self.client.get(path(shared)).status_code, 404)
        other.refresh_from_db()
        self.assertEqual(other.status, MazeStatus.READY)

    def test_staff_finish_first_changes_neither_group_timer_nor_students_positions(self):
        assign_mazes(self.group, [self.maze.pk])
        shared = self.group.assignments.get()
        before = self.ok(start(self.pupil, shared))
        self.assertEqual(before["squad"]["cellmates"], [])
        for client in (self.client, self.staff):
            with self.subTest(role="teacher" if client == self.client else "admin"):
                state = self.ok(start(client, shared))
                self.assertNotIn("squad", state)
                self.assertEqual(self.ok(start(client, shared))["steps"], 11)
                self.assertTrue(self.ok(move(client, shared, "RIGHT"))["camp_pending"])
                self.assertEqual(self.ok(client.get(GAMES))["camp_assignment_id"], shared.pk)
                self.assertEqual(self.ok(camp_answer(client, shared, 1))["checkpoint"], 1)
                final = self.ok(move(client, shared, "RIGHT", 2))
                self.assertEqual(final["event"], "FINISH")
                self.assertIsNotNone(final["finished_at"])
                self.assertEqual(final["winners"], [])
                self.assertIsNone(final["closes_at"])
                self.assertEqual(self.ok(client.get(GAMES))["results"][0]["moves"], 2)
        self.assertEqual(self.ok(self.pupil.get(path(shared))), before)
        self.assertFalse(AssignmentWin.objects.exists())
        shared.refresh_from_db()
        self.assertIsNone(shared.won_at)
        self.assertEqual(shared.patrol_turn, 0)
        self.assertEqual(list(shared.progress.values_list("student_id", flat=True)), [self.child.pk])
        self.ok(move(self.pupil, shared, "RIGHT"))
        self.ok(camp_answer(self.pupil, shared, 1))
        final = self.ok(move(self.pupil, shared, "RIGHT", 2))
        self.assertEqual(final["winners"], [self.child.username])
        self.assertIsNotNone(final["closes_at"])
        self.assertEqual(AssignmentWin.objects.get().student_id, self.child.pk)

    def test_personal_access_by_handle_is_revocable_and_does_not_allow_management(self):
        from .test_groups import GROUPS

        url = f"{GROUPS}{self.group.pk}/"
        extra = User.objects.create_user(username="other", role=self.teacher.role)
        outsider = bearer_client(extra)
        assign_mazes(self.group, [self.maze.pk])
        shared = self.group.assignments.get()
        self.assertEqual(start(outsider, shared).status_code, 404)
        self.ok(self.client.post(url + "players/", {"username": extra.username}, content_type=JSON))
        self.assertFalse(self.ok(outsider.get(GAMES))["results"][0]["can_manage"])
        self.assertEqual(outsider.get(url).status_code, 404)
        self.ok(start(outsider, shared))
        self.assertTrue(self.ok(move(outsider, shared, "RIGHT"))["camp_pending"])
        self.ok(self.client.delete(url + f"players/{extra.pk}/"))
        self.assertEqual(outsider.get(path(shared)).status_code, 404)
        self.assertEqual(camp_answer(outsider, shared, 1).status_code, 404)
        self.assertEqual(self.ok(outsider.get(GAMES)), {"results": [], "steps": 0})
        self.group.players.add(extra)
        self.assertTrue(self.ok(outsider.get(path(shared)))["camp_pending"])
        self.assertEqual(self.ok(camp_answer(outsider, shared, 1))["checkpoint"], 1)
        self.assertEqual(self.group.memberships.count(), 1)

    def test_queue_uses_group_timer_and_same_layout_has_separate_progress(self):
        other = self.create(self.staff, READY)
        second = StudyGroup.objects.create(name="Другая", creator=self.teacher)
        assign_mazes(self.group, [self.maze.pk, other.pk])
        assign_mazes(second, [self.maze.pk])
        first, later = self.group.assignments.order_by("pk")
        parallel = second.assignments.get()
        rows = self.ok(self.client.get(GAMES))["results"]
        self.assertEqual([(r["id"], r["locked"], r["can_manage"]) for r in rows], [
            (first.pk, False, True), (later.pk, True, True), (parallel.pk, False, False),
        ])
        self.assertEqual(start(self.client, later).status_code, 409)
        self.assertEqual(start(self.staff, parallel).status_code, 404)
        self.ok(start(self.client, first))
        self.ok(move(self.client, first, "RIGHT"))
        self.ok(camp_answer(self.client, first, 1))
        self.ok(move(self.client, first, "RIGHT", 2))
        self.assertEqual(start(self.client, later).status_code, 409)
        self.assertEqual(self.ok(start(self.client, parallel))["moves"], 0)
        self.assertEqual(self.teacher.private_games.count(), 2)
        first.won_at = timezone.now() - timedelta(days=3)
        first.save(update_fields=["won_at"])
        rows = self.ok(self.client.get(GAMES))["results"]
        self.assertTrue(rows[0]["closed"])
        self.assertFalse(rows[1]["locked"] or rows[2]["closed"])
        self.assertEqual(start(self.client, first).status_code, 409)
        self.ok(start(self.client, later))

    def test_existing_private_game_reused_once_preserves_layout_and_progress(self):
        # Старая версия запускала игру по карте ещё до назначения в группу.
        old = Assignment.objects.create(private_owner=self.teacher, maze=self.maze, maze_code=self.maze.code)
        Progress.objects.create(student=self.teacher, assignment=old, position=0, visited=[0], moves=3)
        saved = self.ok(self.client.put(self.url, {**READY, "name": "Башня 2", "revision": 1}, content_type=JSON))
        self.assertEqual(saved["path_length"], 3)
        assign_mazes(self.group, [self.maze.pk])
        shared = self.group.assignments.get()
        state = self.ok(start(self.client, shared))
        self.assertEqual((state["moves"], state["steps"]), (3, 10))
        row = self.ok(self.client.get(GAMES))["results"][0]
        self.assertEqual((row["name"], row["path_length"]), ("Башня 2", 2))
        self.assertEqual(self.ok(move(self.client, shared, "RIGHT", 3))["cell"], "CAMP")
        self.ok(start(self.staff, shared))
        self.assertEqual(self.ok(move(self.staff, shared, "RIGHT"))["cell"], "EMPTY")
        old.refresh_from_db()
        self.assertEqual(old.private_source_id, shared.pk)
        unassign_maze(self.group, self.maze.pk)
        self.assertFalse(Assignment.objects.filter(ended_at=None).exists())
        self.assertEqual(self.ok(self.client.get(GAMES))["results"], [])
        self.assertEqual(Progress.objects.count(), 2)
