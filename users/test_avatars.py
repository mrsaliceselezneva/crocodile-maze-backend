import random
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from django.apps.registry import Apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse

from .models import PersonalAvatarBinding, Role, User, UserAvatar
from .services import PERSONAL_APPEARANCE, bind_personal_avatar, generate_appearance


class AppearanceTests(SimpleTestCase):
    def test_four_independent_choices_exclude_only_the_moss_frame(self) -> None:
        choices = {
            "dice_type": ["D4", "D6", "D8", "D10", "D12", "D20"],
            "color": ["moss", "blue", "purple", "red", "gold", "silver"],
            "accessory": [
                "round_glasses",
                "eye_patch",
                "wizard_beard",
                "wizard_hat",
                "crown",
                "flower",
            ],
            "frame": ["gold", "ice", "fire", "vine", "stone", "stars"],
        }
        with patch("users.services.random.choice", side_effect=lambda values: values[0]) as choice:
            generate_appearance()
        self.assertEqual(
            [list(call.args[0]) for call in choice.call_args_list], list(choices.values())
        )
        with patch("users.services.random", random.Random(126)):
            for _ in range(200):
                appearance = generate_appearance()
                self.assertEqual(appearance.keys(), choices.keys())
                self.assertNotEqual(appearance["frame"], "moss")
                UserAvatar(**appearance).clean_fields(exclude={"user"})


class UserAvatarTests(TestCase):
    def test_only_first_account_created_as_admin_gets_personal_avatar(self) -> None:
        guest = User.objects.create_user(username="guest", role=Role.objects.get(code="GUEST"))
        student = User.objects.create_superuser(
            username="student", role=Role.objects.get(code="STUDENT")
        )
        self.assertNotEqual(guest.avatar.frame, "moss")
        self.assertNotEqual(student.avatar.frame, "moss")
        admin = Role.objects.get(code="ADMIN")
        owner = User.objects.create_user(username="owner", role_id=admin.pk)
        self.assertFalse(owner.is_staff)
        self.assertEqual(PersonalAvatarBinding.objects.get().owner_id, owner.pk)
        self.assertTrue(UserAvatar.objects.filter(user=owner, **PERSONAL_APPEARANCE).exists())

        with patch(
            "users.services.random.choice", side_effect=["D20", "moss", "wizard_beard", "gold"]
        ):
            second = User.objects.create_superuser(username="second")
        self.assertTrue(
            UserAvatar.objects.filter(
                user=second, **{**PERSONAL_APPEARANCE, "frame": "gold"}
            ).exists()
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            UserAvatar.objects.filter(user=second).update(frame="moss")

    def test_profile_role_and_permission_changes_keep_both_avatars(self) -> None:
        guest = Role.objects.get(code=Role.Code.GUEST)
        admin = Role.objects.get(code=Role.Code.ADMIN)
        with patch("users.services.generate_appearance", wraps=generate_appearance) as generate:
            player = User.objects.create(username="player", role=guest)
            initial = UserAvatar.objects.values().get(user=player)
            player.role = admin
            player.save(update_fields=["role"])
            self.assertFalse(PersonalAvatarBinding.objects.exists())
            self.assertEqual(UserAvatar.objects.values().get(user=player), initial)
            owner = User.objects.create_superuser(username="owner")
            original = UserAvatar.objects.values().get(user=owner)
            owner.username = "renamed"
            owner.is_staff = owner.is_superuser = False
            owner.role = guest
            owner.save()
            self.assertEqual(UserAvatar.objects.values().get(user=owner), original)
            self.assertEqual(PersonalAvatarBinding.objects.get().owner_id, owner.pk)
            generate.assert_called_once_with()

    def test_deleting_owner_does_not_reopen_binding(self) -> None:
        owner = User.objects.create_superuser(username="first")
        owner.delete()
        other = User.objects.create_superuser(username="other")
        self.assertNotEqual(other.avatar.frame, "moss")
        self.assertIsNone(PersonalAvatarBinding.objects.get().owner_id)
        with self.assertRaisesMessage(ValueError, "удалён"):
            bind_personal_avatar(other.pk)

    def test_avatar_failure_rolls_back_user_and_binding(self) -> None:
        with patch.object(UserAvatar, "save", side_effect=RuntimeError), self.assertRaises(
            RuntimeError
        ):
            User.objects.create_superuser(username="failed")
        self.assertFalse(User.objects.filter(username="failed").exists())
        self.assertFalse(PersonalAvatarBinding.objects.exists())
        self.assertFalse(UserAvatar.objects.exists())
        self.assertEqual(User.objects.create_superuser(username="next").avatar.frame, "moss")

    def test_admin_displays_avatar_as_read_only(self) -> None:
        user = User.objects.create_superuser(username="staff")
        self.client.force_login(user)
        response = self.client.get(reverse("admin:users_user_change", args=[user.pk]))
        self.assertContains(response, "Седая борода волшебника")
        self.assertContains(response, "Сплошной мох")
        self.assertContains(response, "Аксессуар")
        self.assertContains(response, "Следить за мышкой")
        self.assertNotContains(response, 'name="avatar-0-frame"')
        self.assertNotContains(response, 'name="avatar-0-follow_cursor"')


class ConcurrentAvatarTests(TransactionTestCase):
    @classmethod
    def tearDownClass(cls) -> None:
        # После flush восстанавливаем роли из миграций для следующего запуска с --keepdb.
        try:
            Role.objects.bulk_create(
                [Role(code=code) for code in Role.Code.values], ignore_conflicts=True
            )
        finally:
            super().tearDownClass()

    def test_two_admin_creations_have_a_single_owner(self) -> None:
        role, _ = Role.objects.get_or_create(code=Role.Code.ADMIN)
        ready = Barrier(2, timeout=10)

        def create_admin(username: str) -> int:
            try:
                with transaction.atomic():
                    ready.wait()
                    return User.objects.create_user(username=username, role_id=role.pk).pk
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            user_ids = list(pool.map(create_admin, ("first", "second")))

        owner = PersonalAvatarBinding.objects.get().owner_id
        self.assertIn(owner, user_ids)
        self.assertEqual(UserAvatar.objects.filter(user_id__in=user_ids).count(), 2)
        self.assertEqual(UserAvatar.objects.get(frame="moss").user_id, owner)


class AvatarMigrationTests(TestCase):
    def migrate_to(self, name: str) -> Apps:
        # TestCase объединяет все шаги в одну транзакцию. Перед DDL в PostgreSQL
        # выполняем отложенные проверки внешних ключей предыдущего шага.
        connection.check_constraints()
        return MigrationExecutor(connection).migrate([("users", name)]).apps

    def test_backfill_only_adds_missing_avatars(self) -> None:
        before = self.migrate_to("0010_user_avatar")
        OldUser = before.get_model("users", "User")
        OldRole = before.get_model("users", "Role")
        OldAvatar = before.get_model("users", "UserAvatar")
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

        after = self.migrate_to("0011_populate_user_avatars")
        avatars = after.get_model("users", "UserAvatar").objects
        self.assertEqual(avatars.count(), 4)
        self.assertTrue(avatars.filter(pk=original.pk, frame="ice", idle_animation=False).exists())
        old_admin = dict(
            dice_type="D20",
            color="moss",
            eyewear="round_glasses",
            facial_hair="none",
            headwear="none",
            frame="bronze",
        )
        self.assertTrue(avatars.filter(user__username="ADMIN", **old_admin).exists())
        for name in ("GUEST", "STUDENT"):
            avatar = avatars.get(user__username=name)
            self.assertTrue(avatar.follow_cursor and avatar.idle_animation)
            details = (avatar.eyewear, avatar.facial_hair, avatar.headwear)
            self.assertIn(sum(value != "none" for value in details), (1, 2))
            self.assertFalse(avatars.filter(pk=avatar.pk, **old_admin).exists())

    def test_accessory_migration_preserves_valid_values_and_settings(self) -> None:
        before = self.migrate_to("0011_populate_user_avatars")
        OldUser = before.get_model("users", "User")
        OldRole = before.get_model("users", "Role")
        OldAvatar = before.get_model("users", "UserAvatar")
        roles = {role.code: role for role in OldRole.objects.all()}

        def old_avatar(username: str, role: str = "GUEST", **overrides: str) -> int:
            user = OldUser.objects.create(username=username, role=roles[role])
            fields = {
                "dice_type": "D10",
                "color": "blue",
                "frame": "vine",
                "eyewear": "none",
                "facial_hair": "none",
                "headwear": "none",
                **overrides,
            }
            return OldAvatar.objects.create(
                user=user,
                follow_cursor=False,
                idle_animation=False,
                **fields,
            ).pk

        glasses = old_avatar("glasses", eyewear="eye_patch", headwear="crown")
        mustache = old_avatar(
            "mustache", "STUDENT", facial_hair="curled_mustache", headwear="flower"
        )
        hat = old_avatar("hat", eyewear="monocle", headwear="wizard_hat")
        partial = old_avatar("partial", color="pink", headwear="crown")
        outdated = old_avatar("outdated", dice_type="", frame="stone", facial_hair="goatee")
        reserved = old_avatar(
            "reserved",
            dice_type="D20",
            color="moss",
            frame="bronze",
            eyewear="round_glasses",
            headwear="flower",
        )
        recolored = old_avatar(
            "recolored",
            dice_type="D20",
            color="pink",
            frame="bronze",
            eyewear="round_glasses",
        )
        admin = old_avatar("admin", "ADMIN", headwear="crown")
        missing = OldUser.objects.create(username="missing", role=roles["GUEST"])

        # Первый цвет — moss. Его выбор для recolored дал бы точную комбинацию ADMIN.
        with patch("random.choice", side_effect=lambda options: options[0]):
            intermediate = self.migrate_to("0013_migrate_avatar_accessory")
        avatars = intermediate.get_model("users", "UserAvatar").objects
        self.assertTrue(
            avatars.filter(pk=glasses, eyewear="eye_patch", accessory="eye_patch").exists()
        )
        self.assertFalse(avatars.filter(accessory__isnull=True).exists())
        after = self.migrate_to("0014_finalize_avatar_accessory")
        avatars = after.get_model("users", "UserAvatar").objects
        self.assertEqual(avatars.count(), 9)
        for pk, accessory in (
            (glasses, "eye_patch"),
            (mustache, "curled_mustache"),
            (hat, "wizard_hat"),
        ):
            self.assertTrue(
                avatars.filter(
                    pk=pk,
                    dice_type="D10",
                    color="blue",
                    accessory=accessory,
                    frame="vine",
                ).exists()
            )
        self.assertTrue(
            avatars.filter(pk=partial, dice_type="D10", accessory="crown", frame="vine").exists()
        )
        self.assertEqual(avatars.get(pk=outdated).color, "blue")
        self.assertTrue(
            avatars.filter(
                pk=reserved, dice_type="D20", color="moss", accessory="round_glasses"
            ).exists()
        )
        self.assertTrue(
            avatars.filter(
                pk=recolored, dice_type="D20", frame="bronze", accessory="round_glasses"
            ).exists()
        )
        self.assertEqual(
            avatars.get(
                dice_type="D20", color="moss", accessory="round_glasses", frame="bronze"
            ).pk,
            admin,
        )
        self.assertTrue(
            avatars.filter(user_id=missing.pk, follow_cursor=True, idle_animation=True).exists()
        )
        self.assertEqual(avatars.filter(follow_cursor=False, idle_animation=False).count(), 8)
        for avatar in avatars.all():
            avatar.clean_fields(exclude={"user"})

        self.migrate_to("0012_add_avatar_accessory")
        restored = self.migrate_to("0011_populate_user_avatars")
        legacy = restored.get_model("users", "UserAvatar").objects
        self.assertTrue(
            legacy.filter(pk=glasses, eyewear="eye_patch", follow_cursor=False).exists()
        )
        self.assertEqual(legacy.get(pk=mustache).facial_hair, "curled_mustache")
        self.assertEqual(legacy.get(pk=hat).headwear, "wizard_hat")

    def test_upgrade_waits_for_explicit_owner_and_preserves_avatars(self) -> None:
        before = self.migrate_to("0014_finalize_avatar_accessory")
        OldUser = before.get_model("users", "User")
        OldRole = before.get_model("users", "Role")
        OldAvatar = before.get_model("users", "UserAvatar")

        def old_avatar(username: str, role: str = "ADMIN", **overrides: str) -> int:
            user = OldUser.objects.create(username=username, role=OldRole.objects.get(code=role))
            values = {
                "dice_type": "D20",
                "color": "moss",
                "accessory": "round_glasses",
                "frame": "bronze",
                **overrides,
            }
            OldAvatar.objects.create(
                user=user,
                follow_cursor=False,
                idle_animation=False,
                **values,
            )
            return user.pk

        first = old_avatar("oldest")
        chosen = old_avatar("confirmed")
        renamed = old_avatar("already_gold", frame="gold")
        custom = old_avatar("custom", accessory="curled_mustache", frame="amber")
        guest = old_avatar("guest", "GUEST")
        original = list(OldAvatar.objects.order_by("pk").values_list("pk", "user_id"))
        self.migrate_to("0016_rename_avatar_codes")

        binding = PersonalAvatarBinding.objects.get()
        self.assertTrue(binding.pending)
        self.assertIsNone(binding.owner_id)
        avatars = UserAvatar.objects
        self.assertTrue(
            avatars.filter(user_id=custom, accessory="wizard_beard", frame="stone").exists()
        )
        self.assertFalse(avatars.filter(frame__in=["bronze", "amber"]).exists())
        self.assertFalse(avatars.filter(accessory="curled_mustache").exists())
        self.assertEqual(avatars.get(user_id=guest).frame, "gold")
        with patch(
            "users.services.random.choice", side_effect=["D20", "moss", "round_glasses", "gold"]
        ):
            later = User.objects.create_superuser(username="later")
        self.assertFalse(avatars.filter(frame="moss").exists())

        with self.assertRaisesMessage(CommandError, "Не найден"):
            call_command("bind_personal_avatar", 123456789, stdout=StringIO())
        with patch(
            "users.services.generate_appearance", side_effect=RuntimeError
        ), self.assertRaises(RuntimeError):
            bind_personal_avatar(chosen)
        self.assertFalse(avatars.filter(frame="moss").exists())
        self.assertTrue(PersonalAvatarBinding.objects.get().pending)

        ordinary = {"dice_type": "D4", "color": "blue", "accessory": "flower", "frame": "fire"}
        with patch("users.services.generate_appearance", return_value=ordinary) as generate:
            call_command("bind_personal_avatar", chosen, stdout=StringIO())
            snapshot = list(avatars.order_by("pk").values())
            call_command("bind_personal_avatar", chosen, stdout=StringIO())
            with self.assertRaisesMessage(CommandError, "уже привязан"):
                call_command("bind_personal_avatar", first, stdout=StringIO())
            self.assertEqual(generate.call_count, 2)
        self.assertEqual(list(avatars.order_by("pk").values()), snapshot)
        self.assertEqual(avatars.get(**PERSONAL_APPEARANCE).user_id, chosen)
        self.assertEqual(avatars.filter(user_id__in=[first, renamed], **ordinary).count(), 2)
        self.assertEqual(avatars.filter(user_id__in=[later.pk, guest], frame="gold").count(), 2)
        self.assertTrue(
            avatars.filter(user_id=custom, accessory="wizard_beard", frame="stone").exists()
        )
        self.assertEqual(
            list(avatars.exclude(user=later).order_by("pk").values_list("pk", "user_id")),
            original,
        )
        self.assertEqual(
            avatars.filter(follow_cursor=False, idle_animation=False).count(), len(original)
        )
        binding.refresh_from_db()
        self.assertFalse(binding.pending)
        self.assertEqual(binding.owner_id, chosen)
        self.assertFalse(binding.legacy_avatars.exists())

        self.migrate_to("0015_personal_avatar_binding")
        self.migrate_to("0016_rename_avatar_codes")
        self.assertEqual(list(avatars.order_by("pk").values()), snapshot)
