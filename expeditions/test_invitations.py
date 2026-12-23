from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from django.db import connections
from django.test import Client, TestCase, skipUnlessDBFeature

from maze.models import MazeStatus
from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .models import GroupInvitation, Membership, StudyGroup
from .test_groups import GROUPS, JSON, maze

INBOX = "/api/game/invitations/"


def person(user: User) -> dict:
    return {name: getattr(user, name) for name in ("id", "username", "first_name", "last_name")}


class GroupTeacherTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        cls.teacher = User.objects.create_user(
            username="mentor", first_name="Анна", last_name="Долина", role=Role.objects.get(code="TEACHER"),
        )
        cls.other = User.objects.create_user(username="other", role=cls.teacher.role)
        cls.student = User.objects.create_user(
            username="Pilot", first_name="Иван", last_name="Петров", role=Role.objects.get(code="STUDENT"),
        )
        cls.neighbor = User.objects.create_user(username="neighbor", role=cls.student.role)
        cls.group = StudyGroup.objects.create(name="Суббота", teacher=cls.teacher)
        cls.url = f"{GROUPS}{cls.group.pk}/"
        cls.invites = cls.url + "invitations/"

    def setUp(self):
        self.client = bearer_client(self.teacher)
        self.manager = bearer_client(self.admin)
        self.pupil = bearer_client(self.student)

    def invite(self) -> int:
        result = self.client.post(self.invites, {"username": " @pilot "}, content_type=JSON)
        self.assertEqual(result.status_code, 200, result.content)
        [invitation] = result.json()["invitations"]
        self.assertEqual(invitation, {"id": invitation["id"], "student": person(self.student)})
        self.assertEqual(result.json()["students"], [])
        return invitation["id"]

    def test_create_and_transfer_with_teacher_only_patch(self):
        response = self.client.post(GROUPS, {"name": "Утро"}, content_type=JSON)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["teacher"], person(self.teacher))
        self.assertEqual(response.json()["creator"], person(self.teacher))
        url = f"{GROUPS}{response.json()['id']}/"
        created = self.manager.post(GROUPS, {"name": "День", "teacher_id": self.other.pk}, content_type=JSON)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["teacher"], person(self.other))
        self.assertEqual(created.json()["creator"], person(self.admin))
        self.assertEqual(self.manager.get(GROUPS).json()["count"], 3)
        self.assertEqual(self.client.get(GROUPS).json()["count"], 2)
        self.assertEqual(self.client.get(GROUPS).json()["results"][0]["teacher"], person(self.teacher))
        changed = self.client.patch(url, {"name": "Раннее утро"}, content_type=JSON)
        self.assertEqual(changed.json()["teacher"], person(self.teacher))
        self.assertEqual(changed.json()["name"], "Раннее утро")
        for value in (None, self.other.pk, self.teacher.pk):
            payload = {"teacher_id": value}
            self.assertEqual(self.client.patch(url, payload, content_type=JSON).status_code, 403)
            self.assertEqual(self.client.post(GROUPS, {"name": "Ночь", **payload}, content_type=JSON).status_code, 403)
        for invalid in (self.admin.pk, self.student.pk, True, 0, "1", 2**63, 2**63 - 1):
            result = self.manager.patch(url, {"name": "Подмена", "teacher_id": invalid}, content_type=JSON)
            self.assertEqual(result.status_code, 400)
        self.assertEqual(self.client.get(url).json(), changed.json())
        reassigned = self.manager.patch(url, {"teacher_id": self.other.pk}, content_type=JSON).json()
        self.assertEqual(reassigned, {**changed.json(), "teacher": person(self.other)})
        self.assertEqual(self.client.get(url).status_code, 404)
        new_teacher = bearer_client(self.other)
        self.assertEqual(new_teacher.get(url).json()["creator"], person(self.teacher))
        [row] = new_teacher.get(GROUPS, {"search": "утро"}).json()["results"]
        self.assertEqual(row["creator"], person(self.teacher))
        self.assertEqual(row["teacher"], person(self.other))
        cleared = self.manager.patch(url, {"teacher_id": None}, content_type=JSON)
        self.assertIsNone(cleared.json()["teacher"])
        self.assertEqual(cleared.json()["creator"], person(self.teacher))
        self.assertEqual(bearer_client(self.other).get(url).status_code, 404)
        self.assertEqual(self.client.get(GROUPS, {"search": "утро"}).json()["count"], 0)
        User.objects.filter(pk=self.other.pk).update(is_active=False)
        self.assertEqual(self.manager.patch(url, {"teacher_id": self.other.pk}, content_type=JSON).status_code, 400)

    def test_squad_permission_is_local_to_a_group_and_editable_by_its_teacher_or_admin(self):
        create = {"name": "Поход", "allow_squads": True}
        response = self.client.post(GROUPS, create, content_type=JSON)
        self.assertEqual(response.status_code, 201)
        self.assertIs(response.json()["allow_squads"], True)
        self.assertEqual(response.json()["teacher"], person(self.teacher))
        url = f"{GROUPS}{response.json()['id']}/"
        self.assertEqual([row["allow_squads"] for row in self.client.get(GROUPS).json()["results"]], [True, False])
        change = {"allow_squads": False}
        self.assertEqual(bearer_client(self.other).patch(url, change, content_type=JSON).status_code, 404)
        self.assertEqual(self.pupil.patch(url, change, content_type=JSON).status_code, 403)
        for invalid in (1, 0, None, "true", "false", []):
            with self.subTest(value=invalid):
                result = self.manager.patch(url, {"allow_squads": invalid}, content_type=JSON)
                self.assertEqual(result.status_code, 400)
                self.assertIn("allow_squads", result.json())
        self.assertIs(self.manager.patch(url, {"name": "Маршрут"}, content_type=JSON).json()["allow_squads"], True)
        disabled = self.client.patch(url, change, content_type=JSON)
        self.assertEqual(disabled.status_code, 200)
        self.assertIs(self.manager.get(url).json()["allow_squads"], False)
        enabled = self.manager.patch(url, {"allow_squads": True}, content_type=JSON)
        self.assertEqual(enabled.status_code, 200)
        self.assertIs(self.client.get(url).json()["allow_squads"], True)
        self.assertIs(self.client.get(self.url).json()["allow_squads"], False)

    def test_group_creator_cannot_be_forged_or_inferred_from_teacher(self):
        for field in ("creator", "creator_id"):
            data = {"name": "Подмена", field: self.other.pk}
            self.assertEqual(self.manager.post(GROUPS, data, content_type=JSON).status_code, 400)
            self.assertEqual(self.manager.patch(self.url, data, content_type=JSON).status_code, 400)
        self.assertIsNone(self.client.get(self.url).json()["creator"])
        changed = self.manager.patch(self.url, {"teacher_id": self.other.pk}, content_type=JSON)
        self.assertIsNone(changed.json()["creator"])

    def test_teacher_can_grant_steps_only_in_own_group_and_cannot_add_students_directly(self):
        other = bearer_client(self.other)
        self.assertEqual(other.get(GROUPS).json(), {"count": 0, "results": []})
        self.assertEqual(other.get(self.url).status_code, 404)
        self.assertEqual(other.patch(self.url, {"name": "Другая"}, content_type=JSON).status_code, 404)
        self.assertEqual(other.delete(self.url).status_code, 404)
        invite = {"username": self.student.username}
        self.assertEqual(other.post(self.invites, invite, content_type=JSON).status_code, 404)
        self.assertEqual(self.manager.post(self.invites, invite, content_type=JSON).status_code, 403)
        students = {"student_ids": [self.student.pk]}
        self.assertEqual(self.client.post(self.url + "students/", students, content_type=JSON).status_code, 403)
        self.assertFalse(Membership.objects.exists())
        self.manager.post(self.url + "students/", students, content_type=JSON)
        grant = {"student_id": self.student.pk, "amount": 3, "request_id": str(uuid4())}
        self.assertEqual(other.post(self.url + "steps/", grant, content_type=JSON).status_code, 404)
        self.assertEqual(self.client.post(self.url + "steps/", grant, content_type=JSON).status_code, 200)
        self.assertEqual(self.client.get(self.url).json()["students"][0]["steps"], 3)
        removal = f"{self.url}students/{self.student.pk}/"
        self.assertEqual(other.delete(removal).status_code, 404)
        self.assertEqual(self.client.delete(removal).json()["students"], [])
        self.assertEqual(self.client.delete(self.url).status_code, 204)

    def test_only_own_mazes_or_active_assignments_in_this_group(self):
        own, foreign = maze(), maze()
        own.owner = self.teacher
        own.save(update_fields=["owner"])
        foreign.owner = self.other
        foreign.save(update_fields=["owner"])
        route = self.url + "mazes/"
        batch = {"maze_ids": [own.pk, foreign.pk]}
        self.assertEqual(self.client.post(route, batch, content_type=JSON).status_code, 400)
        self.assertFalse(self.group.assignments.exists())
        self.assertEqual(self.manager.post(route, {"maze_ids": [foreign.pk]}, content_type=JSON).status_code, 200)
        assigned = self.client.post(route, batch, content_type=JSON)
        self.assertEqual(assigned.status_code, 200)
        self.assertEqual(assigned.json()["maze_count"], 2)
        another = StudyGroup.objects.create(name="Новая", teacher=self.teacher)
        other_route = f"{GROUPS}{another.pk}/mazes/"
        self.assertEqual(self.client.post(other_route, batch, content_type=JSON).status_code, 400)
        outsider = bearer_client(self.other)
        self.assertEqual(outsider.post(route, batch, content_type=JSON).status_code, 404)
        detail = f"{route}{foreign.pk}/"
        params = {"assignment_id": self.group.assignments.get(maze=foreign).pk}
        self.assertEqual(outsider.get(detail + "positions/", params).status_code, 404)
        self.assertEqual(self.client.get(detail + "positions/", params).status_code, 200)
        self.assertEqual(outsider.delete(detail).status_code, 404)
        self.assertEqual(self.client.delete(detail).status_code, 200)
        foreign.refresh_from_db()
        self.assertEqual((foreign.status, foreign.owner_id), (MazeStatus.READY, self.other.pk))
        self.assertEqual(self.client.post(route, batch, content_type=JSON).status_code, 400)

    def test_invitation_idempotence_privacy_and_acceptance(self):
        self.group.creator = self.admin
        self.group.save(update_fields=["creator"])
        pk = self.invite()
        self.assertEqual(self.invite(), pk)
        self.assertEqual(GroupInvitation.objects.count(), 1)
        self.assertFalse(Membership.objects.exists())
        inbox = self.pupil.get(INBOX)
        self.assertEqual(inbox.json(), [{
            "id": pk, "group_id": self.group.pk, "group_name": self.group.name, "teacher": person(self.teacher),
        }])
        self.assertIn("no-store", inbox.headers["Cache-Control"])
        route = f"{INBOX}{pk}/"
        neighbor = bearer_client(self.neighbor)
        self.assertEqual(neighbor.get(INBOX).json(), [])
        self.assertEqual(neighbor.post(route, {"accept": True}, content_type=JSON).status_code, 404)
        for client, status in ((Client(), 401), (self.client, 403), (self.manager, 403)):
            self.assertEqual(client.get(INBOX).status_code, status)
            self.assertEqual(client.post(route, {"accept": True}, content_type=JSON).status_code, status)
        for invalid in ({}, {"accept": "true"}, {"accept": 1}, {"accept": None}, {"accept": True, "student_id": 1}):
            self.assertEqual(self.pupil.post(route, invalid, content_type=JSON).status_code, 400)
        self.assertFalse(Membership.objects.exists())
        accepted = self.pupil.post(route, {"accept": True}, content_type=JSON)
        self.assertEqual((accepted.status_code, accepted.content), (204, b""))
        self.assertEqual(self.pupil.post(route, {"accept": False}, content_type=JSON).status_code, 404)
        self.assertEqual(self.pupil.get(INBOX).json(), [])
        self.assertEqual(self.client.get(self.url).json()["invitations"], [])
        self.assertEqual(Membership.objects.get().student, self.student)
        self.assertEqual(self.client.post(self.invites, {"username": "pilot"}, content_type=JSON).status_code, 409)

    def test_reject_cancel_then_admin_adds_directly(self):
        first = self.invite()
        self.assertEqual(self.pupil.post(f"{INBOX}{first}/", {"accept": False}, content_type=JSON).status_code, 204)
        self.assertFalse(Membership.objects.exists())
        second = self.invite()
        self.assertNotEqual(first, second)
        url = f"{self.invites}{second}/"
        self.assertEqual(bearer_client(self.other).delete(url).status_code, 404)
        self.assertEqual(self.client.delete(url).json()["invitations"], [])
        self.assertEqual(self.client.delete(url).status_code, 404)
        third = self.invite()
        added = self.manager.post(self.url + "students/", {"student_ids": [self.student.pk]}, content_type=JSON)
        self.assertEqual(added.json()["invitations"], [])
        for pk in (first, second, third):
            self.assertEqual(self.pupil.post(f"{INBOX}{pk}/", {"accept": True}, content_type=JSON).status_code, 404)
        self.assertFalse(GroupInvitation.objects.exists())
        self.assertEqual(Membership.objects.count(), 1)

    def test_invalid_handles_and_changed_roles_revoke_access(self):
        User.objects.filter(pk=self.neighbor.pk).update(is_active=False)
        for value in (True, 123, "", "@", "missing", self.teacher.username, self.neighbor.username):
            response = self.client.post(self.invites, {"username": value}, content_type=JSON)
            self.assertEqual(response.status_code, 400)
        self.assertFalse(GroupInvitation.objects.exists())
        for actor, action, reversal in (
            (self.student, "make-teacher", "make-student"),
            (self.student, "block", "unblock"),
            (self.teacher, "make-student", "make-teacher"),
            (self.teacher, "block", "unblock"),
        ):
            with self.subTest(user=actor.username, action=action):
                pk = self.invite()
                for command in (action, reversal):
                    response = self.manager.post(f"/api/admin/users/{actor.pk}/{command}/")
                    self.assertEqual(response.status_code, 204, response.content)
                self.assertFalse(GroupInvitation.objects.exists())
                actor.refresh_from_db()
                self.client = bearer_client(self.teacher)
                self.pupil = bearer_client(self.student)
                self.assertEqual(self.pupil.post(f"{INBOX}{pk}/", {"accept": True}, content_type=JSON).status_code, 404)
                if actor == self.teacher:
                    self.assertIsNone(self.manager.get(self.url).json()["teacher"])
                    self.assertEqual(self.client.get(self.url).status_code, 404)
                    self.manager.patch(self.url, {"teacher_id": self.teacher.pk}, content_type=JSON)

    def test_transfer_or_delete_invalidates_pending_invitations(self):
        pk = self.invite()
        self.manager.patch(self.url, {"teacher_id": self.teacher.pk}, content_type=JSON)
        self.assertEqual(self.pupil.get(INBOX).json()[0]["id"], pk)
        for teacher in (self.other, self.teacher):
            result = self.manager.patch(self.url, {"teacher_id": teacher.pk}, content_type=JSON)
            self.assertEqual(result.json()["invitations"], [])
        self.assertEqual(self.pupil.get(INBOX).json(), [])
        self.assertEqual(self.pupil.post(f"{INBOX}{pk}/", {"accept": True}, content_type=JSON).status_code, 404)
        self.invite()
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertFalse(GroupInvitation.objects.exists())
        self.assertFalse(Membership.objects.exists())


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentInvitationsTests(RoleTransactionTestCase):
    def test_double_accept_creates_only_one_membership(self):
        teacher = User.objects.create_user(username="teacher", role=Role.objects.get(code="TEACHER"))
        student = User.objects.create_user(username="student", role=Role.objects.get(code="STUDENT"))
        group = StudyGroup.objects.create(name="Раз", teacher=teacher)
        invitation = GroupInvitation.objects.create(group=group, teacher=teacher, student=student)
        barrier = Barrier(2, timeout=10)

        def accept():
            try:
                client = bearer_client(student)
                barrier.wait()
                return client.post(f"{INBOX}{invitation.pk}/", {"accept": True}, content_type=JSON).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: accept(), range(2)))
        self.assertCountEqual(results, [204, 404])
        self.assertEqual(Membership.objects.count(), 1)
        self.assertFalse(GroupInvitation.objects.exists())
