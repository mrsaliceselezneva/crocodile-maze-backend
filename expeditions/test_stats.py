from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from django.db import IntegrityError, connections, transaction
from django.test import Client, TestCase, skipUnlessDBFeature
from django.utils import timezone

from inventory.models import Inventory, InventoryItem
from inventory.services import get_items
from inventory.starter import item
from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .group_services import grant_steps
from .models import CodeforcesSync, Progress, StepBalance, StudentStats, StudyGroup
from .stats import stats_for
from .test_game import assign, path, student

URL = "/api/game/stats/"
BASE = {"strength": 1, "dexterity": 1, "intellect": 1, "max_health": 10}
INITIAL = {**BASE, "health": 10, "health_limit": 10, "points": 0, "revision": 0, "in_battle": False}


def improve(client, stat="strength", revision=0, **extra):
    return client.post(URL, {"stat": stat, "revision": revision, **extra}, content_type="application/json")


class StudentStatsTests(TestCase):
    def setUp(self):
        self.player = student("student")
        self.client = bearer_client(self.player)

    def test_base_stats_before_first_reward_do_not_create_a_character(self):
        response = self.client.get(URL)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.json(), INITIAL)
        with self.assertNumQueries(1):
            self.assertEqual(stats_for(self.player.pk), BASE)
        self.assertEqual(improve(self.client).status_code, 409)
        self.assertFalse(Inventory.objects.exists())
        self.assertFalse(StudentStats.objects.exists())
        self.assertFalse(StepBalance.objects.exists())
        self.assertFalse(CodeforcesSync.objects.exists())

    def test_only_own_stats_and_strict_commands(self):
        self.assertEqual(Client().get(URL).status_code, 401)
        self.assertEqual(improve(Client()).status_code, 401)
        for code in ("GUEST", "ADMIN", "TEACHER"):
            user = User.objects.create_user(username=code, role=Role.objects.get(code=code))
            client = bearer_client(user)
            self.assertEqual(client.get(URL).status_code, 403)
            self.assertEqual(improve(client).status_code, 403)
        other = student("other")
        StudentStats.objects.create(student=other, points=50, strength=3)
        self.assertEqual(self.client.get(URL, {"student_id": other.pk}).json(), INITIAL)
        StudentStats.objects.create(student=self.player, points=20)
        for fields in (
            {"student_id": other.pk}, {"points": 100}, {"value": 6}, {"strength": 5},
            {"stat": "points"}, {"stat": "revision"}, {"stat": "health"}, {"stat": None},
            *({"revision": bad} for bad in (False, 0.0, "0", -1, 2**63, None)),
        ):
            with self.subTest(fields=fields):
                self.assertEqual(improve(self.client, **fields).status_code, 400)
        self.assertEqual(self.client.get(URL).json(), {**INITIAL, "points": 20})
        self.assertEqual(improve(self.client).status_code, 200)
        self.assertEqual(bearer_client(other).get(URL).json(), {**INITIAL, "points": 50, "strength": 3})

    def test_legacy_rewards_count_once_and_admin_steps_do_not_count(self):
        group = StudyGroup.objects.create(name="Лес")
        group.memberships.create(student=self.player)
        admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        grant_steps(group, admin, self.player.pk, 100, uuid4())
        self.assertEqual(self.client.get(URL).json(), INITIAL)
        game = assign(group)
        Progress.objects.create(
            assignment=game, student=self.player, position=4, visited=[0, 3, 4], wounds=2, moves=2,
        )
        previous = Progress.objects.values().get()
        CodeforcesSync.objects.create(student=self.player, bonus={"points": 109}, solved=9)
        for _ in range(2):
            self.assertEqual(self.client.get(URL).json(), {**INITIAL, "points": 10, "health": 8})
        state = improve(self.client, "max_health").json()
        self.assertEqual(state, {**INITIAL, "max_health": 12, "health_limit": 12, "revision": 1})
        self.assertEqual(improve(self.client, revision=1).status_code, 409)
        self.assertEqual(self.client.get(URL).json(), state)
        self.assertEqual(StepBalance.objects.get().steps, 100)
        self.assertEqual(CodeforcesSync.objects.get().bonus, {"points": 109})
        self.assertEqual(Progress.objects.values().get(), previous)

    def test_upgrade_prices_limits_and_version_are_shared_across_stats(self):
        StudentStats.objects.create(student=self.player, points=210)
        expected = {**INITIAL, "points": 210}
        for stat in BASE:
            for _ in range(5):
                revision = expected["revision"]
                expected[stat] += 2 if stat == "max_health" else 1
                expected["health"] = expected["health_limit"] = expected["max_health"]
                expected["revision"] += 1
                expected["points"] -= 10
                self.assertEqual(improve(self.client, stat, revision).json(), expected)
                self.assertEqual(improve(self.client, stat, revision).status_code, 409)
            self.assertEqual(improve(self.client, stat, expected["revision"]).status_code, 409)
        self.assertEqual(self.client.get(URL).json(), expected)
        with self.assertNumQueries(1):
            self.assertEqual(stats_for(self.player.pk), {
                "strength": 6, "dexterity": 6, "intellect": 6, "max_health": 20,
            })

    def test_current_health_uses_selected_run_and_equipment_including_after_upgrade(self):
        def start(name, wounds):
            group = StudyGroup.objects.create(name=name)
            group.memberships.create(student=self.player)
            return Progress.objects.create(
                assignment=assign(group), student=self.player, position=4, visited=[0, 3, 4], wounds=wounds,
            )

        first, second = start("Лес", 2), start("Гора", 6)
        first_url = f"{URL}?assignment_id={first.assignment_id}"
        second_url = f"{URL}?assignment_id={second.assignment_id}"
        self.assertIsNone(self.client.get(URL).json()["health"])
        self.assertEqual(self.client.get(first_url).json()["health"], 8)
        self.assertEqual(self.client.get(second_url).json()["health"], 4)
        get_items(self.player.pk)
        InventoryItem.objects.create(
            inventory_id=self.player.pk, slot="armor_1",
            snapshot=item("armor", "Наруч", "", "ARMOR", "FULL", effect=("health", 3)),
        )
        stats = self.client.get(first_url).json()
        hero = self.client.get(path(first.assignment)).json()["hero"]
        self.assertEqual((stats["health"], stats["health_limit"], stats["max_health"]), (11, 13, 10))
        self.assertEqual((stats["health"], stats["health_limit"]), (hero["health"], hero["max_health"]))
        StudentStats.objects.create(student=self.player, points=10)
        state = self.client.post(second_url, {"stat": "max_health", "revision": 0}, content_type="application/json").json()
        self.assertEqual((state["health"], state["health_limit"], state["max_health"]), (9, 15, 12))
        Progress.objects.filter(pk=first.pk).update(battle={"defeated": True}, wounds=15)
        self.assertEqual(self.client.get(first_url).json()["health"], 0)
        self.assertEqual(self.client.get(URL).json()["health"], 0)
        self.assertEqual(self.client.get(second_url).json()["health"], 9)

    def test_invalid_assignment_does_not_spend_points_or_reveal_another_players_wounds(self):
        group = StudyGroup.objects.create(name="Лес")
        game = assign(group)
        Progress.objects.create(assignment=game, student=student("other", group), position=4, wounds=8)
        self.assertEqual(self.client.get(URL, {"assignment_id": game.pk}).json()["health"], 10)
        StudentStats.objects.create(student=self.player, points=10)
        for value in ("0", "abc", "1&assignment_id=2"):
            url = f"{URL}?assignment_id={value}"
            self.assertEqual(self.client.get(url).status_code, 400)
            result = self.client.post(url, {"stat": "max_health", "revision": 0}, content_type="application/json")
            self.assertEqual(result.status_code, 400)
        self.assertEqual(StudentStats.objects.get().points, 10)

    def test_database_rejects_levels_outside_the_progression(self):
        StudentStats.objects.create(student=self.player)
        for data in (
            {"strength": 0}, {"dexterity": 7}, {"intellect": 7},
            {"max_health": 8}, {"max_health": 11}, {"max_health": 22}, {"points": -1},
        ):
            with self.assertRaises(IntegrityError), transaction.atomic():
                StudentStats.objects.update(**data)

    def test_only_an_active_battle_blocks_upgrades(self):
        group = StudyGroup.objects.create(name="Лес")
        group.memberships.create(student=self.player)
        game = assign(group)
        StudentStats.objects.create(student=self.player, points=10)
        Progress.objects.create(assignment=game, student=self.player, position=4, battle={"round": 1})
        self.assertEqual(improve(self.client).status_code, 409)
        self.assertEqual(self.client.get(URL).json(), {**INITIAL, "in_battle": True, "points": 10})
        game.ended_at = timezone.now()
        game.save(update_fields=["ended_at"])
        self.assertEqual(improve(self.client).json(), {**INITIAL, "strength": 2, "revision": 1})


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentUpgradeTests(RoleTransactionTestCase):
    def test_two_first_upgrades_with_same_revision_spend_only_once(self):
        player = student("student")
        CodeforcesSync.objects.create(student=player, bonus={"points": 200})
        barrier = Barrier(2, timeout=10)

        def submit(stat):
            try:
                client = bearer_client(player)
                barrier.wait()
                return improve(client, stat).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(submit, ("dexterity", "intellect"))), [200, 409])
        stats = StudentStats.objects.get(student=player)
        self.assertEqual((stats.points, stats.revision, stats.dexterity + stats.intellect), (10, 1, 3))
