from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from django.db import connections
from django.test import TestCase, skipUnlessDBFeature
from django.utils import timezone

from inventory.models import Inventory
from inventory.starter import STARTER
from maze.models import MazeStatus
from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .group_services import MAX_BALANCE, MAX_STEPS
from .models import (
    Assignment, CodeforcesSync, GroupInvitation, Membership, Progress, StepBalance, StepGrant, StudentStats, StudyGroup,
)
from .test_groups import GROUPS, JSON, maze


def account(name, role):
    return User.objects.create_user(username=name, role=Role.objects.get(code=role))


class GroupGrantTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = account("admin", "ADMIN")
        cls.teacher = account("mentor", "TEACHER")
        cls.student = account("student", "STUDENT")
        cls.group = StudyGroup.objects.create(name="Лес", teacher=cls.teacher)
        cls.other = StudyGroup.objects.create(name="Озеро")
        for group in (cls.group, cls.other):
            Membership.objects.create(group=group, student=cls.student)
        cls.url = f"{GROUPS}{cls.group.pk}/"

    def setUp(self):
        self.client = bearer_client(self.admin)
        self.payload = {"student_id": self.student.pk, "amount": 5, "request_id": str(uuid4())}

    def grant(self, status=200, **changes):
        result = self.client.post(self.url + "steps/", {**self.payload, **changes}, content_type=JSON)
        self.assertEqual(result.status_code, status, result.content)
        if status == 200:
            return result.json()["students"][0]

    def test_gold_granted_before_first_inventory_visit_keeps_starter_items_and_journal(self):
        row = self.client.get(self.url).json()["students"][0]
        self.assertEqual((row["steps"], row["coins"], row["points"]), (0, 0, 0))
        self.assertFalse(Inventory.objects.exists())
        self.assertFalse(StudentStats.objects.exists())
        row = self.grant(resource="COINS")
        self.assertEqual((row["steps"], row["coins"], row["points"]), (0, 5, 0))
        self.assertEqual(self.grant(resource="COINS"), row)
        self.grant(409, resource="POINTS")
        self.grant(409)
        self.assertEqual(self.client.get(f"{GROUPS}{self.other.pk}/").json()["students"], [row])
        inventory = Inventory.objects.get(owner=self.student)
        self.assertCountEqual(inventory.items.values_list("slot", "snapshot"), STARTER)
        self.assertEqual(bearer_client(self.student).get("/api/game/rewards/").json()["coins"], 5)
        self.assertFalse(StudentStats.objects.exists())
        self.assertFalse(StepBalance.objects.exists())
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        grant = StepGrant.objects.get()
        self.assertEqual((grant.group, grant.administrator, grant.student, grant.resource, grant.amount),
                         (None, self.admin, self.student, "COINS", 5))

    def test_points_use_unspent_balance_once_and_invalidate_previous_upgrade(self):
        record = CodeforcesSync.objects.create(student=self.student, handle="student", bonus={"points": 39})
        self.assertEqual(self.client.get(self.url).json()["students"][0]["points"], 3)
        self.assertFalse(StudentStats.objects.exists())
        self.assertEqual(self.grant(resource="POINTS", amount=2)["points"], 5)
        student = bearer_client(self.student)
        url = "/api/game/stats/"
        data = {"stat": "strength", "revision": 0}
        self.assertEqual(student.post(url, data, content_type=JSON).status_code, 409)
        data["revision"] = 1
        self.assertEqual(student.post(url, data, content_type=JSON).json()["points"], 0)
        self.assertEqual(self.grant(resource="POINTS", amount=2)["points"], 0)
        self.assertEqual(self.grant(resource="POINTS", request_id=str(uuid4()))["points"], 5)
        stats = student.get(url).json()
        self.assertEqual((stats["strength"], stats["points"], stats["revision"]), (2, 5, 3))
        self.assertFalse(StepBalance.objects.exists())
        self.assertFalse(Inventory.objects.exists())
        record.refresh_from_db()
        self.assertEqual(record.bonus, {"points": 39})

    def test_previous_step_request_remains_idempotent(self):
        self.assertEqual(self.grant()["steps"], 5)
        self.assertEqual(self.grant(resource="STEPS")["steps"], 5)
        self.grant(409, resource="COINS")
        self.assertEqual(StepGrant.objects.get().resource, "STEPS")

    def test_invalid_or_overflowing_grants_leave_no_journal_or_partial_changes(self):
        for value in ("GOLD", None, True, 1, [], {}):
            self.grant(400, resource=value)
        Inventory.objects.create(owner=self.student, coins=MAX_BALANCE)
        StudentStats.objects.create(student=self.student, points=MAX_BALANCE)
        for resource in ("COINS", "POINTS"):
            for value in (0, True, -1, 0.1, "1", MAX_STEPS + 1):
                self.grant(400, resource=resource, amount=value)
            self.grant(409, resource=resource)
        self.assertFalse(StepGrant.objects.exists())
        self.assertEqual(Inventory.objects.get().coins, MAX_BALANCE)
        stats = StudentStats.objects.get()
        self.assertEqual((stats.points, stats.revision), (MAX_BALANCE, 0))

    def test_grants_require_admin_and_active_group_student(self):
        outsider = account("outsider", "STUDENT")
        User.objects.filter(pk=self.student.pk).update(is_active=False)
        for resource in ("COINS", "POINTS"):
            for user in (self.teacher, outsider):
                response = bearer_client(user).post(
                    self.url + "steps/", {**self.payload, "resource": resource}, content_type=JSON,
                )
                self.assertEqual(response.status_code, 403)
            self.grant(404, resource=resource, student_id=outsider.pk)
            self.grant(404, resource=resource)
        self.assertFalse(StepGrant.objects.exists())

    def test_teacher_cannot_find_changed_roles_or_access_foreign_lists(self):
        client = bearer_client(self.teacher)
        former = account("formerly_student", "STUDENT")
        Membership.objects.create(group=self.group, student=former)
        board = maze(MazeStatus.IN_USE)
        game = Assignment.objects.create(group=self.group, maze=board, winner=former, won_at=timezone.now())
        Progress.objects.create(assignment=game, student=former, position=1, moves=1)
        User.objects.filter(pk=former.pk).update(role=self.teacher.role)
        rows = client.get(GROUPS).json()["results"]
        self.assertEqual([(row["id"], row["student_count"]) for row in rows], [(self.group.pk, 1)])
        self.assertEqual(client.get(GROUPS, {"search": self.other.name}).json()["count"], 0)
        self.assertEqual(client.get(f"{GROUPS}{self.other.pk}/").status_code, 404)
        detail = client.get(self.url).json()
        self.assertEqual([row["id"] for row in detail["students"]], [self.student.pk])
        self.assertIsNone(detail["assignments"][0]["winner"])
        self.assertEqual(detail["assignments"][0]["progress"], [])
        positions = f"{self.url}mazes/{board.pk}/positions/?assignment_id={game.pk}"
        self.assertEqual([row["id"] for row in client.get(positions).json()["students"]], [self.student.pk])
        self.assertEqual(client.get(positions + f"&student_id={former.pk}").status_code, 404)
        self.assertEqual(client.delete(f"{self.url}students/{former.pk}/").status_code, 404)
        self.assertEqual(self.client.get(self.url).json()["assignments"][0]["winner"], former.username)

    def test_teacher_invite_finds_only_active_students_and_no_user_directory(self):
        client = bearer_client(self.teacher)
        target = account("Pilot", "STUDENT")
        disabled = account("sleep", "STUDENT")
        User.objects.filter(pk=disabled.pk).update(is_active=False)
        for user in (self.admin, self.teacher, account("visitor", "GUEST"), disabled):
            self.assertEqual(client.get("/api/admin/users/", {"search": user.username}).status_code, 403)
            response = client.post(self.url + "invitations/", {"username": user.username}, content_type=JSON)
            self.assertEqual(response.status_code, 400)
        self.assertFalse(GroupInvitation.objects.exists())
        response = client.post(self.url + "invitations/", {"username": "@pilot"}, content_type=JSON)
        self.assertEqual(response.json()["invitations"][0]["student"]["id"], target.pk)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentResourceGrantsTests(RoleTransactionTestCase):
    def test_two_groups_and_duplicate_grants_share_one_inventory_and_point_balance(self):
        admin = account("admin", "ADMIN")
        student = account("student", "STUDENT")
        urls = []
        for name in ("А", "Б"):
            group = StudyGroup.objects.create(name=name)
            Membership.objects.create(group=group, student=student)
            urls.append(f"{GROUPS}{group.pk}/steps/")
        barrier = Barrier(3)

        def send(request):
            url, data = request
            try:
                barrier.wait(timeout=10)
                return bearer_client(admin).post(url, data, content_type=JSON).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=3) as pool:
            for resource in ("POINTS", "COINS"):
                data = {"student_id": student.pk, "resource": resource, "amount": 3, "request_id": str(uuid4())}
                first = (urls[0], data)
                other = (urls[1], {**data, "amount": 5, "request_id": str(uuid4())})
                self.assertEqual(list(pool.map(send, [first, first, other])), [200] * 3)
        self.assertEqual(StepGrant.objects.count(), 4)
        self.assertEqual(StudentStats.objects.get().points, 8)
        self.assertEqual(Inventory.objects.get().coins, 8)
        self.assertEqual(Inventory.objects.get().items.count(), len(STARTER))
