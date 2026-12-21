from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import Client, TestCase
from django.urls import reverse

from expeditions.test_groups import maze

from posts.models import Post
from users.models import PersonalAvatarBinding, Role, User
from users.testing import bearer_client

from .checks import check_database_locale


class ReleaseTests(TestCase):
    def test_setup_one_owner_and_refuse_to_modify_existing_database(self):
        Post.objects.get_or_create(is_rules=True, defaults={"title": "Правила", "body": "Правила"})
        self.assertEqual(self.client.get("/api/ready/").status_code, 503)

        def create(name, **kwargs):
            self.assertEqual(name, "createsuperuser")
            self.assertTrue(kwargs["interactive"])
            User.objects.create_superuser(username="owner", password=None)

        with patch("core.management.commands.init_release.call_command", side_effect=create):
            call_command("init_release", without_catalog=True, stdout=StringIO())
        owner = User.objects.get()
        self.assertEqual(owner.role.code, "ADMIN")
        self.assertEqual(PersonalAvatarBinding.objects.get().owner, owner)
        self.assertEqual(self.client.get("/api/ready/").json(), {"ready": True})
        with self.assertRaises(CommandError):
            call_command("init_release")
        self.assertEqual(User.objects.count(), 1)

    def test_setup_does_not_promote_a_registered_guest(self):
        guest = User.objects.create_user(username="visitor", role=Role.objects.get(code="GUEST"))
        with self.assertRaises(CommandError):
            call_command("init_release")
        guest.refresh_from_db()
        self.assertFalse(guest.is_superuser)
        self.assertEqual(guest.role.code, "GUEST")
        self.assertEqual(self.client.get("/api/ready/").status_code, 503)

    def test_readiness_fails_closed_and_liveness_works_when_postgres_is_offline(self):
        with patch("core.views.User.objects.filter", side_effect=OperationalError("private")):
            response = self.client.get("/api/ready/")
            self.assertEqual((response.status_code, response.json()), (503, {"ready": False}))
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual(self.client.get("/api/health/").status_code, 200)

    def test_registration_to_first_finish_without_manual_grants(self):
        admin = bearer_client(User.objects.create_superuser(username="teacher_admin"))
        student = Client(enforce_csrf_checks=True)
        student.get(reverse("csrf-cookie"))
        headers = {"HTTP_X_CSRFTOKEN": student.cookies["csrftoken"].value}
        credentials = {"username": "pilot", "password": "Jasper8_Strong"}
        created = student.post(
            reverse("register"), {**credentials, "first_name": "Алиса", "last_name": "Синицына"},
            content_type="application/json", **headers,
        )
        self.assertEqual(created.status_code, 201)
        pk = created.json()["id"]
        self.assertEqual(created.json()["role"], "GUEST")
        token = student.post(reverse("login"), credentials, content_type="application/json", **headers).json()["access"]
        student.defaults["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        self.assertEqual(student.get("/api/game/").status_code, 403)
        self.assertEqual(admin.post(reverse("approve-registration-request", args=[pk])).status_code, 204)
        group = admin.post("/api/admin/groups/", {"name": "Пилот"}, content_type="application/json").json()
        path = f"/api/admin/groups/{group['id']}/"
        for endpoint, body in (
            ("students/", {"student_ids": [pk]}),
            ("mazes/", {"maze_ids": [maze().pk, maze().pk]}),
        ):
            self.assertEqual(admin.post(path + endpoint, body, content_type="application/json").status_code, 200)
        first, second = student.get("/api/game/").json()["results"]
        self.assertFalse(first["locked"])
        self.assertTrue(second["locked"])
        path = f"/api/game/{first['id']}/"
        start = student.post(path + "start/", {}, content_type="application/json").json()
        self.assertEqual((start["steps"], start["hero"]["mana"], start["hero"]["health"]), (1, 5, 5))
        finish = student.post(
            path + "move/", {"direction": "RIGHT", "revision": start["revision"]}, content_type="application/json",
        ).json()
        self.assertEqual((finish["event"], finish["steps"], finish["winner"]), ("FINISH", 0, "pilot"))
        self.assertTrue(student.get("/api/game/").json()["results"][1]["locked"])

    def test_deploy_detects_database_without_unicode_case_mapping(self):
        with patch("core.checks.connections") as connections:
            query = connections["default"].cursor.return_value.__enter__.return_value
            query.fetchone.return_value = ("ЯЁ", "тест")
            self.assertEqual(check_database_locale(None, databases=["default"])[0].id, "maze.E002")
            query.fetchone.return_value = ("яё", "ТЕСТ")
            self.assertEqual(check_database_locale(None, databases=["default"]), [])
