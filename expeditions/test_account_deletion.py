from uuid import uuid4

from django.test import TestCase
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from inventory.models import Inventory
from users.models import Role, User
from users.testing import bearer_client

from .models import Assignment, GroupInvitation, Membership, Progress, StepGrant, StudyGroup
from .test_game import assign, move, student
from .test_groups import maze


class AccountDeletionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        cls.teacher = User.objects.create_user(username="guide", role=Role.objects.get(code="TEACHER"))
        cls.group = StudyGroup.objects.create(name="Север", teacher=cls.teacher, creator=cls.teacher)
        cls.winner = student("fox", cls.group, steps=1)
        cls.other = student("owl", cls.group, steps=2)
        board = maze("IN_USE")
        board.owner = cls.teacher
        board.save(update_fields=["owner"])
        cls.assignment = assign(cls.group, board)
        cls.grant = StepGrant.objects.create(
            request_id=uuid4(), student=cls.winner, group=cls.group, amount=1, administrator=cls.admin,
        )

    def delete_account(self, user: User, status=204):
        result = bearer_client(self.admin).post(
            f"/api/admin/users/{user.pk}/delete/",
            {"username": user.username, "role": user.role.code, "registration_status": user.registration_status},
            content_type="application/json",
        )
        self.assertEqual(result.status_code, status, result.content)

    def test_winner_disappears_but_map_keeps_its_deadline_and_other_players(self):
        first = move(bearer_client(self.winner), self.assignment, "RIGHT").json()
        self.assertEqual(first["winner"], "fox")
        self.assertIsNotNone(first["won_at"])
        self.assertTrue(Inventory.objects.filter(owner=self.winner).exists())
        self.delete_account(self.winner)
        self.assertFalse(Inventory.objects.filter(owner=self.winner).exists())
        self.assertFalse(Membership.objects.filter(student=self.winner).exists())
        self.assertFalse(Progress.objects.filter(student=self.winner).exists())
        self.grant.refresh_from_db()
        self.assertIsNone(self.grant.student_id)
        self.assertEqual(self.grant.administrator_id, self.admin.pk)
        self.assertEqual(self.grant.amount, 1)
        second = move(bearer_client(self.other), self.assignment, "RIGHT").json()
        self.assertIsNotNone(second["finished_at"])
        self.assertIsNone(second["winner"])
        for field in ("won_at", "closes_at"):
            self.assertEqual(second[field], first[field])
        report = bearer_client(self.teacher).get(f"/api/admin/groups/{self.group.pk}/").json()
        self.assertEqual([row["id"] for row in report["students"]], [self.other.pk])
        self.assertIsNone(report["assignments"][0]["winner"])
        self.assertEqual(report["assignments"][0]["won_at"], first["won_at"])

    def test_removing_teacher_keeps_group_map_assignments_and_members(self):
        GroupInvitation.objects.create(group=self.group, teacher=self.teacher, student=student("new"))
        self.delete_account(self.teacher)
        self.group.refresh_from_db()
        self.assertIsNone(self.group.teacher_id)
        self.assertIsNone(self.group.creator_id)
        self.assertFalse(self.group.invitations.exists())
        self.assertEqual(self.group.memberships.count(), 2)
        board = self.assignment.maze
        board.refresh_from_db()
        self.assertIsNone(board.owner_id)
        self.assertTrue(Assignment.objects.filter(group=self.group, maze=board).exists())
        self.assertEqual(move(bearer_client(self.other), self.assignment, "RIGHT").status_code, 200)

    def test_protected_grant_issuer_rolls_back_deletion(self):
        # У бывшего администратора с другой ролью может сохраниться журнал выдачи.
        StepGrant.objects.filter(pk=self.grant.pk).update(administrator=self.teacher)
        RefreshToken.for_user(self.teacher)
        self.delete_account(self.teacher, status=409)
        self.assertTrue(OutstandingToken.objects.filter(user=self.teacher).exists())
        self.assertTrue(StudyGroup.objects.filter(pk=self.group.pk, teacher=self.teacher).exists())
