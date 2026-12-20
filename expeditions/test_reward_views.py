from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from users.models import Role, User
from users.testing import bearer_client

from .codeforces import Submission
from .models import Membership, StudyGroup

URL = "/api/game/rewards/"


class RewardViewTests(TestCase):
    def setUp(self):
        self.student = User.objects.create_user(username="pilot", role=Role.objects.get(code="STUDENT"))
        self.client = bearer_client(self.student)
        self.group = StudyGroup.objects.create(name="Программирование")

    @patch("expeditions.rewards.fetch_page")
    def test_self_only(self, fetch):
        self.assertFalse(self.client.post(URL + "sync/", {}, content_type="application/json").json()["active"])
        Membership.objects.create(student=self.student, group=self.group)
        self.assertEqual(self.client.post(URL + "sync/", {"steps": 500}, content_type="application/json").status_code, 400)
        admin = User.objects.create_user(username="guide", role=Role.objects.get(code="ADMIN"))
        self.assertEqual(bearer_client(admin).get(URL).status_code, 403)
        fetch.assert_not_called()
        fetch.return_value = [Submission(1, "100/A", timezone.now(), "OK", 2000)]
        result = self.client.post(URL + "sync/", {}, content_type="application/json")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["solved"], 1)
        self.assertEqual(self.client.get("/api/game/").json()["steps"], 1)
        self.assertEqual(self.client.get(URL).json()["multiplier_tenths"], 10)
        fetch.assert_called_once_with("pilot", 1)

    @patch("expeditions.rewards.fetch_page")
    def test_command_does_not_repeat_recent_success(self, fetch):
        member = Membership.objects.create(student=self.student, group=self.group)
        Membership.objects.filter(pk=member.pk).update(created_at=timezone.now() - timedelta(hours=1))
        fetch.return_value = [Submission(2, "101/B", timezone.now(), "OK", None)]
        call_command("sync_solutions")
        call_command("sync_solutions")
        fetch.assert_called_once()
        self.assertEqual(self.client.get("/api/game/").json()["steps"], 1)
