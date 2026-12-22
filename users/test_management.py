from typing import Any

from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from .models import Role, User, UserAvatar
from .testing import bearer_client

USERS = "/api/admin/users/"
JSON = "application/json"
PASSWORD = "Quartz47!"
CREATE = {
    "username": "NewRunner",
    "first_name": "Анна",
    "last_name": "Соколова",
    "password": PASSWORD,
}
ROLE_ACTIONS = ("approve", "make-teacher", "make-student", "return-to-guest")
ACTIONS = (*ROLE_ACTIONS, "block", "unblock", "set-password", "delete")


class UserManagementTests(TestCase):
    admin: User
    student: User
    guest: User
    rejected: User

    @classmethod
    def setUpTestData(cls) -> None:
        roles = {role.code: role for role in Role.objects.all()}
        cls.admin = User.objects.create_user(username="admin", role=roles["ADMIN"])
        cls.student = User.objects.create_user(
            username="pupil",
            role=roles["STUDENT"],
            password=PASSWORD,
            first_name="Мария",
            last_name="Котова",
        )
        cls.guest = User.objects.create_user(
            username="fox",
            role=roles["GUEST"],
            first_name="Иван",
            last_name="Петров",
        )
        cls.rejected = User.objects.create_user(
            username="blocked",
            role=roles["GUEST"],
            registration_status="REJECTED",
            is_active=False,
        )

    def setUp(self) -> None:
        self.client = bearer_client(self.admin)
        self.detail = f"{USERS}{self.student.pk}/"

    def page(self, **params: str | int) -> dict[str, Any]:
        response = self.client.get(USERS, params)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def login_student(self, password: str) -> tuple[str, str]:
        credentials = {"username": self.student.username, "password": password}
        response = Client().post(reverse("login"), credentials, content_type=JSON)
        self.assertEqual(response.status_code, 200)
        access = response.json()["access"]
        self.assert_access(access, 200)
        return access, response.cookies["refresh"].value

    def assert_login_denied(self, password: str) -> None:
        credentials = {"username": self.student.username, "password": password}
        response = Client().post(reverse("login"), credentials, content_type=JSON)
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("access", response.json())
        self.assertNotIn("refresh", response.cookies)

    def assert_access(self, access: str, expected: int) -> None:
        profile = Client().get(reverse("current-user"), HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(profile.status_code, expected)
        if expected == 200:
            self.assertEqual(profile.json()["id"], self.student.pk)

    def assert_revoked(self, tokens: tuple[str, str]) -> None:
        access, refresh = tokens
        self.assert_access(access, 401)
        client = Client()
        client.cookies["refresh"] = refresh
        denied = client.post(reverse("refresh"))
        self.assertEqual(denied.status_code, 401)
        self.assertNotIn("access", denied.json())

    def assert_new_session_renews(self, password: str) -> None:
        _, refresh = self.login_student(password)
        client = Client()
        client.cookies["refresh"] = refresh
        renewed = client.post(reverse("refresh"))
        self.assertEqual(renewed.status_code, 200)
        self.assertNotEqual(renewed.cookies["refresh"].value, refresh)
        self.assert_access(renewed.json()["access"], 200)

    def test_only_admin_bearer_can_read_write_or_run_actions(self) -> None:
        teacher = User.objects.create_user(
            username="teacher", role=Role.objects.get(code="TEACHER")
        )
        session = Client()
        session.force_login(self.admin)
        for client, expected in (
            (Client(), 401),
            (session, 401),
            (bearer_client(self.guest), 403),
            (bearer_client(self.student), 403),
            (bearer_client(teacher), 403),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(client.get(USERS).status_code, expected)
                self.assertEqual(client.get(self.detail).status_code, expected)
                for data in (CREATE, {**CREATE, "role": "TEACHER"}):
                    create = client.post(USERS, data, content_type=JSON)
                    self.assertEqual(create.status_code, expected)
                edit = client.patch(self.detail, {}, content_type=JSON)
                self.assertEqual(edit.status_code, expected)
                for action in ACTIONS:
                    self.assertEqual(client.post(f"{self.detail}{action}/").status_code, expected)

    def test_list_and_detail_expose_only_public_user_data(self) -> None:
        page = self.page(role="STUDENT")
        self.assertEqual(set(page), {"count", "results"})
        self.assertEqual(page["count"], 1)
        avatar = self.student.avatar
        row = {
            "id": self.student.pk,
            "username": "pupil",
            "first_name": "Мария",
            "last_name": "Котова",
            "role": "STUDENT",
            "registration_status": None,
            "is_active": True,
            "avatar": {k: getattr(avatar, k) for k in ("dice_type", "color", "accessory", "frame")},
        }
        self.assertEqual(page["results"], [row])
        detail = self.client.get(self.detail).json()
        self.assertTrue(detail.pop("date_joined"))
        self.assertIsNone(detail.pop("last_login"))
        self.assertEqual(detail, row)

    def test_filters_and_search(self) -> None:
        for term in ("  @FoX ", "вАн", "пеТР", "ИВАН петров", "Петров Иван"):
            with self.subTest(term=term):
                rows = self.page(search=term)["results"]
                self.assertEqual([row["id"] for row in rows], [self.guest.pk])
        self.assertEqual(self.page(role="STUDENT", search="fox"), {"count": 0, "results": []})
        self.assertEqual(self.page(role="GUEST", is_active="true")["count"], 1)
        blocked = self.page(role="GUEST", is_active="false")["results"]
        self.assertEqual([row["id"] for row in blocked], [self.rejected.pk])
        self.assertEqual(blocked[0]["registration_status"], "REJECTED")

    def test_ordering_and_pagination_are_stable_without_per_user_queries(self) -> None:
        for i in range(10):
            User.objects.create_user(
                username=f"user{i}", role=self.student.role, first_name="Мария"
            )
        students = list(User.objects.filter(role=self.student.role).order_by("id"))
        first = self.page(role="STUDENT", ordering="first_name")
        second = self.page(role="STUDENT", ordering="first_name", page=2)
        self.assertEqual(first["count"], 11)
        self.assertEqual((len(first["results"]), len(second["results"])), (10, 1))
        rows = first["results"] + second["results"]
        self.assertEqual([row["id"] for row in rows], [user.pk for user in students])
        self.assertEqual(self.page(role="STUDENT", page=3), {"count": 11, "results": []})
        for field in ("id", "-id", "username", "-username", "last_name"):
            with self.subTest(ordering=field):
                expected = User.objects.order_by(field, "id").values_list("pk", flat=True)
                rows = self.page(ordering=field, page_size=100)["results"]
                self.assertEqual([row["id"] for row in rows], list(expected))
        with CaptureQueriesContext(connection) as queries:
            self.page(page_size=1)
        with self.assertNumQueries(len(queries)):
            self.page(page_size=10)

    def test_invalid_query_parameters(self) -> None:
        for key, values in (
            ("role", ("ROOT", "APPROVED")),
            ("is_active", ("maybe",)),
            ("ordering", ("password", "role__id", "unknown")),
            ("page", ("0", "-1", "1.5", "x")),
            ("page_size", ("0", "101", "x")),
        ):
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assertEqual(self.client.get(USERS, {key: value}).status_code, 400)

    def test_create_user_defaults_to_student_and_accepts_explicit_roles(self) -> None:
        for data, expected in (
            (CREATE, "STUDENT"),
            ({**CREATE, "username": "NewStudent", "role": "STUDENT"}, "STUDENT"),
            ({**CREATE, "username": "NewTeacher", "role": "TEACHER"}, "TEACHER"),
        ):
            with self.subTest(role=data.get("role")):
                response = self.client.post(USERS, data, content_type=JSON)
                self.assertEqual(response.status_code, 201)
                body = response.json()
                user = User.objects.get(pk=body["id"])
                self.assertEqual((body["role"], body["registration_status"]), (expected, None))
                self.assertEqual((user.role.code, user.registration_status), (expected, None))
                self.assertTrue(user.is_active and user.check_password(PASSWORD))
                self.assertFalse(user.is_staff or user.is_superuser)
                avatar = UserAvatar.objects.values("dice_type", "color", "accessory", "frame")
                self.assertEqual(body["avatar"], avatar.get(user=user))
                for secret in ("password", PASSWORD, user.password):
                    self.assertNotIn(secret, response.content.decode())

    def test_create_user_rejects_other_roles_and_privilege_overrides(self) -> None:
        for role in ("ADMIN", "GUEST", "UNKNOWN", "teacher", "", None, self.admin.role_id):
            with self.subTest(role=role):
                response = self.client.post(USERS, {**CREATE, "role": role}, content_type=JSON)
                self.assertEqual(response.status_code, 400)
                self.assertIn("role", response.json())
        for field in ("role_id", "is_staff", "is_superuser"):
            with self.subTest(field=field):
                value = self.admin.role_id if field == "role_id" else True
                data = {**CREATE, "role": "TEACHER", field: value}
                self.assertEqual(self.client.post(USERS, data, content_type=JSON).status_code, 400)
        self.assertFalse(User.objects.filter(username=CREATE["username"]).exists())

    def test_public_registration_cannot_create_a_teacher(self) -> None:
        response = Client().post(
            reverse("register"), {**CREATE, "role": "TEACHER"}, content_type=JSON
        )
        self.assertEqual(response.status_code, 201)
        user = User.objects.get(pk=response.json()["id"])
        self.assertEqual((user.role.code, user.registration_status), ("GUEST", "PENDING"))

    def test_create_and_edit_validate_fields_and_reject_privilege_changes(self) -> None:
        changes: dict[str, Any]
        for changes in (
            {"role": "ADMIN"},
            {"is_superuser": True},
            {"is_staff": True},
            {"is_active": False},
            {"registration_status": "PENDING"},
            {"avatar": {}},
            {"username": "FoX"},
            {"first_name": "  "},
            {"last_name": ""},
            {"username": ""},
        ):
            with self.subTest(changes=changes):
                create = self.client.post(USERS, {**CREATE, **changes}, content_type=JSON)
                self.assertEqual(create.status_code, 400)
                patch = self.client.patch(self.detail, changes, content_type=JSON)
                self.assertEqual(patch.status_code, 400)
        for body in ({}, {"password": "Jasper82!"}):
            patch = self.client.patch(self.detail, body, content_type=JSON)
            self.assertEqual(patch.status_code, 400)
        self.assertEqual(self.client.put(self.detail, CREATE, content_type=JSON).status_code, 400)
        invalid = self.client.post(USERS, {**CREATE, "password": "123"}, content_type=JSON)
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(User.objects.count(), 4)
        self.student.refresh_from_db()
        self.assertTrue(self.student.check_password(PASSWORD))

    def test_edit_preserves_avatar_and_unconfirmed_delete_is_disabled(self) -> None:
        before = UserAvatar.objects.values().get(user=self.student)
        patch = self.client.patch(self.detail, {"first_name": "Алиса"}, content_type=JSON)
        self.assertEqual(patch.status_code, 200)
        self.assertEqual(patch.json()["first_name"], "Алиса")
        update = {"username": "runner", "first_name": "Анна", "last_name": "Лисова"}
        response = self.client.put(self.detail, update, content_type=JSON)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("password", response.json())
        self.assertEqual(self.client.delete(self.detail).status_code, 405)
        self.assertEqual(User.objects.values(*update).get(pk=self.student.pk), update)
        self.assertEqual(UserAvatar.objects.values().get(user=self.student), before)

    def delete_account(self, user: User, **changes: Any):
        body = {
            "username": user.username, "role": user.role.code,
            "registration_status": user.registration_status, **changes,
        }
        return self.client.post(f"{USERS}{user.pk}/delete/", body, content_type=JSON)

    def test_delete_ends_sessions_removes_avatar_and_releases_handle(self) -> None:
        tokens = self.login_student(PASSWORD)
        outstanding = list(OutstandingToken.objects.filter(user=self.student).values_list("pk", flat=True))
        self.assertTrue(outstanding)
        response = self.delete_account(self.student)
        self.assertEqual((response.status_code, response.content), (204, b""))
        self.assertFalse(OutstandingToken.objects.filter(pk__in=outstanding).exists())
        self.assertFalse(UserAvatar.objects.filter(user=self.student).exists())
        self.assertEqual(self.client.get(self.detail).status_code, 404)
        self.assertEqual(self.delete_account(self.student).status_code, 404)
        self.assert_login_denied(PASSWORD)
        replacement = self.client.post(USERS, {**CREATE, "username": self.student.username}, content_type=JSON)
        self.assertEqual(replacement.status_code, 201)
        self.assertNotEqual(replacement.json()["id"], self.student.pk)
        self.assert_revoked(tokens)

    def test_delete_cannot_remove_administrators_or_django_staff(self) -> None:
        for account in (
            self.admin,
            User.objects.create_user(username="admin2", role=self.admin.role),
            User.objects.create_user(username="staff", role=self.student.role, is_staff=True),
            User.objects.create_user(username="root", role=self.student.role, is_superuser=True),
        ):
            with self.subTest(user=account.username):
                self.assertEqual(self.delete_account(account).status_code, 403)
                self.assertTrue(User.objects.filter(pk=account.pk).exists())

    def test_delete_rejects_incomplete_or_stale_confirmation(self) -> None:
        self.assertEqual(self.client.post(self.detail + "delete/", {}, content_type=JSON).status_code, 400)
        self.assertEqual(self.delete_account(self.student, force=True).status_code, 400)
        for stale in ({"username": "Pupil"}, {"role": "TEACHER"}, {"registration_status": "REJECTED"}):
            with self.subTest(stale=stale):
                self.assertEqual(self.delete_account(self.student, **stale).status_code, 409)
        self.assertTrue(User.objects.filter(pk=self.student.pk).exists())
        self.client.post(f"{USERS}{self.guest.pk}/approve/")
        self.assertEqual(self.delete_account(self.guest).status_code, 409)
        self.guest.refresh_from_db()
        self.assertEqual(self.guest.role.code, "STUDENT")

    def test_delete_both_open_and_rejected_applications(self) -> None:
        for applicant in (self.guest, self.rejected):
            self.assertEqual(self.delete_account(applicant).status_code, 204)
        self.assertEqual(self.page(role="GUEST")["count"], 0)

    def test_role_changes_are_conditional_and_keep_avatar(self) -> None:
        url = f"{USERS}{self.guest.pk}/"
        avatar = UserAvatar.objects.values().get(user=self.guest)
        for action, role, status in (
            ("approve", "STUDENT", None),
            ("return-to-guest", "GUEST", "PENDING"),
        ):
            with self.subTest(action=action):
                response = self.client.post(f"{url}{action}/")
                self.assertEqual((response.status_code, response.content), (204, b""))
                self.assertEqual(self.client.post(f"{url}{action}/").status_code, 409)
                self.guest.refresh_from_db()
                self.assertEqual(self.guest.role.code, role)
                self.assertEqual(self.guest.registration_status, status)
                self.assertEqual(UserAvatar.objects.values().get(user=self.guest), avatar)
        User.objects.filter(pk=self.rejected.pk).update(is_active=True)
        rejected = f"{USERS}{self.rejected.pk}/approve/"
        self.assertEqual(self.client.post(rejected).status_code, 409)

    def test_teacher_transitions_update_lists_and_profile_without_new_login(self) -> None:
        url = f"{USERS}{self.guest.pk}/"
        account = bearer_client(self.guest)
        requests = reverse("registration-request-list")
        before = UserAvatar.objects.values().get(user=self.guest)
        for action, role, status in (
            ("make-teacher", "TEACHER", None),
            ("make-student", "STUDENT", None),
            ("make-teacher", "TEACHER", None),
            ("return-to-guest", "GUEST", "PENDING"),
        ):
            with self.subTest(action=action, role=role):
                result = self.client.post(f"{url}{action}/")
                self.assertEqual((result.status_code, result.content), (204, b""))
                self.assertEqual(self.client.post(f"{url}{action}/").status_code, 409)
                profile = account.get(reverse("current-user")).json()
                self.assertEqual((profile["role"], profile["registration_status"]), (role, status))
                detail = self.client.get(url).json()
                self.assertEqual((detail["role"], detail["registration_status"]), (role, status))
                teachers = self.page(role="TEACHER")
                teacher_ids = [row["id"] for row in teachers["results"]]
                self.assertEqual(teacher_ids, [self.guest.pk] if role == "TEACHER" else [])
                for tab, expected in (
                    ("PENDING", role == "GUEST"),
                    ("APPROVED", role == "STUDENT"),
                    ("REJECTED", False),
                ):
                    page = self.client.get(requests, {"status": tab, "search": "fox"}).json()
                    self.assertEqual(page["count"], int(expected))
                    self.assertEqual(page["pending_count"], int(role == "GUEST"))
                self.assertEqual(UserAvatar.objects.values().get(user=self.guest), before)
                self.assertEqual(account.get(requests).status_code, 403)
                self.assertEqual(account.get("/api/admin/items/").status_code, 403)

    def test_teacher_appointment_preserves_block_and_django_permissions(self) -> None:
        url = f"{USERS}{self.rejected.pk}/make-teacher/"
        self.assertEqual(self.client.post(url).status_code, 204)
        self.rejected.refresh_from_db()
        self.assertEqual(self.rejected.role.code, "TEACHER")
        self.assertIsNone(self.rejected.registration_status)
        self.assertFalse(self.rejected.is_active)
        self.assertFalse(self.rejected.is_staff)
        self.assertFalse(self.rejected.is_superuser)

    def test_roles_cannot_bypass_approval_or_change_an_administrator(self) -> None:
        other_admin = User.objects.create_superuser(username="other_admin")
        for action in ROLE_ACTIONS:
            response = self.client.post(f"{USERS}{other_admin.pk}/{action}/")
            self.assertEqual(response.status_code, 409)
        other_admin.refresh_from_db()
        self.assertEqual(other_admin.role.code, "ADMIN")
        for guest in (self.guest, self.rejected):
            url = f"{USERS}{guest.pk}/"
            self.assertEqual(self.client.post(url + "make-student/").status_code, 409)
            patch = self.client.patch(url, {"role": "TEACHER"}, content_type=JSON)
            self.assertEqual(patch.status_code, 400)
            guest.refresh_from_db()
            self.assertEqual(guest.role.code, "GUEST")

    def test_self_protection_and_missing_targets(self) -> None:
        for action in ("block", *ROLE_ACTIONS):
            response = self.client.post(f"{USERS}{self.admin.pk}/{action}/")
            self.assertEqual(response.status_code, 403)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)
        self.assertEqual(self.admin.role.code, "ADMIN")
        self.assertEqual(self.client.get(f"{USERS}0/").status_code, 404)
        for action in ACTIONS:
            data = {"password": PASSWORD} if action == "set-password" else {}
            response = self.client.post(f"{USERS}0/{action}/", data, content_type=JSON)
            self.assertEqual(response.status_code, 404)

    def test_self_patch_cannot_change_access_or_partially_update_profile(self) -> None:
        before = User.objects.values().get(pk=self.admin.pk)
        group = Group.objects.create(name="Moderators")
        permission = Permission.objects.get(content_type__app_label="users", codename="change_user")
        for field, value in (
            ("role", "STUDENT"),
            ("role_id", self.student.role_id),
            ("is_active", False),
            ("is_staff", True),
            ("is_superuser", True),
            ("groups", [group.pk]),
            ("user_permissions", [permission.pk]),
            ("password", "Jasper82!"),
        ):
            with self.subTest(field=field):
                data = {"first_name": "Алиса", field: value}
                response = self.client.patch(f"{USERS}{self.admin.pk}/", data, content_type=JSON)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(User.objects.values().get(pk=self.admin.pk), before)
                self.assertFalse(self.admin.groups.exists())
                self.assertFalse(self.admin.user_permissions.exists())

    def test_block_revokes_all_tokens_even_after_unblock(self) -> None:
        tokens = self.login_student(PASSWORD)
        self.assertTrue(self.client.get(self.detail).json()["last_login"])
        other_session = self.login_student(PASSWORD)
        self.assertEqual(self.client.post(f"{self.detail}block/").status_code, 204)
        self.assert_revoked(tokens)
        self.assert_login_denied(PASSWORD)
        self.assertEqual(self.client.post(f"{self.detail}unblock/").status_code, 204)
        self.assert_revoked(tokens)
        self.assert_revoked(other_session)
        self.assert_new_session_renews(PASSWORD)

    def test_password_change_validates_and_revokes_old_login_and_tokens(self) -> None:
        url = f"{self.detail}set-password/"
        tokens = self.login_student(PASSWORD)
        for bad in ("123", "Quartz47?"):
            invalid = self.client.post(url, {"password": bad}, content_type=JSON)
            self.assertEqual(invalid.status_code, 400)
        self.assert_access(tokens[0], 200)
        response = self.client.post(url, {"password": "Jasper82!"}, content_type=JSON)
        self.assertEqual((response.status_code, response.content), (204, b""))
        self.assert_login_denied(PASSWORD)
        self.assert_revoked(tokens)
        self.assert_new_session_renews("Jasper82!")
