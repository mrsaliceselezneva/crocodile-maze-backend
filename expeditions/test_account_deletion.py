from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from catalog.models import MonsterReward, MonsterTemplate
from catalog.rewards import MonsterLoot, monster_loot
from inventory.models import Inventory
from users.models import Role, User
from users.testing import bearer_client

from .models import Assignment, GroupInvitation, Membership, Progress, Squad, SquadInvitation, StepGrant, StudyGroup
from .test_game import assign, camp_answer, move, student
from .test_groups import maze
from .test_patrol import instance
from .test_squads import TeamSetup


class DeleteAccountMixin:
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))

    def delete_account(self, user: User, status=204):
        result = bearer_client(self.admin).post(
            f"/api/admin/users/{user.pk}/delete/",
            {"username": user.username, "role": user.role.code, "registration_status": user.registration_status},
            content_type="application/json",
        )
        self.assertEqual(result.status_code, status, result.content)


class AccountDeletionTests(DeleteAccountMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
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


class SquadDeletionTests(TeamSetup, DeleteAccountMixin, TestCase):
    def test_vote_and_invitations_cannot_survive_a_change_of_team(self):
        self.together(3)
        self.move(0)
        self.delete_account(self.players[0])
        self.assertIsNone(self.state(1)["squad"]["proposal"])
        self.assertEqual(self.state(1)["position"], 0)
        self.call(1, "INVITE", 3)
        self.delete_account(self.players[2])
        self.assertFalse(SquadInvitation.objects.exists())
        self.assertFalse(Squad.objects.exists())
        self.assertIsNone(self.state(3)["squad"]["invited_by"])
        self.assertEqual(self.move(1)["position"], 3)

    @patch("expeditions.dice.randint", return_value=20)
    def test_deleting_current_fighter_passes_turn_and_last_survivor_can_win(self, roll):
        enemy = MonsterTemplate.objects.create(name="Волк", health=2, coins=1, intelligence="STATIC")
        enemy.attacks.create(effect="DAMAGE", value=1, speed=2)
        board = self.game.maze
        board.placements = [obj for obj in board.placements if obj["index"] != 3] + [instance(3, enemy)]
        board.save(update_fields=["placements"])
        self.together(3)
        self.move(0)
        self.call(1, "CONFIRM")
        order = self.call(2, "CONFIRM")["squad"]["order"]
        self.assertEqual(order[0], self.ids[0])
        self.delete_account(self.players[0])
        pair = self.state(1)["squad"]
        self.assertEqual((pair["order"], pair["turn_id"]), (order[1:], order[1]))
        self.delete_account(self.players[1])
        solo = self.state(2)
        self.assertFalse(solo["squad"]["members"])
        self.assertIsNone(solo["squad"]["turn_id"])
        hit = camp_answer(
            self.clients[2], self.game, solo["revision"], "ATTACK", item_id=solo["hero"]["weapons"][0]["id"],
        )
        self.assertEqual(hit.json()["event"], "VICTORY")

    def test_winners_and_shares_survive_deletion_of_the_loot_recipient(self):
        self.together()
        self.before_finish()
        self.move(0, "RIGHT")
        finish = self.call(1, "CONFIRM")
        reward = MonsterReward.objects.create(
            victory_id=uuid4(), monster_name="Страж", monster_id=1, player=self.players[0],
            coins=5, points=3, item_id=1, item_name="Меч",
        )
        reward.shares.create(player=self.players[0], coins=3, points=1)
        reward.shares.create(player=self.players[1], coins=2, points=2)
        self.delete_account(self.players[0])
        self.assertEqual(monster_loot(player_id=self.ids[1]), MonsterLoot(2, {}, 2))
        self.assertEqual(self.state(3)["winners"], [self.players[1].username])
        detail = bearer_client(self.admin).get(f"/api/admin/groups/{self.group.pk}/").json()
        self.assertEqual(detail["assignments"][0]["winners"], [self.players[1].username])
        self.delete_account(self.players[1])
        later = self.move(3, "RIGHT")
        self.assertFalse(later["winners"])
        self.assertEqual((later["won_at"], later["closes_at"]), (finish["won_at"], finish["closes_at"]))
