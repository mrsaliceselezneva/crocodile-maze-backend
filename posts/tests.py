from datetime import datetime
from importlib import import_module

from django.apps import apps
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from drf_spectacular.generators import SchemaGenerator

from users.models import Role, User
from users.testing import bearer_client

from .models import Post

POSTS = "/api/posts/"
JSON = "application/json"


class PostTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # После flush в TransactionTestCase при --keepdb миграции повторно не запускаются.
        if not Post.objects.exists():
            import_module("posts.migrations.0002_rules").publish_rules(apps, connection.schema_editor())
        cls.users = {
            code: User.objects.create_user(username=code.lower(), role=Role.objects.get(code=code))
            for code in ("STUDENT", "TEACHER", "ADMIN", "GUEST")
        }

    def setUp(self):
        self.client = bearer_client(self.users["ADMIN"])

    def test_seeded_rules_have_no_author_and_are_readable_by_permitted_roles(self):
        for role in ("STUDENT", "TEACHER", "ADMIN"):
            response = bearer_client(self.users[role]).get(POSTS)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertIn("no-store", response.headers["Cache-Control"])
            page = response.json()
            self.assertEqual(page["count"], 1)
            [rules] = page["results"]
            self.assertEqual(set(rules), {"id", "title", "body", "author", "created_at", "is_rules"})
            self.assertGreater(rules["id"], 0)
            self.assertTrue(rules["is_rules"])
            self.assertEqual(rules["title"], "Правила лабиринта")
            self.assertIsNone(rules["author"])
            self.assertTrue(rules["body"].strip())
            self.assertLessEqual(len(rules["body"]), 10_000)
            self.assertIsNotNone(datetime.fromisoformat(rules["created_at"]).tzinfo)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Post.objects.create(title="Другие правила", body="Текст", is_rules=True)

    def test_authentication_and_admin_only_publication(self):
        session = Client()
        session.force_login(self.users["ADMIN"])
        for client, expected in (
            (Client(), 401), (session, 401), (bearer_client(self.users["GUEST"]), 403),
        ):
            self.assertEqual(client.get(POSTS).status_code, expected)
            self.assertEqual(client.post(POSTS, {}, content_type=JSON).status_code, expected)
        for role in ("STUDENT", "TEACHER"):
            client = bearer_client(self.users[role])
            result = client.post(POSTS, {"title": "Новости", "body": "Всем привет"}, content_type=JSON)
            self.assertEqual(result.status_code, 403)
        User.objects.filter(pk=self.users["ADMIN"].pk).update(role=self.users["TEACHER"].role)
        self.assertEqual(self.client.post(POSTS, {}, content_type=JSON).status_code, 403)
        self.assertEqual(Post.objects.count(), 1)

    def test_author_is_session_user_and_text_preserves_line_breaks(self):
        result = self.client.post(POSTS, {
            "title": "  Новая карта ", "body": "  Группа 7А\n\nОткрыли лабиринт.  ",
        }, content_type=JSON)
        self.assertEqual(result.status_code, 201, result.content)
        data = result.json()
        self.assertEqual(data["title"], "Новая карта")
        self.assertEqual(data["body"], "Группа 7А\n\nОткрыли лабиринт.")
        self.assertEqual(data["author"], self.users["ADMIN"].username)
        self.assertFalse(data["is_rules"])
        self.assertEqual(Post.objects.get(pk=data["id"]).author_id, self.users["ADMIN"].pk)
        page = bearer_client(self.users["STUDENT"]).get(POSTS).json()
        self.assertEqual(page["count"], 2)
        self.assertEqual(page["results"][0], data)
        self.assertTrue(page["results"][1]["is_rules"])

    def test_only_title_and_body_accepted_with_strict_lengths_and_types(self):
        valid = {"title": "а" * 150, "body": "я" * 10_000}
        for data in (
            {}, {"title": "Новости"}, {"body": "Текст"}, {**valid, "title": "а" * 151},
            {**valid, "body": "я" * 10_001}, {**valid, "title": 5}, {**valid, "body": 3.14},
            {**valid, "title": " \t"}, {**valid, "body": " \n "}, {**valid, "body": None},
            {**valid, "author": "other"}, {**valid, "author_id": self.users["ADMIN"].pk},
            {**valid, "id": 100}, {**valid, "created_at": "2027-01-01"}, {**valid, "is_rules": True},
        ):
            with self.subTest(fields=list(data)):
                self.assertEqual(self.client.post(POSTS, data, content_type=JSON).status_code, 400)
        self.assertEqual(Post.objects.count(), 1)
        self.assertEqual(self.client.post(POSTS, valid, content_type=JSON).status_code, 201)

    def test_pagination_newest_first_and_no_per_author_queries(self):
        for index in range(12):
            Post.objects.create(title=str(index), body="Текст", author=self.users["ADMIN"])
        Post.objects.update(created_at=Post.objects.first().created_at)
        with CaptureQueriesContext(connection) as calls:
            page = self.client.get(POSTS).json()
        self.assertEqual(page["count"], 13)
        self.assertEqual([row["title"] for row in page["results"]], [str(i) for i in range(11, 1, -1)])
        with self.assertNumQueries(len(calls)):
            second = self.client.get(POSTS, {"page": 2, "page_size": 10}).json()
        self.assertEqual([row["title"] for row in second["results"]], ["1", "0", "Правила лабиринта"])
        self.assertEqual(self.client.get(POSTS, {"page": 3}).json(), {"count": 13, "results": []})
        for params in ({"page_size": 0}, {"page_size": 101}, {"page": "1.0"}, {"page": -1}, {"unknown": "x"}):
            self.assertEqual(self.client.get(POSTS, params).status_code, 400)

    def test_schema_has_list_and_create(self):
        operations = SchemaGenerator().get_schema(public=True)["paths"][POSTS]
        self.assertEqual(set(operations), {"get", "post"})
        for verb, status in (("get", "200"), ("post", "201")):
            self.assertEqual(operations[verb]["security"], [{"jwtAuth": []}])
            self.assertTrue({status, "400", "401", "403"} <= operations[verb]["responses"].keys())
