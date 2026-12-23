from datetime import UTC, date, datetime
from importlib import import_module
from uuid import uuid4

from django.apps import apps
from django.db import connection
from django.test import TestCase

from catalog.models import MonsterReward
from users.models import Role, User

from .models import AutomaticGrant, CodeforcesSync, StepBalance, StudentStats


def restore():
    migration = import_module("expeditions.migrations.0031_restore_grant_history")
    migration.restore_history(apps, connection.schema_editor())


class RestoreGrantsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role = Role.objects.get(code="STUDENT")
        cls.alice = User.objects.create_user(username="alice", role=role)
        cls.bob = User.objects.create_user(username="bob", role=role)

    def test_codeforces_separates_last_payout_from_total_without_recrediting(self):
        day = date(2026, 12, 21)
        when = datetime(2026, 12, 21, 20, 2, tzinfo=UTC)
        bonus = {"points": 87, "earned": 3, "days": {str(day.toordinal()): 2}}
        record = CodeforcesSync.objects.create(
            student=self.alice, bonus=bonus, settled_day=day, last_sync=when, handle="old_handle",
        )
        StudentStats.objects.create(student=self.alice, points=1, revision=2)
        StepBalance.objects.create(student=self.alice, steps=4)
        restore()
        restore()
        rows = AutomaticGrant.objects.filter(student=self.alice, source="CODEFORCES")
        self.assertEqual(rows.count(), 4)
        for resource in ("POINTS", "STEPS"):
            latest = rows.get(resource=resource, created_at=when)
            self.assertEqual((latest.amount, latest.detail), (3, "За 21.12.2026 · зачтено задач 2"))
            self.assertEqual(rows.get(resource=resource, created_at=None).amount, 5)
        record.refresh_from_db()
        self.assertEqual(record.bonus, bonus)
        self.assertEqual(StudentStats.objects.values_list("points", "revision").get(), (1, 2))
        self.assertEqual(StepBalance.objects.get().steps, 4)

    def test_missing_or_unreliable_dates_do_not_create_individual_operations(self):
        CodeforcesSync.objects.create(student=self.alice, handle="alice", bonus={"points": 29})
        CodeforcesSync.objects.create(
            student=self.bob, handle="bob", bonus={"points": 40, "earned": 9}, settled_day=date(2026, 12, 21),
            last_sync=datetime(2026, 12, 22, tzinfo=UTC),
        )
        restore()
        self.assertCountEqual(
            AutomaticGrant.objects.values_list("student_id", "amount", "created_at"),
            [(self.alice.pk, 2, None)] * 2 + [(self.bob.pk, 4, None)] * 2,
        )
        self.assertFalse(StudentStats.objects.exists())
        self.assertFalse(StepBalance.objects.exists())

    def test_solo_and_squad_victories_preserve_only_real_personal_shares(self):
        solo = MonsterReward.objects.create(
            victory_id=uuid4(), monster_id=2, monster_name="Волк", player=self.alice, coins=1,
        )
        shared = MonsterReward.objects.create(
            victory_id=uuid4(), monster_id=3, monster_name="Страж", player=self.alice, coins=7, points=3,
        )
        shared.shares.create(player=self.alice, coins=3, points=1)
        shared.shares.create(player=self.bob, coins=4, points=2)
        orphan = MonsterReward.objects.create(
            victory_id=uuid4(), monster_id=4, monster_name="Вождь", player=None, coins=3, points=1,
        )
        orphan.shares.create(player=self.bob, coins=2, points=0)
        restore()
        restore()
        self.assertCountEqual(
            AutomaticGrant.objects.filter(source="VICTORY").values_list(
                "student_id", "resource", "amount", "created_at", "detail",
            ),
            [
                (self.alice.pk, "COINS", 1, solo.created_at, "Волк"),
                (self.alice.pk, "COINS", 3, shared.created_at, "Страж · в отряде"),
                (self.alice.pk, "POINTS", 1, shared.created_at, "Страж · в отряде"),
                (self.bob.pk, "COINS", 4, shared.created_at, "Страж · в отряде"),
                (self.bob.pk, "POINTS", 2, shared.created_at, "Страж · в отряде"),
                (self.bob.pk, "COINS", 2, orphan.created_at, "Вождь · в отряде"),
            ],
        )
