from tempfile import TemporaryDirectory

from django.core.files.base import ContentFile
from django.db import transaction
from django.test import Client, TestCase, override_settings

from users.models import Role, User
from users.testing import bearer_client

from .models import ItemEffect, ItemTemplate


class PermanentDeleteTests(TestCase):
    def setUp(self) -> None:
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))
        admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        self.client = bearer_client(admin)
        self.item = ItemTemplate.objects.create(
            name="Кираса", category="ARMOR", defense=1, image=ContentFile(b"image", name="armor.png")
        )
        self.effect = ItemEffect.objects.create(item=self.item, code="health", value=5)
        self.url = f"/api/admin/items/{self.item.pk}/"
        self.permanent = self.url + "permanent/"

    def test_only_admin_can_delete_permanently(self) -> None:
        self.assertEqual(Client().delete(self.permanent).status_code, 401)
        for role in ("GUEST", "STUDENT", "TEACHER"):
            with self.subTest(role=role):
                user = User.objects.create_user(username=role, role=Role.objects.get(code=role))
                self.assertEqual(bearer_client(user).delete(self.permanent).status_code, 403)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_delete_template_without_image(self) -> None:
        item = ItemTemplate.objects.create(name="Латы", category="ARMOR", defense=1)
        url = f"/api/admin/items/{item.pk}/permanent/"
        self.assertEqual(self.client.post(url).status_code, 405)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertFalse(ItemTemplate.objects.filter(pk=item.pk).exists())

    def test_delete_live_template_and_effects_then_remove_image_on_commit(self) -> None:
        image = self.item.image
        assert image.name
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.delete(self.permanent).status_code, 204)
            self.assertFalse(ItemTemplate.objects.filter(pk=self.item.pk).exists())
            self.assertFalse(ItemEffect.objects.filter(pk=self.effect.pk).exists())
            self.assertTrue(image.storage.exists(image.name))
        self.assertFalse(image.storage.exists(image.name))
        self.assertEqual(self.client.delete(self.permanent).status_code, 404)
        self.assertEqual(self.client.post(self.url + "restore/").status_code, 404)

    def test_delete_archived_template_keeps_shared_file(self) -> None:
        image = self.item.image
        assert image.name
        ItemTemplate.objects.create(name="Вторая кираса", category="ARMOR", defense=1, image=image.name)
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertTrue(self.client.get(self.url).json()["is_archived"])
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.delete(self.permanent).status_code, 204)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertTrue(image.storage.exists(image.name))

    def test_rollback_preserves_template_effects_and_file(self) -> None:
        image = self.item.image
        assert image.name
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                self.assertEqual(self.client.delete(self.permanent).status_code, 204)
                transaction.set_rollback(True)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertTrue(ItemEffect.objects.filter(pk=self.effect.pk).exists())
        self.assertTrue(image.storage.exists(image.name))
