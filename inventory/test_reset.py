import json
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from zipfile import ZipFile

from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import TestCase, override_settings, skipUnlessDBFeature

from expeditions.models import CodeforcesSync, Progress, StepBalance, StudyGroup
from expeditions.test_game import assign, student
from users.models import Role, User
from users.testing import RoleTransactionTestCase

from .models import Inventory, InventoryItem, PendingLoot
from .services import get_items
from .starter import POTION, STARTER


def reset(**options):
    out = StringIO()
    call_command("reset_student_inventories", stdout=out, **options)
    return out.getvalue()


class ResetInventoriesTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=root / "media"))
        self.directory = root / "backup"
        self.group = StudyGroup.objects.create(name="Первая")
        self.player = student("student", self.group, steps=7)
        self.old = Inventory.objects.create(owner=self.player, coins=15)
        self.potion = self.old.items.create(slot="bag_2", snapshot=POTION)
        self.unopened = student("unopened")

    def test_preview_and_missing_destination_make_no_changes(self):
        reset(backup_dir=self.directory)
        with self.assertRaises(CommandError):
            reset(apply=True)
        self.assertFalse(self.directory.exists())
        self.assertEqual(Inventory.objects.count(), 1)
        self.assertEqual(InventoryItem.objects.get(), self.potion)

    def test_standard_kit_for_all_students_with_backups_and_personal_progress_intact(self):
        ready = student("ready")
        ready_items = list(get_items(ready.pk))
        User.objects.filter(pk=self.unopened.pk).update(is_active=False)
        for role in ("ADMIN", "GUEST", "TEACHER"):
            user = User.objects.create_user(username=role, role=Role.objects.get(code=role))
            other = Inventory.objects.create(owner=user, coins=12)
            other.items.create(snapshot=POTION, slot="bag_2")
            other.pending.create(snapshot=POTION)
        game = assign(self.group)
        fight = Progress.objects.create(
            assignment=game, student=self.player, position=3, visited=[0, 3], moves=1,
            wounds=3, battle={"home": 3, "round": 2},
        )
        CodeforcesSync.objects.create(student=self.player, solved=17, handle="student")
        prize = self.old.pending.create(snapshot=POTION)
        self.potion.image.save("potion.png", ContentFile(b"potion"))
        prize.image.save("prize.png", ContentFile(b"loot"))
        before = list(self.old.items.values())
        with self.captureOnCommitCallbacks(execute=True):
            reset(apply=True, backup_dir=self.directory)
        [archive] = self.directory.glob("*.applied.zip")
        self.assertEqual(archive.stat().st_mode & 0o077, 0)
        with ZipFile(archive) as backup:
            manifest = json.loads(backup.read("manifest.json"))
            self.assertTrue(manifest["created_at"].endswith("+04:00"))
            changes = {row["student_id"]: row for row in manifest["changes"]}
            self.assertEqual(set(changes), {self.player.pk, self.unopened.pk})
            self.assertIsNone(changes[self.unopened.pk]["before"])
            old = changes[self.player.pk]["before"]
            self.assertTrue(old["issued_at"].endswith("+04:00"))
            self.assertTrue(changes[self.unopened.pk]["after"]["issued_at"].endswith("+04:00"))
            self.assertEqual(old["items"], before)
            self.assertEqual(old["pending"][0]["id"], prize.pk)
            self.assertEqual(old["coins"], 15)
            self.assertEqual(backup.read(manifest["images"][self.potion.image.name]), b"potion")
            self.assertEqual(backup.read(manifest["images"][prize.image.name]), b"loot")
        for owner in (self.old.pk, self.unopened.pk):
            rows = list(InventoryItem.objects.filter(inventory_id=owner).values())
            self.assertEqual(changes[owner]["after"]["items"], rows)
            self.assertEqual([(row["slot"], row["snapshot"]) for row in rows], list(STARTER))
        self.assertEqual(Inventory.objects.get(pk=self.old.pk).coins, 15)
        self.assertEqual(StepBalance.objects.get().steps, 7)
        self.assertEqual(CodeforcesSync.objects.get().solved, 17)
        self.assertEqual(Progress.objects.get().battle, fight.battle)
        self.assertEqual(Progress.objects.get().wounds, 3)
        self.assertEqual(Inventory.objects.filter(coins=12).count(), 3)
        self.assertEqual(InventoryItem.objects.filter(slot="bag_2").count(), 3)
        self.assertEqual(PendingLoot.objects.count(), 3)
        self.assertFalse(self.old.pending.exists())
        self.assertEqual(get_items(ready.pk), ready_items)
        current = list(InventoryItem.objects.values())
        reset(apply=True, backup_dir=self.directory)
        self.assertEqual(list(InventoryItem.objects.values()), current)
        self.assertEqual(list(self.directory.iterdir()), [archive])

    def test_unreadable_picture_rolls_back_every_student_and_preserves_originals(self):
        self.potion.image.save("potion.png", ContentFile(b"original"))
        prize = self.old.pending.create(snapshot=POTION, image="inventory/absent.png")
        with self.assertRaises(CommandError):
            reset(apply=True, backup_dir=self.directory)
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertEqual(Inventory.objects.count(), 1)
        self.assertEqual(InventoryItem.objects.get(), self.potion)
        self.assertEqual(PendingLoot.objects.get(), prize)
        self.assertTrue(self.potion.image.storage.exists(self.potion.image.name))

    def test_companion_items_included_even_with_unchanged_starter_kit(self):
        starter = get_items(self.unopened.pk)
        entry = self.unopened.inventory.companion_items.create(slot="bag_1", snapshot=POTION)
        entry.image.save("carried.png", ContentFile(b"picture"))
        before = list(self.unopened.inventory.companion_items.values())
        self.assertIn("предметов у компаньонов 1", reset())
        self.assertEqual(self.unopened.inventory.companion_items.get(), entry)
        with self.captureOnCommitCallbacks(execute=True):
            reset(apply=True, backup_dir=self.directory)
        [archive] = self.directory.glob("*.applied.zip")
        with ZipFile(archive) as backup:
            manifest = json.loads(backup.read("manifest.json"))
            change = next(c for c in manifest["changes"] if c["student_id"] == self.unopened.pk)
            self.assertEqual(change["before"]["companion"], before)
            self.assertEqual(change["after"]["companion"], [])
            self.assertEqual(backup.read(manifest["images"][entry.image.name]), b"picture")
        self.assertFalse(entry.image.storage.exists(entry.image.name))
        self.assertFalse(self.unopened.inventory.companion_items.exists())
        self.assertEqual(get_items(self.unopened.pk), starter)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentResetTests(RoleTransactionTestCase):
    def test_two_resets_replace_existing_inventory_once(self):
        owner = student("runner")
        Inventory.objects.create(owner=owner, coins=3)
        directory = Path(self.enterContext(TemporaryDirectory()))
        barrier = Barrier(2, timeout=10)

        def run():
            try:
                barrier.wait()
                reset(apply=True, backup_dir=directory)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(run) for _ in range(2)]
            for job in jobs:
                job.result()
        self.assertEqual(len(list(directory.glob("*.applied.zip"))), 1)
        self.assertEqual(InventoryItem.objects.count(), len(STARTER))
        self.assertEqual(Inventory.objects.get().coins, 3)
