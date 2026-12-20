from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

from django.db import connection, connections
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import Role, User, UserAvatar
from .testing import RoleTransactionTestCase, UserMigrationTestCase, bearer_client

JSON = "application/json"
APPROVAL_ENDPOINTS = (
    ("approve-registration-request", "PENDING"),
    ("accept-registration-request", "REJECTED"),
    ("admin-user-approve", "PENDING"),
)


class StudentListTests(TestCase):
    admin: User
    student: User
    rejected: User
    pending: list[User]

    @classmethod
    def setUpTestData(cls) -> None:
        roles = {role.code: role for role in Role.objects.all()}
        cls.admin = User.objects.create_user(username="admin_fox", role=roles["ADMIN"])
        cls.student = User.objects.create_user(username="student_fox", role=roles["STUDENT"])
        cls.rejected = User.objects.create_user(
            username="rejected_fox", role=roles["GUEST"], registration_status="REJECTED"
        )
        cls.pending = [
            User.objects.create_user(username=f"runner_{i}", role=roles["GUEST"]) for i in range(10)
        ]
        cls.pending.append(
            User.objects.create_user(
                username="FoxRunner",
                first_name="Иван",
                last_name="Петров",
                role=roles["GUEST"],
            )
        )

    def setUp(self) -> None:
        self.url = reverse("registration-request-list")
        self.client = bearer_client(self.admin)

    def page(self, status: str = "PENDING", **params: str | int) -> dict[str, Any]:
        response = self.client.get(self.url, {"status": status, **params})
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_only_admin_with_bearer_token_has_access(self) -> None:
        session = Client()
        session.force_login(self.admin)
        for params in ({}, {"status": "APPROVED"}):
            self.assertEqual(Client().get(self.url, params).status_code, 401)
            self.assertEqual(session.get(self.url, params).status_code, 401)
            for user in (self.pending[0], self.rejected, self.student):
                with self.subTest(params=params, user=user.username):
                    self.assertEqual(bearer_client(user).get(self.url, params).status_code, 403)

    def test_pages_are_ordered_by_id_and_pending_count_is_global(self) -> None:
        first = self.page()
        self.assertEqual(self.client.get(self.url, {"page": 1}).json(), first)
        second = self.page(page=2)
        self.assertEqual(len(first["results"]), 10)
        self.assertEqual(len(second["results"]), 1)
        rows = first["results"] + second["results"]
        self.assertEqual([row["id"] for row in rows], [user.pk for user in self.pending])
        self.assertEqual({row["registration_status"] for row in rows}, {"PENDING"})
        for page in (first, second):
            self.assertEqual((page["count"], page["pending_count"]), (11, 11))
        for status, user, expected in (
            ("APPROVED", self.student, None),
            ("REJECTED", self.rejected, "REJECTED"),
        ):
            with self.subTest(status=status):
                page = self.page(status)
                self.assertEqual((page["count"], page["pending_count"]), (1, 11))
                self.assertEqual([row["id"] for row in page["results"]], [user.pk])
                self.assertEqual(page["results"][0]["registration_status"], expected)

    def test_search_filters_before_pagination_and_exposes_only_public_fields(self) -> None:
        fox = self.pending[-1]
        avatar = {
            key: getattr(fox.avatar, key) for key in ("dice_type", "color", "accessory", "frame")
        }
        expected = {
            "id": fox.pk,
            "username": "FoxRunner",
            "first_name": "Иван",
            "last_name": "Петров",
            "avatar": avatar,
            "registration_status": "PENDING",
        }
        for term in ("  @fOX  ", "вАн", "ПЕТр", "  иВАН пЕтРов ", "АН ПЕТ"):
            with self.subTest(term=term):
                self.assertEqual(
                    self.page(search=term),
                    {
                        "count": 1,
                        "pending_count": 11,
                        "results": [expected],
                    },
                )
        self.assertEqual(self.page(search=""), self.page())
        self.assertEqual(self.page(search="   "), self.page())
        self.assertEqual(
            self.page(search="missing"), {"count": 0, "pending_count": 11, "results": []}
        )
        self.assertEqual(self.page("APPROVED", search="@fox")["count"], 1)
        self.assertEqual(self.page("REJECTED", search="@runner")["count"], 0)

    def test_legacy_list_includes_all_guests_and_no_students(self) -> None:
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        rows = response.json()
        self.assertEqual(
            [row["id"] for row in rows], [u.pk for u in [self.rejected, *self.pending]]
        )
        self.assertEqual(
            [row["registration_status"] for row in rows], ["REJECTED"] + ["PENDING"] * 11
        )

    def test_missing_avatar_is_null_and_does_not_hide_the_row(self) -> None:
        self.student.avatar.delete()
        row = self.page("APPROVED")["results"][0]
        self.assertEqual(row["id"], self.student.pk)
        self.assertIsNone(row["avatar"])

    def test_decisions_move_rows_and_empty_the_last_page(self) -> None:
        approved, refused = self.pending[-1], self.pending[0]
        approve = reverse("approve-registration-request", args=[approved.pk])
        reject = reverse("reject-registration-request", args=[refused.pk])
        self.assertEqual(self.client.post(approve).status_code, 204)
        self.assertEqual(self.page(page=2), {"count": 10, "pending_count": 10, "results": []})
        self.assertEqual(self.client.post(reject).status_code, 204)

        self.client = bearer_client(self.admin)
        for status, expected, stored in (
            ("APPROVED", [self.student, approved], None),
            ("REJECTED", [self.rejected, refused], "REJECTED"),
            ("PENDING", self.pending[1:-1], "PENDING"),
        ):
            with self.subTest(status=status):
                page = self.page(status)
                self.assertEqual((page["count"], page["pending_count"]), (len(expected), 9))
                self.assertEqual([row["id"] for row in page["results"]], [u.pk for u in expected])
                self.assertEqual({row["registration_status"] for row in page["results"]}, {stored})

    def test_accept_after_rejection_moves_guest_without_changing_pending_count(self) -> None:
        guest = bearer_client(self.rejected)
        profile = reverse("current-user")
        before = guest.get(profile).json()
        self.assertEqual(before["registration_status"], "REJECTED")
        url = reverse("accept-registration-request", args=[self.rejected.pk])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b"")
        self.assertEqual(self.client.post(url).status_code, 409)
        self.assertEqual(
            guest.get(profile).json(), {**before, "role": "STUDENT", "registration_status": None}
        )
        self.assertEqual(self.page("REJECTED"), {"count": 0, "pending_count": 11, "results": []})
        approved = self.page("APPROVED", search="@rejected_fox")
        self.assertEqual((approved["count"], approved["pending_count"]), (1, 11))
        row = approved["results"][0]
        self.assertEqual(row["id"], self.rejected.pk)
        self.assertEqual(row["avatar"], before["avatar"])
        self.assertIsNone(row["registration_status"])

    def test_accept_requires_admin_bearer_and_a_rejected_guest(self) -> None:
        url = reverse("accept-registration-request", args=[self.rejected.pk])
        self.assertEqual(Client().post(url).status_code, 401)
        session = Client()
        session.force_login(self.admin)
        self.assertEqual(session.post(url).status_code, 401)
        for user in (self.pending[0], self.rejected, self.student):
            with self.subTest(actor=user.username):
                self.assertEqual(bearer_client(user).post(url).status_code, 403)
        for pk in (0, self.pending[0].pk, self.student.pk, self.admin.pk):
            with self.subTest(target=pk):
                invalid = reverse("accept-registration-request", args=[pk])
                self.assertEqual(self.client.post(invalid).status_code, 409)
        self.assertEqual(self.page("REJECTED")["count"], 1)
        self.assertEqual(self.page()["pending_count"], 11)

    def test_approval_role_is_visible_without_new_login_and_keeps_avatar(self) -> None:
        profile = reverse("current-user")
        guest_role = Role.objects.get(code="GUEST")
        choices: tuple[tuple[dict[str, str], str], ...] = (
            ({}, "STUDENT"),
            ({"role": "STUDENT"}, "STUDENT"),
            ({"role": "TEACHER"}, "TEACHER"),
        )
        for endpoint, status in APPROVAL_ENDPOINTS:
            for index, (data, role) in enumerate(choices):
                with self.subTest(endpoint=endpoint, data=data):
                    guest = User.objects.create_user(
                        username=f"{endpoint}_{index}", role=guest_role, registration_status=status
                    )
                    account = bearer_client(guest)
                    before = account.get(profile).json()
                    url = reverse(endpoint, args=[guest.pk])
                    self.assertEqual(account.post(url, data, content_type=JSON).status_code, 403)
                    response = self.client.post(url, data, content_type=JSON)
                    self.assertEqual((response.status_code, response.content), (204, b""))
                    self.assertEqual(
                        account.get(profile).json(),
                        {**before, "role": role, "registration_status": None},
                    )
                    self.assertEqual(account.get(self.url).status_code, 403)
                    self.assertEqual(self.page(status, search=guest.username)["count"], 0)
                    approved = self.page("APPROVED", search=guest.username)
                    self.assertEqual(approved["pending_count"], 11)
                    self.assertEqual(approved["count"], int(role == "STUDENT"))

    def test_invalid_approval_body_cannot_change_role_or_registration_status(self) -> None:
        for endpoint, status in APPROVAL_ENDPOINTS:
            guest = self.rejected if status == "REJECTED" else self.pending[0]
            url = reverse(endpoint, args=[guest.pk])
            for data in (
                {"role": "ADMIN"},
                {"role": "GUEST"},
                {"role": None},
                {"role": "TEACHER", "is_staff": True},
                {"role_id": self.admin.role_id},
            ):
                with self.subTest(endpoint=endpoint, data=data):
                    response = self.client.post(url, data, content_type=JSON)
                    self.assertEqual(response.status_code, 400)
                    guest.refresh_from_db()
                    self.assertEqual(guest.role.code, "GUEST")
                    self.assertEqual(guest.registration_status, status)
                    self.assertFalse(guest.is_staff or guest.is_superuser)

    def test_pagination_limits_and_invalid_parameters(self) -> None:
        self.assertEqual(self.page(page_size=1, page=3)["results"][0]["id"], self.pending[2].pk)
        self.assertEqual(len(self.page(page_size=100)["results"]), 11)
        for key, values in (
            ("status", ("STUDENT", "unknown", "")),
            ("page", ("0", "-1", "1.0", "1.5", "x", "")),
            ("page_size", ("0", "-1", "1.0", "1.5", "x", "", "101")),
        ):
            for value in values:
                with self.subTest(key=key, value=value):
                    params = {"status": "PENDING", key: value}
                    self.assertEqual(self.client.get(self.url, params).status_code, 400)

    def test_query_count_does_not_grow_with_page_size(self) -> None:
        with CaptureQueriesContext(connection) as queries:
            self.page(page_size=1)
        with self.assertNumQueries(len(queries)):
            self.page(page_size=10)


class RegistrationMigrationTests(UserMigrationTestCase):
    def test_existing_guests_only_become_pending_and_accounts_are_preserved(self) -> None:
        before = self.migrate_to("0016_rename_avatar_codes")
        old_users = before.get_model("users", "User").objects
        old_avatars = before.get_model("users", "UserAvatar").objects
        roles = before.get_model("users", "Role").objects
        for code in ("GUEST", "STUDENT", "ADMIN"):
            user = old_users.create(username=code, role=roles.get(code=code), password="old-hash")
            old_avatars.create(
                user=user,
                dice_type="D6",
                color="blue",
                accessory="crown",
                frame="gold",
                follow_cursor=False,
                idle_animation=False,
            )
        fields = ("pk", "role_id", "username", "password")
        users = list(old_users.order_by("pk").values_list(*fields))
        avatars = list(old_avatars.order_by("pk").values())

        self.migrate_to("0017_registration_status")
        self.assertEqual(list(User.objects.order_by("pk").values_list(*fields)), users)
        self.assertEqual(list(UserAvatar.objects.order_by("pk").values()), avatars)
        self.assertEqual(
            dict(User.objects.values_list("role__code", "registration_status")),
            {"GUEST": "PENDING", "STUDENT": None, "ADMIN": None},
        )


class ConcurrentRegistrationTests(RoleTransactionTestCase):
    def test_only_one_of_two_concurrent_decisions_succeeds(self) -> None:
        guest = User.objects.create_user(username="applicant", role=Role.objects.get(code="GUEST"))
        clients = [
            bearer_client(User.objects.create_superuser(username=name))
            for name in ("reviewer_a", "reviewer_b")
        ]
        ready = Barrier(2, timeout=10)

        def decide(client: Client, action: str) -> int:
            try:
                url = reverse(f"{action}-registration-request", args=[guest.pk])
                ready.wait()
                if action == "approve":
                    return client.post(url, {"role": "TEACHER"}, content_type=JSON).status_code
                return client.post(url).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = tuple(pool.map(decide, clients, ("approve", "reject")))
        guest.refresh_from_db()
        self.assertIn(
            (codes, guest.role.code, guest.registration_status),
            [((204, 409), "TEACHER", None), ((404, 204), "GUEST", "REJECTED")],
        )
