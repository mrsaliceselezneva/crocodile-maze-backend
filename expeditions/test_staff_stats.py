from django.test import Client, TestCase
from django.utils import timezone

from inventory.models import Inventory
from users.models import User
from users.testing import bearer_client

from .models import CodeforcesSync, Progress, StepBalance, StudentStats, StudyGroup
from .test_game import assign, student
from .test_group_grants import account
from .test_groups import GROUPS, JSON
from .test_stats import BASE


class StaffStatsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = account("admin", "ADMIN")
        cls.teacher = account("teacher", "TEACHER")
        cls.group = StudyGroup.objects.create(name="Лес", teacher=cls.teacher, creator=cls.teacher)
        cls.player = student("player", cls.group)
        cls.group_url = f"{GROUPS}{cls.group.pk}/students/{cls.player.pk}/stats/"
        cls.user_url = f"/api/admin/users/{cls.player.pk}/stats/"

    def setUp(self):
        self.admin_client = bearer_client(self.admin)
        self.teacher_client = bearer_client(self.teacher)

    def test_admin_can_view_ungrouped_student_without_creating_game_records(self):
        self.group.memberships.all().delete()
        CodeforcesSync.objects.create(student=self.player, bonus={"points": 39})
        response = self.admin_client.get(self.user_url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.json(), {
            **BASE, "health": 5, "health_limit": 5, "mana": 5, "mana_limit": 5, "points": 3, "in_battle": False,
        })
        for model in (StudentStats, Inventory, StepBalance, Progress):
            self.assertFalse(model.objects.exists(), model.__name__)

    def test_group_stats_include_equipment_and_exclude_other_groups_battles(self):
        StudentStats.objects.create(
            student=self.player, strength=2, dexterity=3, intellect=4, max_health=8, max_mana=7, points=12,
        )
        Inventory.objects.create(owner=self.player).items.create(
            slot="armor_1", snapshot={"effects": [{"code": "health", "value": 3}, {"code": "mana", "value": 2}]},
        )
        game = assign(self.group)
        Progress.objects.create(student=self.player, assignment=game, position=3, wounds=2, mana_spent=4)
        other = StudyGroup.objects.create(name="Озеро")
        other.memberships.create(student=self.player)
        Progress.objects.create(
            student=self.player, assignment=assign(other), position=4, wounds=5, mana_spent=1, battle={"monster": 1},
        )
        expected = {
            "strength": 2, "dexterity": 3, "intellect": 4, "points": 12, "in_battle": False,
            "max_health": 8, "health_limit": 11, "health": 9, "max_mana": 7, "mana_limit": 9, "mana": 5,
        }
        for client in (self.teacher_client, self.admin_client):
            for params in ({}, {"assignment_id": game.pk}):
                response = client.get(self.group_url, params)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertIn("no-store", response.headers["Cache-Control"])
                self.assertEqual(response.json(), expected)
        other_url = f"{GROUPS}{other.pk}/students/{self.player.pk}/stats/"
        self.assertEqual(self.teacher_client.get(other_url).status_code, 404)
        self.assertEqual(
            self.admin_client.get(other_url).json(), {**expected, "health": 6, "mana": 8, "in_battle": True},
        )

    def test_assignment_must_be_unique_positive_and_belong_to_the_group(self):
        game = assign(self.group)
        other = assign(StudyGroup.objects.create(name="Озеро"))
        for value in ("0", "-1", "1.0", [game.pk, game.pk]):
            with self.subTest(value=value):
                self.assertEqual(self.teacher_client.get(self.group_url, {"assignment_id": value}).status_code, 400)
        idle = self.teacher_client.get(self.group_url, {"assignment_id": game.pk}).json()
        self.assertEqual((idle["health"], idle["mana"], idle["in_battle"]), (None, None, False))
        game.ended_at = timezone.now()
        game.save(update_fields=["ended_at"])
        for assignment in (game, other):
            self.assertEqual(self.admin_client.get(self.group_url, {"assignment_id": assignment.pk}).status_code, 404)

    def test_only_authorized_staff_can_read_and_nobody_can_upgrade_here(self):
        for url in (self.group_url, self.user_url):
            self.assertEqual(Client().get(url).status_code, 401)
            self.assertEqual(bearer_client(self.player).get(url).status_code, 403)
            command = {"stat": "strength", "revision": 0}
            self.assertEqual(self.admin_client.post(url, command, content_type=JSON).status_code, 405)
        self.assertEqual(self.teacher_client.get(self.user_url).status_code, 403)
        User.objects.filter(pk=self.player.pk).update(role=self.teacher.role)
        row = self.admin_client.get(f"{GROUPS}{self.group.pk}/").json()["students"][0]
        self.assertFalse(row["can_view_stats"])
        self.assertEqual(self.teacher_client.get(self.group_url).status_code, 404)
        self.assertEqual(self.admin_client.get(self.group_url).status_code, 404)
        self.assertEqual(self.admin_client.get(self.user_url).status_code, 404)

    def test_access_ends_on_teacher_reassignment_or_student_removal(self):
        self.group.teacher = None
        self.group.save(update_fields=["teacher"])
        self.assertEqual(self.teacher_client.get(self.group_url).status_code, 404)
        self.group.memberships.all().delete()
        self.assertEqual(self.admin_client.get(self.group_url).status_code, 404)
