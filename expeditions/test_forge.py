from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from tempfile import TemporaryDirectory
from threading import Barrier

from django.core.files.base import ContentFile
from django.db import connections, transaction
from django.test import TestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from catalog.starter_catalog import ITEMS
from core.management_api import StateConflict
from inventory.models import CompanionItem, InventoryItem
from inventory.services import get_items, move_item
from users.testing import RoleTransactionTestCase, bearer_client

from . import forge, squad_gifts
from .models import Progress, Squad, StudyGroup
from .test_game import assign, path, student

SWORD = {
    **ITEMS["sabre"], "id": 91, "illustration": None, "damage": 3,
    "effects": [{"code": key, "value": value} for key, value in (
        ("attack", 2.8), ("fire", 1), ("cold_damage", 1), ("poison", 2),
    )],
}
SHIELD = {
    **ITEMS["wicker"], "id": 92, "illustration": None, "defense": 2,
    "effects": [{"code": "defense", "value": 3.5}],
}


def add(user, slot, snapshot):
    return InventoryItem.objects.create(inventory_id=user.pk, slot=slot, snapshot=snapshot)


def setup_forge():
    group = StudyGroup.objects.create(name="Кузница")
    user = student("smith", group, steps=5)
    progress = Progress.objects.create(assignment=assign(group), student=user, position=0, visited=[0])
    get_items(user.pk)
    scroll = add(user, "spell_1", {**ITEMS["call_forged"], "id": 90, "illustration": None})
    sword = add(user, "bag_1", SWORD)
    shield = add(user, "bag_2", SHIELD)
    request = {
        "revision": progress.revision, "action": "FORGE", "confirmed": True,
        "item_id": scroll.pk, "sword_id": sword.pk, "shield_id": shield.pk,
    }
    return user, progress, request


class ForgeTests(TestCase):
    def setUp(self):
        self.user, self.progress, self.body = setup_forge()
        self.client = bearer_client(self.user)
        self.url = path(self.progress.assignment)
        self.sword = InventoryItem.objects.get(pk=self.body["sword_id"])
        self.shield = InventoryItem.objects.get(pk=self.body["shield_id"])

    def act(self, **overrides):
        return self.client.post(self.url + "action/", {**self.body, **overrides}, content_type="application/json")

    def test_catalog_sabre_and_named_swords_must_be_real_weapons(self):
        bow, _, dagger = get_items(self.user.pk)[:3]
        for name in ("Меч-кладенец", "Старая САБЛЯ", "Клинок стража", "Серебряная шпага"):
            self.sword.snapshot = {**SWORD, "name": name}
            self.assertEqual(forge.options([self.sword, bow])["swords"][0]["name"], name)
        for name in ("Лучник", "Мечта", "Кинжал", "Посох", "Секира", "Лук-клинок", "Топор"):
            self.sword.snapshot = {**SWORD, "name": name}
            self.assertEqual(forge.options([self.sword, bow, dagger])["swords"], [])
        self.shield.snapshot["name"] = "Меч"
        self.assertEqual(forge.options([self.shield, bow, dagger])["swords"], [])

    def test_only_selected_items_consumed_and_values_match_preview(self):
        preview = self.client.get(self.url).json()["hero"]["forge"]
        self.assertEqual(preview, {
            "swords": [{"id": self.sword.pk, "name": SWORD["name"], "value": 9}],
            "shields": [{"id": self.shield.pk, "name": SHIELD["name"], "value": 5}],
        })
        # Перекладывание не меняет ID выбранного экземпляра.
        move_item(self.user.pk, self.shield.pk, "bag_3")
        move_item(self.user.pk, self.sword.pk, "right_hand")
        previous = {item.pk for item in get_items(self.user.pk)}
        response = self.act()
        self.assertEqual(response.status_code, 200, response.content)
        hero = response.json()["hero"]
        self.assertEqual((hero["companion"]["kind"], hero["companion"]["attack"], hero["companion"]["defense"]),
                         ("FORGED", 9, 5))
        self.assertEqual(hero["mana"], 5)
        self.progress.refresh_from_db()
        self.assertEqual((self.progress.forged_attack, self.progress.forged_defense), (9, 5))
        left = previous - {self.sword.pk, self.shield.pk}
        self.assertEqual({item.pk for item in get_items(self.user.pk)}, left)
        self.assertFalse(CompanionItem.objects.exists())
        self.assertEqual(self.act().status_code, 409)
        response = self.client.post(self.url + "action/", {
            "action": "DISMISS", "revision": self.progress.revision,
        }, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual({item.pk for item in get_items(self.user.pk)}, left)
        self.progress.refresh_from_db()
        self.assertEqual((self.progress.companion, self.progress.forged_attack, self.progress.forged_defense), ("", 0, 0))

    def test_wrong_items_or_missing_confirmation_never_spend_either_item(self):
        bow, potion, dagger = get_items(self.user.pk)[:3]
        unconfirmed = {k: v for k, v in self.body.items() if k != "confirmed"}
        response = self.client.post(self.url + "action/", unconfirmed, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("confirmed", response.json())
        for bad in (
            {"confirmed": False}, {"sword_id": self.shield.pk}, {"shield_id": self.sword.pk},
            {"sword_id": 0}, {"shield_id": True}, {"action": "SUMMON"}, {"action": "CAST"},
            {"confirmed": "true"}, {"confirmed": 1},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.act(**bad).status_code, 400)
        for bad in ({"sword_id": bow.pk}, {"sword_id": dagger.pk}, {"shield_id": potion.pk}, {"item_id": self.sword.pk}):
            with self.subTest(bad=bad):
                self.assertEqual(self.act(**bad).status_code, 409)
        self.assertTrue(InventoryItem.objects.filter(pk=self.sword.pk).exists())
        self.assertTrue(InventoryItem.objects.filter(pk=self.shield.pk).exists())
        self.progress.refresh_from_db()
        self.assertEqual(self.progress.companion, "")
        self.assertEqual(self.progress.revision, self.body["revision"])

    def test_spare_weapon_required_and_hidden_from_choices(self):
        self.user.inventory.items.filter(snapshot__category="WEAPON").exclude(pk=self.sword.pk).delete()
        self.assertEqual(forge.options(get_items(self.user.pk))["swords"], [])
        self.assertEqual(self.act().status_code, 409)
        self.assertTrue(InventoryItem.objects.filter(pk=self.sword.pk).exists())
        self.assertTrue(InventoryItem.objects.filter(pk=self.shield.pk).exists())

    def test_transferred_item_is_no_longer_available_and_does_not_consume_its_pair(self):
        other = student("other")
        get_items(other.pk)
        self.shield.inventory_id = other.pk
        self.shield.save()
        self.assertEqual(self.act().status_code, 409)
        self.assertTrue(InventoryItem.objects.filter(pk=self.sword.pk, inventory_id=self.user.pk).exists())
        self.assertTrue(InventoryItem.objects.filter(pk=self.shield.pk, inventory_id=other.pk).exists())

    def test_consumed_weapon_cannot_be_reclaimed_or_received_as_a_gift(self):
        now = timezone.now()
        squad = Squad(assignment=self.progress.assignment, gift={
            "item_id": self.sword.pk, "sender_id": self.user.pk, "until": (now + timedelta(minutes=3)).isoformat(),
        })
        self.assertTrue(squad_gifts.current(squad, now))
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        self.sword.image.save("sabre.png", ContentFile(b"original"))
        with self.captureOnCommitCallbacks(execute=True):
            forge.create(self.progress, self.sword.pk, self.shield.pk)
        self.assertFalse(self.sword.image.storage.exists(self.sword.image.name))
        self.assertIsNone(squad_gifts.current(squad, now))
        with self.assertRaises(StateConflict):
            forge.create(self.progress, self.sword.pk, self.shield.pk)
        self.assertFalse(CompanionItem.objects.exists())

    def test_rollback_restores_both_items_and_their_images(self):
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        self.shield.image.save("shield.png", ContentFile(b"original"))
        with self.captureOnCommitCallbacks(execute=True), self.assertRaises(RuntimeError), transaction.atomic():
            forge.create(self.progress, self.sword.pk, self.shield.pk)
            raise RuntimeError("Ход отменён")
        self.assertEqual(InventoryItem.objects.filter(pk__in=[self.sword.pk, self.shield.pk]).count(), 2)
        self.assertTrue(self.shield.image.storage.exists(self.shield.image.name))


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentForgeTests(RoleTransactionTestCase):
    def test_duplicate_request_only_consumes_selected_pair_once(self):
        user, progress, request = setup_forge()
        url = path(progress.assignment) + "action/"
        ready = Barrier(2, timeout=10)

        def run():
            try:
                client = bearer_client(user)
                ready.wait()
                return client.post(url, request, content_type="application/json").status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(run) for _ in range(2)]
            self.assertCountEqual([call.result() for call in calls], [200, 409])
        self.assertEqual(len(get_items(user.pk)), 4)
        progress.refresh_from_db()
        self.assertEqual((progress.companion, progress.forged_attack, progress.forged_defense), ("FORGED", 9, 5))
