from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, skipUnlessDBFeature
from django.utils import timezone

from inventory.models import Inventory, InventoryItem
from inventory.services import get_items
from inventory.starter import item
from users.models import Role, User
from users.testing import RoleTransactionTestCase, bearer_client

from .group_services import grant_steps
from .models import CodeforcesSync, Progress, StepBalance, StudentStats, StudyGroup
from .stats import MAX_STAT, stats_for
from .test_game import assign, path, student

URL = "/api/game/stats/"
BASE = {"strength": 1, "dexterity": 1, "intellect": 1, "max_health": 5, "max_mana": 5}
INITIAL = {
    **BASE, "mana": 5, "mana_limit": 5, "health": 5, "health_limit": 5, "points": 0, "revision": 0, "in_battle": False,
    "costs": {"strength": 5, "dexterity": 5, "intellect": 5, "max_health": 6, "max_mana": 6},
}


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
            {"costs": {"strength": 0}}, {"cost": 0},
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
            self.assertEqual(self.client.get(URL).json(), {**INITIAL, "points": 10, "health": 3})
        state = improve(self.client, "max_health").json()
        self.assertEqual(state, {**INITIAL, "max_health": 6, "health": 4, "health_limit": 6, "revision": 1, "points": 4})
        self.assertEqual(improve(self.client, revision=1).status_code, 409)
        self.assertEqual(self.client.get(URL).json(), state)
        self.assertEqual(StepBalance.objects.get().steps, 100)
        self.assertEqual(CodeforcesSync.objects.get().bonus, {"points": 109})
        self.assertEqual(Progress.objects.values().get(), previous)

    def test_independent_prices_and_shared_revision_past_old_limits(self):
        StudentStats.objects.create(student=self.player, points=500)
        expected = {**INITIAL, "costs": INITIAL["costs"].copy(), "points": 500}
        for stat in BASE:
            for _ in range(11):
                revision = expected["revision"]
                expected["points"] -= expected["costs"][stat]
                expected[stat] += 1
                expected["costs"][stat] = 5 + expected[stat] // 5
                expected["health"] = expected["health_limit"] = expected["max_health"]
                expected["mana"] = expected["mana_limit"] = expected["max_mana"]
                expected["revision"] += 1
                self.assertEqual(improve(self.client, stat, revision).json(), expected)
                self.assertEqual(improve(self.client, stat, revision).status_code, 409)
        self.assertEqual(self.client.get(URL).json(), expected)
        with self.assertNumQueries(1):
            self.assertEqual(stats_for(self.player.pk), {
                "strength": 12, "dexterity": 12, "intellect": 12, "max_health": 16, "max_mana": 16,
            })

    def test_health_advances_one_at_a_time_and_price_changes_at_ten(self):
        StudentStats.objects.create(student=self.player, points=37)
        for revision, hp in enumerate(range(6, 12)):
            state = improve(self.client, "max_health", revision).json()
            self.assertEqual((state["health"], state["max_health"]), (hp, hp))
            self.assertEqual(state["costs"]["max_health"], 6 if hp < 10 else 7)
            self.assertEqual(state["points"], 37 - 6 * (hp - 5) if hp <= 10 else 0)

    def test_exact_balance_covers_only_the_chosen_stat(self):
        StudentStats.objects.create(student=self.player, points=5, strength=4, intellect=5)
        for stat in ("max_health", "intellect"):
            self.assertEqual(improve(self.client, stat).status_code, 409)
        result = improve(self.client, "strength").json()
        self.assertEqual((result["strength"], result["points"], result["revision"]), (5, 0, 1))
        self.assertEqual(result["costs"], {"strength": 6, "dexterity": 5, "intellect": 6, "max_health": 6, "max_mana": 6})

    def test_storage_limit_rejects_overflow_without_spending(self):
        StudentStats.objects.create(
            student=self.player, points=5_000_000_000, max_health=MAX_STAT - 1, max_mana=MAX_STAT - 1,
            strength=MAX_STAT - 1, dexterity=MAX_STAT - 1, intellect=MAX_STAT - 1,
        )
        for revision, stat in enumerate(BASE):
            before = self.client.get(URL).json()
            result = improve(self.client, stat, revision).json()
            self.assertEqual(result[stat], MAX_STAT)
            self.assertEqual(result["points"], before["points"] - before["costs"][stat])
            self.assertEqual(improve(self.client, stat, revision + 1).status_code, 409)
            self.assertEqual(self.client.get(URL).json(), result)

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
        self.assertEqual(self.client.get(first_url).json()["health"], 3)
        self.assertEqual(self.client.get(second_url).json()["health"], 1)
        get_items(self.player.pk)
        InventoryItem.objects.create(
            inventory_id=self.player.pk, slot="armor_1",
            snapshot=item("armor", "Наруч", "", "ARMOR", "FULL", effect=("health", 6)),
        )
        stats = self.client.get(first_url).json()
        hero = self.client.get(path(first.assignment)).json()["hero"]
        self.assertEqual((stats["health"], stats["health_limit"], stats["max_health"]), (9, 11, 5))
        self.assertEqual(stats["costs"]["max_health"], 6)
        self.assertEqual((stats["health"], stats["health_limit"]), (hero["health"], hero["max_health"]))
        StudentStats.objects.create(student=self.player, points=14)
        state = self.client.post(second_url, {"stat": "max_health", "revision": 0}, content_type="application/json").json()
        self.assertEqual((state["health"], state["health_limit"], state["max_health"]), (6, 12, 6))
        self.assertEqual((state["points"], state["costs"]["max_health"]), (8, 6))
        Progress.objects.filter(pk=first.pk).update(battle={"defeated": True}, wounds=15)
        self.assertEqual(self.client.get(first_url).json()["health"], 0)
        self.assertEqual(self.client.get(URL).json()["health"], 0)
        self.assertEqual(self.client.get(second_url).json()["health"], 6)
        self.assertEqual(improve(self.client, "strength", revision=1).status_code, 409)

    def test_potion_clears_excess_wounds_after_removing_health_gear(self):
        group = StudyGroup.objects.create(name="Река")
        group.memberships.create(student=self.player)
        game = assign(group)
        run = Progress.objects.create(assignment=game, student=self.player, position=4, wounds=11)
        potion = next(entry for entry in get_items(self.player.pk) if entry.slot == "pocket_1")
        self.assertEqual(self.client.get(URL).json()["health"], 1)
        response = self.client.post(path(game) + "action/", {
            "action": "USE", "item_id": potion.pk, "revision": run.revision,
        }, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["hero"]["health"], 3)
        run.refresh_from_db()
        self.assertEqual(run.wounds, 2)
        self.assertEqual(self.client.get(URL).json()["health"], 3)

    def test_invalid_assignment_does_not_spend_points_or_reveal_another_players_wounds(self):
        group = StudyGroup.objects.create(name="Лес")
        game = assign(group)
        Progress.objects.create(assignment=game, student=student("other", group), position=4, wounds=8)
        self.assertEqual(self.client.get(URL, {"assignment_id": game.pk}).json()["health"], 5)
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
            {"strength": 0}, {"dexterity": 0}, {"intellect": 0},
            {"max_mana": 4}, {"max_health": 3}, {"max_health": 4}, {"points": -1},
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
        self.assertEqual(improve(self.client).json(), {**INITIAL, "strength": 2, "revision": 1, "points": 5})


class StudentProgressionMigrationTests(RoleTransactionTestCase):
    def test_keeps_upgrades_and_balances_and_limits_wounds_per_run_with_armor(self):
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        groups = [StudyGroup.objects.create(name=name) for name in ("А", "Б", "В")]
        first, second, third = [assign(group) for group in groups]
        before = MigrationExecutor(connection).migrate([("expeditions", "0014_group_invitations")]).apps
        old_stats = before.get_model("expeditions", "StudentStats")
        veteran = student("veteran", *groups)
        novice = student("novice", groups[0])
        old_stats.objects.create(
            student_id=veteran.pk, strength=6, dexterity=4, intellect=2, max_health=14, points=37, revision=9,
        )
        inventory = Inventory.objects.create(owner=veteran)
        for slot, bonus in (("armor_1", 3), ("armor_2", 2), ("bag_1", 10)):
            InventoryItem.objects.create(
                inventory=inventory, slot=slot,
                snapshot=item("armor", "Наруч", "", "ARMOR", "FULL", effect=("health", bonus)),
            )
        battle = {"round": 3, "remaining": 1}
        old_runs = before.get_model("expeditions", "Progress").objects
        critical = old_runs.create(
            assignment_id=first.pk, student_id=veteran.pk, position=4, wounds=17, moves=3, battle=battle,
        )
        light = old_runs.create(assignment_id=second.pk, student_id=veteran.pk, position=4, wounds=3)
        defeated = old_runs.create(
            assignment_id=third.pk, student_id=veteran.pk, position=4, wounds=19, battle={"defeated": True},
        )
        no_stats = old_runs.create(assignment_id=first.pk, student_id=novice.pk, position=3, wounds=9)

        MigrationExecutor(connection).migrate(latest)
        defeated = Progress.objects.get(pk=defeated.pk)
        stats = StudentStats.objects.get(student=veteran)
        self.assertEqual((stats.strength, stats.dexterity, stats.intellect), (6, 4, 2))
        self.assertEqual((stats.max_health, stats.points, stats.revision), (7, 37, 10))
        self.assertFalse(StudentStats.objects.filter(student=novice).exists())
        client = bearer_client(veteran)
        for run, wounds, health in ((critical, 11, 1), (light, 3, 9), (defeated, 19, 0)):
            run.refresh_from_db()
            self.assertEqual(run.wounds, wounds)
            state = client.get(URL, {"assignment_id": run.assignment_id}).json()
            self.assertEqual((state["max_health"], state["health_limit"], state["health"]), (7, 12, health))
        self.assertEqual((critical.position, critical.moves, critical.battle), (4, 3, battle))
        self.assertTrue(defeated.respawn_pending)
        no_stats.refresh_from_db()
        self.assertEqual(no_stats.wounds, 4)
        self.assertEqual(bearer_client(novice).get(URL).json(), {**INITIAL, "health": 1})

        MigrationExecutor(connection).migrate([("expeditions", "0014_group_invitations")])
        restored = old_stats.objects.get(student_id=veteran.pk)
        self.assertEqual((restored.max_health, restored.points, restored.strength), (14, 37, 6))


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
        self.assertEqual((stats.points, stats.revision, stats.dexterity + stats.intellect), (15, 1, 3))
