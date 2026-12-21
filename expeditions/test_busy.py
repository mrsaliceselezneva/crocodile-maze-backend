from unittest.mock import patch

from django.test import TestCase

from catalog.models import MonsterTemplate
from users.testing import bearer_client

from .models import Progress, StepBalance, StudyGroup
from .test_game import assign, camp_answer, move, path, student


class BusyCellTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = StudyGroup.objects.create(name="Первая")
        cls.game = assign(cls.group)
        cls.fighter = student("fighter", cls.group, steps=3)
        cls.player = student("player", cls.group, steps=3)
        monster = MonsterTemplate.objects.create(name="Страж", health=1, coins=4, intelligence="STATIC")
        maze = cls.game.maze
        maze.walls[0] = 0  # Со старта доступны и противник сверху, и костёр справа.
        maze.placements[3] = {"index": 3, "type": "MONSTER", "monster_id": monster.pk}
        maze.camps = 1
        maze.save(update_fields=["walls", "placements", "camps"])

    def setUp(self):
        self.enterContext(patch("expeditions.dice.randint", return_value=15))
        self.client = bearer_client(self.player)
        self.first = bearer_client(self.fighter)
        self.url = path(self.game)
        state = move(self.first, self.game).json()
        self.bow = next(weapon["id"] for weapon in state["hero"]["weapons"] if weapon["name"] == "Лук")

    def enter(self, **fields):
        return self.client.post(
            self.url + "move/", {"direction": "UP", "revision": 0, **fields},
            content_type="application/json",
        )

    def finish_fight(self):
        reply = self.first.post(
            self.url + "action/", {"action": "ATTACK", "revision": 1, "item_id": self.bow},
            content_type="application/json",
        )
        self.assertEqual(reply.json()["event"], "VICTORY")

    def test_warning_is_anonymous_and_only_confirmation_costs_a_step(self):
        for reply in (self.enter(), self.enter(confirmed=False)):
            self.assertEqual(reply.status_code, 409)
            self.assertEqual(reply.json(), {
                "code": "busy_cell",
                "detail": "Там уже идёт бой. Лучше пока туда не идти. Всё равно продолжить?",
            })
        self.assertFalse(Progress.objects.filter(student=self.player).exists())
        self.assertEqual(StepBalance.objects.get(student=self.player).steps, 3)
        entered = self.enter(confirmed=True).json()
        self.assertEqual((entered["position"], entered["steps"], entered["revision"]), (3, 2, 1))
        self.assertEqual(self.enter(confirmed=True).status_code, 409)
        self.finish_fight()
        own = self.client.get(self.url).json()
        self.assertEqual((own["battle"]["health"], own["hero"]["coins"], own["steps"]), (1, 0, 2))

    def test_no_busy_warning_while_defeated_player_waits_to_return(self):
        Progress.objects.filter(student=self.fighter).update(battle={"defeated": True})
        self.assertEqual(self.enter().status_code, 200)

    def test_player_can_turn_away_or_wait_for_the_fight_to_end(self):
        self.assertEqual(self.enter().status_code, 409)
        camp = move(self.client, self.game, "RIGHT").json()
        self.assertEqual((camp["position"], camp["steps"]), (1, 2))
        self.assertEqual(camp_answer(self.client, self.game, 1).status_code, 200)
        self.assertEqual(move(self.client, self.game, "LEFT", 2).status_code, 200)
        before = self.client.get(self.url).json()
        self.assertEqual(self.enter(revision=3).status_code, 409)
        self.assertEqual(self.client.get(self.url).json(), before)
        self.finish_fight()
        own = self.enter(revision=3).json()
        self.assertEqual((own["position"], own["steps"], own["battle"]["health"]), (3, 0, 1))

    def test_warning_keeps_facing_until_confirming_the_same_absolute_exit(self):
        self.enter(direction="RIGHT")
        self.assertEqual(camp_answer(self.client, self.game, 1).status_code, 200)
        previous = self.enter(direction="LEFT", revision=2).json()
        self.assertEqual(previous["facing"], "LEFT")
        self.assertEqual(self.enter(revision=3).json()["code"], "busy_cell")
        self.assertEqual(self.client.get(self.url).json(), {**previous, "event": None})
        confirmed = self.enter(revision=3, confirmed=True).json()
        self.assertEqual((confirmed["position"], confirmed["facing"], confirmed["steps"]), (3, "UP", 0))
        self.assertEqual(self.client.get(self.url).json(), {**confirmed, "event": None})

    def test_same_map_in_other_group_and_removed_fighter_do_not_warn(self):
        group = StudyGroup.objects.create(name="Вторая")
        other = assign(group, self.game.maze)
        newcomer = bearer_client(student("newcomer", group, steps=1))
        self.assertEqual(move(newcomer, other).status_code, 200)
        self.group.memberships.filter(student=self.fighter).delete()
        self.assertEqual(self.enter().status_code, 200)

    def test_confirmation_does_not_bypass_other_checks(self):
        for invalid in ("true", 1, None):
            self.assertEqual(self.enter(confirmed=invalid).status_code, 400)
        self.assertEqual(self.enter(confirmed=True, direction="LEFT").status_code, 409)
        self.assertEqual(self.enter(confirmed=True, revision=1).status_code, 409)
        StepBalance.objects.filter(student=self.player).update(steps=0)
        self.assertEqual(self.enter(confirmed=True).status_code, 409)
        self.assertFalse(Progress.objects.filter(student=self.player).exists())
