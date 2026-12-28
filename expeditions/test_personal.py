from django.test import TestCase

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
        self.group = StudyGroup.objects.create(name="Поход", teacher=self.teacher, allow_squads=True)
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
        self.assertEqual([row["id"] for row in self.ok(self.client.get(GAMES))["results"]], [self.maze.pk])
        self.assertEqual(len(self.ok(self.staff.get(GAMES))["results"]), 2)
        self.assertEqual(self.ok(self.pupil.get(GAMES))["results"], [])
        self.assertEqual(start(self.client, other).status_code, 404)
        self.assertEqual(start(self.staff, Maze.objects.get(status="DRAFT")).status_code, 404)
        state = self.ok(self.client.get(path(self.maze)))
        self.assertFalse(state["started"] or state["camp_pending"])
        self.assertFalse(Assignment.objects.exists())
        assign_mazes(self.group, [other.pk])
        self.ok(start(self.client, other))
        self.assertEqual(self.client.get(GAMES + "invitations/").status_code, 403)
        self.assertEqual(self.client.post(path(other) + "squad/", {}, content_type=JSON).status_code, 403)
        self.assertEqual(Membership.objects.count(), 1)
        private = self.teacher.private_games.get()
        self.assertEqual(self.pupil.get(path(private)).status_code, 404)
        private.progress.update(battle={"health": 2})
        self.assertTrue(in_combat(self.teacher.pk))
        unassign_maze(self.group, other.pk)
        self.assertFalse(in_combat(self.teacher.pk))
        self.assertEqual(self.client.get(path(other)).status_code, 404)
        other.refresh_from_db()
        self.assertEqual(other.status, MazeStatus.READY)

    def test_staff_finish_first_changes_neither_group_timer_nor_students_positions(self):
        assign_mazes(self.group, [self.maze.pk])
        shared = self.group.assignments.get()
        before = self.ok(start(self.pupil, shared))
        self.assertEqual(before["squad"]["cellmates"], [])
        for client in (self.client, self.staff):
            with self.subTest(role="teacher" if client == self.client else "admin"):
                state = self.ok(start(client, self.maze))
                self.assertNotIn("squad", state)
                self.assertEqual(self.ok(start(client, self.maze))["steps"], 11)
                self.assertTrue(self.ok(move(client, self.maze, "RIGHT"))["camp_pending"])
                self.assertEqual(self.ok(client.get(GAMES))["camp_assignment_id"], self.maze.pk)
                self.assertEqual(self.ok(camp_answer(client, self.maze, 1))["checkpoint"], 1)
                final = self.ok(move(client, self.maze, "RIGHT", 2))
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

    def test_edit_keeps_started_layout_but_new_players_get_the_latest_version(self):
        self.ok(start(self.client, self.maze))
        self.assertEqual(self.ok(self.client.get(self.url))["status"], "READY")
        saved = self.ok(self.client.put(self.url, {**READY, "name": "Башня 2", "revision": 1}, content_type=JSON))
        self.assertEqual(saved["path_length"], 3)
        row = self.ok(self.client.get(GAMES))["results"][0]
        self.assertEqual((row["name"], row["path_length"]), ("Башня 2", 2))
        self.assertEqual(self.ok(move(self.client, self.maze, "RIGHT"))["cell"], "CAMP")
        self.ok(start(self.staff, self.maze))
        self.assertEqual(self.ok(move(self.staff, self.maze, "RIGHT"))["cell"], "EMPTY")
        self.assertEqual(self.client.delete(self.url + "?revision=2").status_code, 204)
        self.assertFalse(Assignment.objects.filter(ended_at=None).exists())
        self.assertEqual(self.ok(self.client.get(GAMES))["results"], [])
        self.assertEqual(Progress.objects.count(), 2)
