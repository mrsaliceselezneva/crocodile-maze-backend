from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.db import connections
from django.test import Client, TestCase, skipUnlessDBFeature

from expeditions.models import Membership, Progress, StudyGroup
from expeditions.test_game import assign, student
from users.testing import RoleTransactionTestCase, bearer_client

from .models import InventoryItem
from .services import get_items
from .starter import POTION
from .tests import INVENTORY, JSON, player

DISCARD = f"{INVENTORY}discard/"


def discard(client, entry):
    return client.post(DISCARD, {"id": entry.pk}, content_type=JSON)


class DiscardTests(TestCase):
    def setUp(self):
        self.student = student("student")
        self.client = bearer_client(self.student)
        self.bow, self.potion, self.dagger = get_items(self.student.pk)

    def test_discard_returns_new_inventory_and_protects_last_weapon_even_in_pocket(self):
        response = discard(self.client, self.bow)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), self.client.get(INVENTORY).json())
        self.assertEqual(discard(self.client, self.bow).status_code, 404)
        self.assertEqual(discard(self.client, self.dagger).status_code, 409)
        self.assertEqual(discard(self.client, self.potion).status_code, 200)
        self.assertEqual(InventoryItem.objects.get(), self.dagger)
        self.assertEqual(self.student.inventory.coins, 0)

    def test_only_own_items_and_strict_json(self):
        self.assertEqual(discard(Client(), self.bow).status_code, 401)
        for role in ("GUEST", "TEACHER"):
            self.assertEqual(discard(bearer_client(player(role)), self.bow).status_code, 403)
        self.assertEqual(discard(bearer_client(player("ADMIN")), self.bow).status_code, 404)
        for body in (
            {}, {"id": self.bow.pk, "owner": self.student.pk},
            *({"id": value} for value in (True, "1", 1.0, -1, 0, None)),
        ):
            self.assertEqual(self.client.post(DISCARD, body, content_type=JSON).status_code, 400)
        self.assertEqual(InventoryItem.objects.count(), 3)

    def test_no_discard_during_a_fight_or_a_pending_loot_choice(self):
        group = StudyGroup.objects.create(name="Игра")
        member = Membership.objects.create(student=self.student, group=group)
        run = Progress.objects.create(
            assignment=assign(group), student=self.student, position=3, battle={"home": 3},
        )
        self.assertEqual(discard(self.client, self.potion).status_code, 409)
        run.battle = {}
        run.save()
        self.student.inventory.pending.create(progress=run, membership=member, snapshot=POTION)
        self.assertEqual(discard(self.client, self.potion).status_code, 409)
        self.assertEqual(InventoryItem.objects.count(), 3)
        member.delete()
        self.assertEqual(discard(self.client, self.potion).status_code, 200)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentDiscardTests(RoleTransactionTestCase):
    def test_simultaneous_discards_preserve_a_weapon(self):
        user = student("runner")
        bow, _, dagger = get_items(user.pk)
        barrier = Barrier(2, timeout=10)

        def run(entry):
            try:
                client = bearer_client(user)
                barrier.wait()
                return discard(client, entry).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(run, [bow, dagger])), [200, 409])
        self.assertEqual(InventoryItem.objects.filter(snapshot__category="WEAPON").count(), 1)
