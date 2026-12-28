from uuid import uuid4

from django.test import TestCase

from users.models import Role, User
from users.testing import bearer_client

from .models import Assignment, Membership, StepBalance, StepGrant, StudyGroup
from .test_groups import GROUPS, JSON, maze


class GroupPlayerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        roles = {role.code: role for role in Role.objects.all()}
        cls.admin = User.objects.create_user(username="admin", role=roles["ADMIN"])
        cls.teacher = User.objects.create_user(username="mentor", role=roles["TEACHER"])
        cls.guest = User.objects.create_user(username="guest", role=roles["GUEST"])
        cls.student = User.objects.create_user(username="student", role=roles["STUDENT"])
        cls.extra = User.objects.create_user(
            username="Guide", role=roles["TEACHER"], first_name="Ирина", last_name="Зимина",
        )
        cls.manager = User.objects.create_user(username="manager", role=roles["ADMIN"])
        cls.group = StudyGroup.objects.create(name="Лес", teacher=cls.teacher, creator=cls.admin)
        Membership.objects.create(group=cls.group, student=cls.student)
        cls.url = f"{GROUPS}{cls.group.pk}/"
        cls.players = cls.url + "players/"

    def setUp(self):
        self.client = bearer_client(self.teacher)
        self.admin_api = bearer_client(self.admin)

    def test_add_by_handle_is_idempotent_and_does_not_change_students_or_wallets(self):
        StepBalance.objects.create(student=self.extra, steps=42)
        before = self.client.get(self.url).json()
        response = self.client.post(self.players, {"username": "  @gUiDe  "}, content_type=JSON)
        self.assertEqual(response.status_code, 200, response.content)
        person = {"id": self.extra.pk, "username": "Guide", "first_name": "Ирина", "last_name": "Зимина"}
        self.assertEqual(response.json(), {**before, "players": [person]})
        repeated = self.admin_api.post(self.players, {"username": "Guide"}, content_type=JSON)
        self.assertEqual(repeated.json(), response.json())
        self.assertEqual(self.extra.player_groups.get(), self.group)
        self.assertEqual(self.client.get(GROUPS).json()["results"][0]["student_count"], 1)
        self.assertEqual(Membership.objects.get().student_id, self.student.pk)
        grant = {"student_id": self.extra.pk, "amount": 5, "request_id": str(uuid4())}
        self.assertEqual(self.admin_api.post(self.url + "steps/", grant, content_type=JSON).status_code, 404)
        self.assertFalse(StepGrant.objects.exists())
        self.assertEqual(self.admin_api.delete(f"{self.players}{self.extra.pk}/").json(), before)
        self.assertEqual(self.client.delete(f"{self.players}{self.extra.pk}/").status_code, 404)
        self.assertEqual(StepBalance.objects.get().steps, 42)

    def test_playing_does_not_grant_teacher_management_or_directory_access(self):
        self.group.players.add(self.extra)
        other = bearer_client(self.extra)
        self.assertEqual(other.get(GROUPS).json()["count"], 0)
        self.assertEqual(other.get(self.url).status_code, 404)
        self.assertEqual(other.patch(self.url, {"name": "Другая"}, content_type=JSON).status_code, 404)
        self.assertEqual(other.delete(f"{self.players}{self.extra.pk}/").status_code, 404)
        data = {"username": self.manager.username}
        self.assertEqual(other.post(self.players, data, content_type=JSON).status_code, 404)
        self.assertEqual(other.post(self.players, {"username": "unknown"}, content_type=JSON).status_code, 404)
        self.assertEqual(self.client.get("/api/admin/users/").status_code, 403)
        self.assertEqual(self.client.get(self.players).status_code, 405)
        response = self.admin_api.post(self.players, data, content_type=JSON)
        self.assertCountEqual([row["id"] for row in response.json()["players"]], [self.extra.pk, self.manager.pk])
        response = self.client.delete(f"{self.players}{self.manager.pk}/")
        self.assertEqual([row["id"] for row in response.json()["players"]], [self.extra.pk])

    def test_forbidden_targets_are_indistinguishable_and_automatic_access_is_separate(self):
        User.objects.filter(pk=self.extra.pk).update(is_active=False)
        errors = []
        for handle in ("unknown", self.student.username, self.guest.username, self.extra.username):
            reply = self.client.post(self.players, {"username": handle}, content_type=JSON)
            self.assertEqual(reply.status_code, 400)
            errors.append(reply.json())
        self.assertTrue(all(error == errors[0] for error in errors))
        for data in ({}, {"username": 7}, {"username": "@"}, {"username": "manager", "role": "ADMIN"}):
            self.assertEqual(self.client.post(self.players, data, content_type=JSON).status_code, 400)
        for user in (self.teacher, self.admin):
            response = self.client.post(self.players, {"username": user.username}, content_type=JSON)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.admin_api.delete(f"{self.players}{user.pk}/").status_code, 404)
        self.assertFalse(self.group.players.exists())
        self.group.players.add(self.extra, self.guest, self.student, self.teacher, self.admin)
        self.assertEqual(self.admin_api.get(self.url).json()["players"], [])

    def test_appointing_a_player_as_teacher_does_not_leave_a_hidden_extra_grant(self):
        self.group.players.add(self.extra)
        for user in (self.extra, self.teacher):
            result = self.admin_api.patch(self.url, {"teacher_id": user.pk}, content_type=JSON)
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual(result.json()["players"], [])
        self.assertFalse(self.group.players.exists())

    def test_removing_an_assignment_ends_only_its_personal_copies(self):
        board = maze()
        other = StudyGroup.objects.create(name="Озеро", teacher=self.teacher)
        for group in (self.group, other):
            url = f"{GROUPS}{group.pk}/mazes/"
            response = self.admin_api.post(url, {"maze_ids": [board.pk]}, content_type=JSON)
            self.assertEqual(response.status_code, 200, response.content)
            Assignment.objects.create(
                maze=board, maze_code=board.code, private_owner=self.teacher, private_source=group.assignments.get(),
            )
        self.assertEqual(self.admin_api.delete(f"{self.url}mazes/{board.pk}/").status_code, 200)
        source = self.group.assignments.get()
        self.assertIsNotNone(source.ended_at)
        self.assertEqual(source.personal_copies.get().ended_at, source.ended_at)
        self.assertIsNone(other.assignments.get().personal_copies.get().ended_at)
