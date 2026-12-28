from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from catalog.models import ItemTemplate
from expeditions.companions import daily_upkeep
from expeditions.game_rules import midnight
from expeditions.models import Assignment, Progress, StepBalance, StudentStats, StudyGroup
from expeditions.test_game import assign, student
from expeditions.test_stats import URL as STATS, improve
from users.testing import bearer_client

from .services import get_items, in_combat
from .starter import POTION
from .test_companions import exchange
from .test_discard import discard
from .tests import INVENTORY, player
from .trade import active_loot, place_loot, resolve_loot


class PrivateInventoryTests(TestCase):
    def setUp(self):
        self.teacher = player("TEACHER")
        self.admin = player("ADMIN")
        self.group = StudyGroup.objects.create(name="Класс", teacher=self.teacher, creator=self.admin)
        self.public = assign(self.group)
        self.student = student("student", self.group)
        self.client = bearer_client(self.teacher)

    def start(self, owner, **fields):
        game = Assignment.objects.create(
            private_owner=owner, private_source=self.public, maze=self.public.maze, maze_code=self.public.maze_code,
        )
        return Progress.objects.create(student=owner, assignment=game, position=0, **fields)

    def test_teacher_battle_locks_only_own_gear_and_stats_until_access_lost(self):
        self.start(self.teacher, battle={"home": 3}, wounds=2, mana_spent=1)
        self.start(self.admin)
        StudentStats.objects.create(student=self.teacher, points=10)
        stats = self.client.get(STATS, {"assignment_id": self.public.pk}).json()
        self.assertEqual((stats["health"], stats["mana"], stats["in_battle"]), (3, 4, True))
        self.assertEqual(improve(self.client).status_code, 409)
        self.assertTrue(self.client.get(INVENTORY).json()["in_battle"])
        self.assertFalse(in_combat(self.student.pk))
        self.assertFalse(in_combat(self.admin.pk))
        self.group.teacher = None
        self.group.save(update_fields=["teacher"])
        self.assertFalse(in_combat(self.teacher.pk))
        self.assertEqual(improve(self.client).status_code, 200)

    def test_admin_can_resolve_overflow_loot_without_group_membership(self):
        run = self.start(self.admin)
        items = get_items(self.admin.pk)
        inventory = self.admin.inventory
        for slot in ("bag_1", "bag_2", "bag_3"):
            items.append(inventory.items.create(slot=slot, snapshot=POTION))
        sword = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", damage=1, is_equippable=True, equipment_slot="hands",
        )
        self.assertFalse(place_loot(inventory, items, sword, run))
        loot = active_loot(self.admin.pk, timezone.now()).get()
        self.assertIsNone(loot.membership_id)
        self.assertFalse(active_loot(self.student.pk, timezone.now()).exists())
        self.assertEqual(discard(bearer_client(self.admin), items[-1]).status_code, 409)
        resolve_loot(self.admin.pk, loot, "TAKE", [items[-1].pk])
        self.assertFalse(inventory.pending.exists())
        self.assertTrue(inventory.items.filter(snapshot__id=sword.pk).exists())

    def test_teacher_ent_upkeep_and_storage_are_personal(self):
        now = timezone.now()
        self.start(self.teacher, companion="ENT", companion_day=midnight(now).date() - timedelta(days=1))
        StepBalance.objects.create(student=self.teacher, steps=5)
        potion = get_items(self.teacher.pk)[1]
        self.assertEqual(exchange(self.client, potion.pk, "PACK").status_code, 200)
        self.assertNotIn("companion", bearer_client(self.student).get(INVENTORY).json())
        daily_upkeep(now)
        daily_upkeep(now)
        self.assertEqual(StepBalance.objects.get(student=self.teacher).steps, 4)
        self.assertFalse(StepBalance.objects.filter(student=self.student).exists())
