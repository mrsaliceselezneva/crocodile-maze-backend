from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from threading import Barrier
from urllib.parse import urlsplit

from django.core.files.base import ContentFile
from django.db import connections
from django.test import Client, TestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from expeditions.models import Membership, Progress, StudyGroup
from expeditions.test_game import assign, student
from users.testing import RoleTransactionTestCase, bearer_client

from .companions import active_companion, equipped, has_items
from .models import CompanionItem, InventoryItem
from .services import get_items
from .starter import BOW, DAGGER, LARGE_POTION, POTION, item
from .tests import INVENTORY, JSON, player

TRANSFER = f"{INVENTORY}companion/"
SHIELD = item(None, "Щит", "", "SHIELD", "QUICK", defense=2)


def exchange(client, pk, operation):
    return client.post(TRANSFER, {"id": pk, "operation": operation}, content_type=JSON)


class CompanionInventoryTests(TestCase):
    def setUp(self):
        self.group = StudyGroup.objects.create(name="Игра")
        self.student = student("student", self.group)
        self.client = bearer_client(self.student)
        self.bow, self.potion, self.dagger = get_items(self.student.pk)
        self.run = Progress.objects.create(
            assignment=assign(self.group), student=self.student, position=0, companion="SKELETON",
        )

    def send(self, pk, operation, status=200):
        response = exchange(self.client, pk, operation)
        self.assertEqual(response.status_code, status, response.content)
        if status == 200:
            self.assertEqual(response.json(), self.client.get(INVENTORY).json())
        return response.json().get("companion")

    def add(self, snapshot, slot="bag_1"):
        return self.student.inventory.items.create(slot=slot, snapshot=snapshot)

    def test_two_handed_or_weapon_and_shield_separate_from_hero(self):
        shield = self.add(SHIELD)
        companion = self.send(self.bow.pk, "EQUIP")
        self.assertEqual(companion["kind"], "SKELETON")
        self.assertEqual(companion["equip"], [])
        self.assertNotIn(self.dagger.pk, companion["pack"])
        self.assertEqual(equipped(self.student.pk)[0].snapshot, BOW)
        self.assertEqual(get_items(self.student.pk), [self.potion, self.dagger, shield])
        self.send(shield.pk, "EQUIP", 409)
        self.send(self.dagger.pk, "PACK", 409)
        self.send(self.bow.pk, "EQUIP", 404)
        self.send(companion["items"][0]["id"], "TAKE")
        self.assertFalse(has_items(self.student.pk))
        self.send(shield.pk, "EQUIP")
        self.send(self.dagger.pk, "EQUIP")
        self.assertEqual([row.snapshot for row in equipped(self.student.pk)], [SHIELD, DAGGER])
        self.send(self.potion.pk, "EQUIP", 409)

    def test_skeleton_cannot_receive_magic_or_equip_duplicate_weapons(self):
        for magic in (
            {**DAGGER, "magic_effect": "FIRE"}, {**SHIELD, "mana_cost": 1},
            {**DAGGER, "allowed_stats": ["intellect"]},
            *({**DAGGER, "effects": [{"code": code, "value": 1}]}
              for code in ("fire", "cold_damage", "poison", "mana", "THUNDER")),
        ):
            forbidden = self.add(magic)
            for operation in ("EQUIP", "PACK"):
                self.send(forbidden.pk, operation, 409)
            forbidden.delete()
        second = self.add(DAGGER)
        self.send(self.dagger.pk, "EQUIP")
        self.send(second.pk, "EQUIP", 409)
        self.send(second.pk, "PACK")
        self.assertEqual(len(equipped(self.student.pk)), 1)

    def test_ent_has_two_cells_and_no_equipment(self):
        self.run.companion = "ENT"
        self.run.save()
        large = self.add(LARGE_POTION)
        self.send(self.bow.pk, "EQUIP", 409)
        state = self.send(large.pk, "PACK")
        self.assertEqual(state["pack"], [])
        self.assertEqual(equipped(self.student.pk), [])
        self.send(self.potion.pk, "PACK", 409)
        self.send(state["items"][0]["id"], "TAKE")
        self.send(self.potion.pk, "PACK")
        state = self.send(self.dagger.pk, "PACK")
        self.assertEqual([row["slot"] for row in state["items"]], ["bag_1", "bag_2"])
        for row in state["items"]:
            self.send(row["id"], "TAKE")

    def test_companions_without_slots_never_accept_items(self):
        for kind in ("WOLF", "GOLEM", "FORGED", "BANSHEE"):
            with self.subTest(kind=kind):
                self.run.companion = kind
                self.run.save()
                state = self.client.get(INVENTORY).json()["companion"]
                self.assertEqual((state["kind"], state["equip"], state["pack"]), (kind, [], []))
                for operation in ("PACK", "EQUIP"):
                    self.send(self.bow.pk, operation, 409)
                self.assertFalse(has_items(self.student.pk))

    def test_no_exchange_during_fight_on_another_map_or_pending_loot(self):
        carried = self.send(self.potion.pk, "PACK")["items"][0]["id"]
        group = StudyGroup.objects.create(name="Вторая")
        member = Membership.objects.create(student=self.student, group=group)
        fight = Progress.objects.create(assignment=assign(group), student=self.student, position=3, battle={"home": 3})
        state = self.client.get(INVENTORY).json()
        self.assertTrue(state["in_battle"])
        for field in ("take", "pack", "equip"):
            self.assertEqual(state["companion"][field], [])
        self.send(carried, "TAKE", 409)
        self.send(self.bow.pk, "EQUIP", 409)
        fight.battle = {}
        fight.save()
        self.student.inventory.pending.create(progress=fight, membership=member, snapshot=POTION)
        self.send(carried, "TAKE", 409)
        self.send(self.dagger.pk, "PACK", 409)
        member.delete()
        self.send(carried, "TAKE")

    def test_closed_run_retains_items_until_reclaimed_and_hero_needs_room(self):
        carried = self.send(self.potion.pk, "PACK")["items"][0]["id"]
        self.run.finished_at = timezone.now()
        self.run.save()
        self.assertIsNone(active_companion(self.student.pk, timezone.now()))
        for slot in ("pocket_1", "bag_1", "bag_2", "bag_3"):
            self.add(POTION, slot)
        state = self.client.get(INVENTORY).json()["companion"]
        self.assertEqual((state["kind"], state["take"]), ("", []))
        self.send(carried, "TAKE", 409)
        self.send(self.dagger.pk, "EQUIP", 409)
        self.assertTrue(has_items(self.student.pk))
        self.student.inventory.items.get(slot="pocket_1").delete()
        self.assertIsNone(self.send(carried, "TAKE"))
        self.send(carried, "TAKE", 404)

    def test_image_is_private_and_follows_snapshot_both_ways(self):
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        self.bow.image.save("bow.png", ContentFile(b"original"))
        other = bearer_client(student("other"))
        with self.captureOnCommitCallbacks(execute=True):
            record = self.send(self.bow.pk, "EQUIP")["items"][0]
        url = urlsplit(record["item"]["image"]).path
        self.assertEqual(url, f"{TRANSFER}{record['id']}/image/")
        self.assertEqual(other.get(url).status_code, 404)
        self.assertEqual(exchange(other, record["id"], "TAKE").status_code, 404)
        self.assertEqual(self.client.get(f"{INVENTORY}{self.bow.pk}/image/").status_code, 404)
        self.assertEqual(b"".join(self.client.get(url).streaming_content), b"original")
        with self.captureOnCommitCallbacks(execute=True):
            self.send(record["id"], "TAKE")
        returned = InventoryItem.objects.get(snapshot=BOW)
        self.assertEqual(returned.image.name, self.bow.image.name)
        self.assertEqual(b"".join(self.client.get(f"{INVENTORY}{returned.pk}/image/").streaming_content), b"original")
        self.assertEqual(self.client.get(url).status_code, 404)
        with self.captureOnCommitCallbacks(execute=True):
            returned.delete()
        self.assertFalse(self.bow.image.storage.exists(self.bow.image.name))

    def test_request_validates_owner_and_operation(self):
        self.assertEqual(exchange(Client(), self.bow.pk, "PACK").status_code, 401)
        self.assertEqual(exchange(bearer_client(player("TEACHER")), self.bow.pk, "PACK").status_code, 403)
        foreign = get_items(student("other").pk)[0]
        self.send(foreign.pk, "EQUIP", 404)
        for body in (
            {"operation": "EQUIP", "id": True}, {"operation": "USE", "id": self.potion.pk},
            {"operation": "PACK", "id": str(self.potion.pk)}, {"id": self.potion.pk},
            {"operation": "TAKE", "id": 1, "owner": self.student.pk},
        ):
            self.assertEqual(self.client.post(TRANSFER, body, content_type=JSON).status_code, 400)
        self.assertFalse(CompanionItem.objects.exists())


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentTransferTests(RoleTransactionTestCase):
    def test_simultaneous_give_and_return_never_duplicate_item(self):
        group = StudyGroup.objects.create(name="Игра")
        user = student("runner", group)
        Progress.objects.create(assignment=assign(group), student=user, position=0, companion="ENT")
        _, potion, _ = get_items(user.pk)
        ready = Barrier(2, timeout=10)

        def run(pk, operation):
            try:
                client = bearer_client(user)
                ready.wait()
                return exchange(client, pk, operation).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(run, potion.pk, "PACK") for _ in range(2)]
            self.assertCountEqual([call.result() for call in calls], [200, 404])
            packed = CompanionItem.objects.get()
            calls = [pool.submit(run, packed.pk, "TAKE") for _ in range(2)]
            self.assertCountEqual([call.result() for call in calls], [200, 404])
        self.assertFalse(has_items(user.pk))
        self.assertEqual(InventoryItem.objects.filter(snapshot=POTION).count(), 1)
