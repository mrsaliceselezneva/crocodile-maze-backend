from datetime import timedelta

from django.test import Client, TestCase

from users.models import Role, User
from users.testing import bearer_client

from .models import Post, PostRead

POSTS = "/api/posts/"
UNREAD = POSTS + "unread/"
READ = POSTS + "read/"
JSON = "application/json"


class PostNotificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        Post.objects.all().delete()
        cls.users = {
            code: User.objects.create_user(username=code.lower(), role=Role.objects.get(code=code))
            for code in ("STUDENT", "TEACHER", "ADMIN", "GUEST")
        }
        cls.editor = User.objects.create_user(username="editor", role=cls.users["ADMIN"].role)
        cls.rules = Post.objects.create(title="Правила", body="Текст", is_rules=True)

    def setUp(self):
        self.student = bearer_client(self.users["STUDENT"])
        self.teacher = bearer_client(self.users["TEACHER"])
        self.admin = bearer_client(self.users["ADMIN"])

    def publish(self, title):
        response = self.admin.post(POSTS, {"title": title, "body": "Новости"}, content_type=JSON)
        self.assertEqual(response.status_code, 201, response.content)
        return Post.objects.get(pk=response.json()["id"])

    def assert_unread(self, client, *posts, page=1):
        result = client.get(UNREAD)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertIn("no-store", result.headers["Cache-Control"])
        data = result.json()
        self.assertEqual(data, {
            "ids": [post.pk for post in posts],
            "latest": {"id": posts[0].pk, "title": posts[0].title, "page": page} if posts else None,
        })
        return data["ids"]

    def mark_read(self, client, ids):
        response = client.post(READ, {"ids": ids}, content_type=JSON)
        self.assertEqual((response.status_code, response.content), (204, b""))

    def test_only_feed_readers_can_check_and_mark_their_own_notifications(self):
        post = self.publish("Начало занятий")
        for client, expected in ((Client(), 401), (bearer_client(self.users["GUEST"]), 403)):
            self.assertEqual(client.get(UNREAD).status_code, expected)
            self.assertEqual(client.post(READ, {"ids": [post.pk]}, content_type=JSON).status_code, expected)
        self.assertFalse(PostRead.objects.exists())
        for client in (self.student, self.teacher, bearer_client(self.editor)):
            self.assert_unread(client, post)
            self.assertEqual(client.get(POSTS).status_code, 200)
            self.assert_unread(client, post)
            self.mark_read(client, [post.pk])
            self.assert_unread(client)
        self.assertCountEqual(
            PostRead.objects.filter(post=post).values_list("user_id", flat=True),
            [self.users["STUDENT"].pk, self.users["TEACHER"].pk, self.editor.pk],
        )

    def test_read_and_unread_ignore_rules_legacy_own_and_pre_registration_posts(self):
        own = self.publish("Моя заметка")
        self.assertTrue(own.notify)
        self.assertEqual(own.author, self.users["ADMIN"])
        legacy = Post.objects.create(title="Архив", body="Текст", notify=False)
        old = Post.objects.create(title="До регистрации", body="Текст")
        news = Post.objects.create(title="Обновление игры", body="Текст")
        joined = self.users["ADMIN"].date_joined
        Post.objects.filter(pk=old.pk).update(created_at=joined - timedelta(seconds=1))
        Post.objects.filter(pk=news.pk).update(created_at=joined)
        self.assert_unread(self.admin, news)
        self.mark_read(self.admin, [old.pk, self.rules.pk, legacy.pk, own.pk, news.pk, news.pk + 1000])
        self.assert_unread(self.admin)
        self.assertEqual(PostRead.objects.get().post_id, news.pk)

    def test_replaying_seen_ids_cannot_hide_a_concurrent_publication_or_an_omitted_post(self):
        old = self.publish("Карта")
        seen = self.publish("Расписание")
        snapshot = self.assert_unread(self.student, seen, old)
        new = self.publish("Новая группа")
        self.mark_read(self.student, [snapshot[0], snapshot[0]])
        self.mark_read(self.student, snapshot[:1])
        self.assert_unread(self.student, new, old)
        self.assertEqual(PostRead.objects.get().post_id, seen.pk)
        self.mark_read(self.student, snapshot)
        self.assert_unread(self.student, new)
        self.assert_unread(self.teacher, new, seen, old)

    def test_edits_keep_author_and_read_state_deletion_removes_notification_and_receipts(self):
        post = self.publish("Объявление")
        editor = bearer_client(self.editor)
        self.mark_read(self.student, [post.pk])
        url = f"{POSTS}{post.pk}/"
        result = editor.patch(url + "?revision=1", {"title": "Уточнение"}, content_type=JSON)
        self.assertEqual(result.status_code, 200, result.content)
        post.refresh_from_db()
        self.assertEqual((post.author, post.title), (self.users["ADMIN"], "Уточнение"))
        self.assert_unread(self.admin)
        self.assert_unread(self.student)
        self.assert_unread(editor, post)
        pending = self.assert_unread(self.teacher, post)
        self.assertEqual(editor.delete(url + "?revision=2").status_code, 204)
        self.assert_unread(self.teacher)
        self.mark_read(self.teacher, pending)
        self.assertFalse(PostRead.objects.exists())

    def test_latest_page_counts_rules_read_and_own_posts_and_breaks_ties_by_id(self):
        first = Post.objects.create(title="Первый", body="Текст")
        second = Post.objects.create(title="Второй", body="Текст")
        seen = [Post.objects.create(title=f"Заметка {i}", body="Текст") for i in range(8)]
        self.publish("Свой пост")
        # Самый большой id у старейшей записи.
        oldest = Post.objects.create(title="Предыстория", body="Текст")
        Post.objects.filter(is_rules=False).exclude(pk=oldest.pk).update(created_at=oldest.created_at)
        Post.objects.filter(pk=oldest.pk).update(created_at=self.users["ADMIN"].date_joined)
        self.mark_read(self.admin, [post.pk for post in seen])
        self.assert_unread(self.admin, second, first, oldest, page=2)
        self.assertEqual(self.admin.get(POSTS, {"page": 2}).json()["results"][0]["id"], second.pk)
        self.rules.delete()
        self.assert_unread(self.admin, second, first, oldest, page=1)
        self.assertEqual(self.admin.get(POSTS).json()["results"][-1]["id"], second.pk)

    def test_read_requires_a_strict_json_list_of_at_most_100_positive_integers(self):
        pk = self.publish("Новости").pk
        invalid = [
            {}, [pk], {"ids": pk}, {"ids": None}, {"ids": [pk], "user_id": self.users["TEACHER"].pk},
            {"ids": [pk] * 101},
        ]
        for value in (0, -1, True, False, None, str(pk), 1.0, 1.5, {}, []):
            invalid.append({"ids": [pk, value]})
        for payload in invalid:
            with self.subTest(payload=payload):
                response = self.student.post(READ, payload, content_type=JSON)
                self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(self.student.post(READ, {"ids": [pk]}).status_code, 415)
        self.assertFalse(PostRead.objects.exists())
        self.mark_read(self.student, [pk] * 100)
        self.assertEqual(PostRead.objects.get().post_id, pk)
