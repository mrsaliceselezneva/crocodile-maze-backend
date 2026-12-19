import random
from unittest.mock import patch

from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from .models import Role, User, UserAvatar
from .services import ADMIN_APPEARANCE, generate_appearance


class AppearanceTests(SimpleTestCase):
    def test_players_get_a_die_color_frame_and_one_or_two_distinct_details(self) -> None:
        groups = ("eyewear", "facial_hair", "headwear")
        for role in (Role.Code.GUEST, Role.Code.STUDENT):
            with self.subTest(role=role), patch("users.services.random", random.Random(126)):
                appearances = [generate_appearance(role) for _ in range(200)]
                self.assertEqual(
                    {item["dice_type"] for item in appearances},
                    {"D4", "D6", "D8", "D10", "D12", "D20"},
                )
                self.assertEqual(
                    {sum(item[name] != "none" for name in groups) for item in appearances},
                    {1, 2},
                )
                for item in appearances:
                    self.assertEqual(item.keys(), ADMIN_APPEARANCE.keys())
                    self.assertNotEqual(item, ADMIN_APPEARANCE)
                    UserAvatar(**item).clean_fields(exclude={"user"})

    def test_exact_admin_combination_is_reserved_without_rerolling_the_die(self) -> None:
        with (
            patch("users.services.random.sample", return_value=["eyewear"]),
            patch(
                "users.services.random.choice",
                side_effect=["D20", "moss", "bronze", "round_glasses", "monocle"],
            ),
        ):
            appearance = generate_appearance(Role.Code.STUDENT)
        self.assertEqual(appearance, {**ADMIN_APPEARANCE, "eyewear": "monocle"})


class UserAvatarTests(TestCase):
    def test_role_determines_appearance_independently_of_django_permissions(self) -> None:
        admin = Role.objects.get(code=Role.Code.ADMIN)
        student = Role.objects.get(code=Role.Code.STUDENT)
        user = User.objects.create_superuser(username="staff_student", role=student)
        self.assertFalse(UserAvatar.objects.filter(user=user, **ADMIN_APPEARANCE).exists())
        user.avatar.follow_cursor = False
        user.avatar.save(update_fields=["follow_cursor"])
        avatar_id = user.avatar.pk

        user.role = admin
        user.save(update_fields=["role"])
        self.assertTrue(UserAvatar.objects.filter(pk=avatar_id, **ADMIN_APPEARANCE).exists())
        user.role = student
        user.save()
        user.refresh_from_db()
        self.assertEqual(user.avatar.pk, avatar_id)
        self.assertFalse(user.avatar.follow_cursor)
        self.assertFalse(UserAvatar.objects.filter(user=user, **ADMIN_APPEARANCE).exists())

    def test_ordinary_save_does_not_regenerate_appearance(self) -> None:
        guest = Role.objects.get(code=Role.Code.GUEST)
        with patch("users.services.generate_appearance", wraps=generate_appearance) as generate:
            user = User.objects.create(username="player", role_id=guest.pk)
            user.first_name = "Иван"
            user.save()
            user.role = Role.objects.get(code=Role.Code.STUDENT)
            user.save(update_fields=["role"])
            generate.assert_called_once_with(Role.Code.GUEST)
        self.assertEqual(UserAvatar.objects.filter(user=user).count(), 1)

    def test_avatar_failure_rolls_back_user_creation(self) -> None:
        with (
            patch("users.services.generate_appearance", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            User.objects.create_superuser(username="no_avatar")
        self.assertFalse(User.objects.filter(username="no_avatar").exists())

    def test_admin_displays_avatar_as_read_only(self) -> None:
        user = User.objects.create_superuser(username="staff")
        self.client.force_login(user)
        response = self.client.get(reverse("admin:users_user_change", args=[user.pk]))
        self.assertContains(response, "Круглые очки")
        self.assertContains(response, "Бронза")
        self.assertContains(response, "Следить за мышкой")
        self.assertNotContains(response, 'name="avatar-0-frame"')
        self.assertNotContains(response, 'name="avatar-0-follow_cursor"')


class AvatarMigrationTests(TestCase):
    def test_backfill_only_adds_missing_avatars(self) -> None:
        loader = MigrationLoader(connection)
        before = loader.project_state([("users", "0010_user_avatar")])
        OldUser = before.apps.get_model("users", "User")
        OldRole = before.apps.get_model("users", "Role")
        OldAvatar = before.apps.get_model("users", "UserAvatar")
        for code in ("GUEST", "STUDENT", "ADMIN"):
            role = OldRole.objects.get(code=code)
            OldUser.objects.create(username=code, role=role)
        existing = OldUser.objects.create(
            username="existing", role=OldRole.objects.get(code="STUDENT")
        )
        original = OldAvatar.objects.create(
            user=existing,
            dice_type="D4",
            color="pink",
            frame="ice",
            eyewear="none",
            facial_hair="none",
            headwear="crown",
            idle_animation=False,
        )

        migration = loader.get_migration("users", "0011_populate_user_avatars")
        with connection.schema_editor() as editor:
            after = migration.apply(before, editor).apps
        avatars = after.get_model("users", "UserAvatar").objects
        self.assertEqual(avatars.count(), 4)
        self.assertTrue(avatars.filter(pk=original.pk, frame="ice", idle_animation=False).exists())
        self.assertTrue(avatars.filter(user__username="ADMIN", **ADMIN_APPEARANCE).exists())
        for name in ("GUEST", "STUDENT"):
            avatar = avatars.get(user__username=name)
            self.assertTrue(avatar.follow_cursor and avatar.idle_animation)
            details = (avatar.eyewear, avatar.facial_hair, avatar.headwear)
            self.assertIn(sum(value != "none" for value in details), (1, 2))
            self.assertFalse(avatars.filter(pk=avatar.pk, **ADMIN_APPEARANCE).exists())
