"""Совместные встречи от голосования до результата через API ученика и учителя."""
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from catalog.models import ItemTemplate, MonsterReward, MonsterRewardShare, MonsterTemplate
from core.management_api import StateConflict
from inventory.models import InventoryItem
from inventory.trade import receive_reward
from users.models import Role, User
from users.testing import bearer_client

from .models import AutomaticGrant, Progress, Squad, StudentStats, StudyGroup
from .test_game import assign, path, start, student
from .test_patrol import board, instance


class SquadEncounterTests(TestCase):
    def setUp(self):
        teacher = User.objects.create_user(username="teacher", role=Role.objects.get(code="TEACHER"))
        self.teacher = bearer_client(teacher)
        self.group = StudyGroup.objects.create(name="Лес", allow_squads=True, teacher=teacher)
        self.group_url = f"/api/admin/groups/{self.group.pk}/"
        self.enemy = MonsterTemplate.objects.create(name="Волк", health=4, coins=5, intelligence="STATIC")
        self.attack = self.enemy.attacks.create(effect="DAMAGE", value=2, speed=2)
        self.game = assign(self.group, board(3, [instance(1, self.enemy)]))
        self.url = path(self.game)
        self.alice, self.bob, self.eve = [student(name, self.group, steps=4) for name in ("alice", "bob", "eve")]
        self.clients = {p: bearer_client(p) for p in (self.alice, self.bob, self.eve)}
        self.bows = {}
        self.clock = self.enterContext(patch("expeditions.game.current_time", return_value=timezone.now()))
        self.enterContext(patch("expeditions.dice.randint", return_value=15))
        for player, client in self.clients.items():
            state = start(client, self.game).json()
            self.bows[player] = state["hero"]["weapons"][0]["id"]
        self.join(self.bob)

    def state(self, player):
        response = self.clients[player].get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def post(self, player, route, *, status=200, **data):
        if "revision" not in data:
            data["revision"] = self.state(player)["revision"]
        response = self.clients[player].post(self.url + route + "/", data, content_type="application/json")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def join(self, member):
        self.post(self.alice, "squad", action="INVITE", student_id=member.pk)
        self.post(member, "squad", action="ACCEPT")

    def enter(self):
        proposal = self.post(self.alice, "move", direction="RIGHT")
        self.assertEqual((proposal["position"], proposal["steps"], proposal["battle"]), (0, 5, None))
        return self.post(self.bob, "squad", action="CONFIRM")

    def hit(self, player, **kwargs):
        return self.post(player, "action", action="ATTACK", item_id=self.bows[player], **kwargs)

    def test_skeleton_acts_with_owner_and_only_one_monster_response_after_both_players(self):
        self.enemy.health = 12
        self.enemy.save()
        self.attack.value = 1
        self.attack.save()
        Progress.objects.filter(student=self.alice).update(companion="SKELETON")
        squad = self.enter()["squad"]
        self.assertEqual(squad["order"], [self.alice.pk, self.bob.pk])
        self.assertEqual(squad["members"][0]["companion_kind"], "SKELETON")
        self.assertIn("avatar", squad["members"][0])
        self.assertIsNone(squad["members"][1]["companion_kind"])
        self.post(self.alice, "action", action="COMPANION_GUARD")
        strike = self.post(self.alice, "action", action="COMPANION_ATTACK")
        self.assertEqual((strike["battle"]["remaining"], strike["hero"]["health"]), (2, 2))
        self.assertEqual(strike["hero"]["companion"]["remaining"], 0)
        self.assertEqual(self.hit(self.alice)["hero"]["health"], 2)
        self.assertEqual(self.state(self.bob)["squad"]["turn_id"], self.bob.pk)
        self.hit(self.bob)
        first = self.state(self.alice)
        self.assertEqual(first["squad"]["turn_id"], self.alice.pk)
        self.assertEqual(first["hero"]["companion"]["remaining"], 2)
        self.assertEqual(first["battle"]["round"], 2)
        self.assertEqual(sum("Ход противника" in row for row in first["log"]), 1)

    def test_vote_starts_one_fight_and_a_replayed_command_cannot_repeat_the_reward(self):
        entered = self.enter()
        self.assertEqual((entered["position"], entered["steps"], entered["battle"]["health"]), (1, 4, 4))
        self.assertEqual(entered["squad"]["turn_id"], self.alice.pk)
        self.hit(self.bob, status=409)
        self.post(self.eve, "move", direction="RIGHT", status=409)
        hit = self.hit(self.alice)
        self.assertEqual((hit["battle"]["health"], hit["hero"]["health"]), (2, 5))
        self.hit(self.bob, revision=entered["revision"], status=409)
        partner = self.state(self.bob)
        self.assertEqual((partner["battle"]["health"], partner["hero"]["health"]), (2, 5))
        self.assertEqual(partner["squad"]["turn_id"], self.bob.pk)
        won = self.hit(self.bob, revision=partner["revision"])
        self.hit(self.bob, revision=partner["revision"], status=409)
        alice = self.state(self.alice)
        self.assertEqual((won["event"], won["battle"], alice["battle"]), ("VICTORY", None, None))
        self.assertEqual(won["log"], alice["log"])
        self.assertEqual(sorted([won["hero"]["coins"], alice["hero"]["coins"]]), [2, 3])
        self.assertEqual((won["steps"], alice["steps"]), (4, 4))
        self.assertEqual(MonsterReward.objects.count(), 1)
        self.assertEqual(Progress.objects.filter(assignment=self.game, after_victory=True).count(), 2)
        self.game.refresh_from_db()
        self.assertEqual((self.game.patrol_turn, self.game.slain), (1, [1]))

    def test_chest_requires_unanimous_open_and_gives_one_item_without_extra_steps(self):
        self.enterContext(patch("expeditions.chests.randbelow", return_value=9999))
        prize = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", damage=2, is_equippable=True, equipment_slot="hands",
        )
        mimic = MonsterTemplate.objects.create(name="Мимик", health=1, coins=4, kind="MIMIC", drop_item=prize)
        maze = self.game.maze
        maze.placements[-1] = {"index": 1, "type": "CHEST", "monster_id": mimic.pk}
        maze.save(update_fields=["placements"])
        self.assertTrue(self.enter()["can_open"])
        proposal = self.post(self.bob, "action", action="OPEN")
        self.assertEqual(proposal["squad"]["proposal"]["direction"], "OPEN")
        self.assertIsNone(self.state(self.alice)["encounter"])
        opened = self.post(self.alice, "squad", action="CONFIRM")
        self.assertEqual((opened["encounter"]["kind"], opened["squad"]["turn_id"]), ("MIMIC", self.bob.pk))
        with patch("catalog.rewards.randbelow", return_value=0) as drop:
            won = self.hit(self.bob)
            drop.assert_called_once()
        self.assertEqual((won["event"], won["steps"], self.state(self.alice)["steps"]), ("VICTORY", 4, 4))
        self.assertEqual(InventoryItem.objects.filter(snapshot__id=prize.pk).count(), 1)
        self.game.refresh_from_db()
        self.assertEqual((self.game.looted_mimics, self.game.slain), ([1], [1]))

    def test_failed_second_payment_rolls_back_first_payment_and_all_shares(self):
        self.enter()
        self.hit(self.alice)
        before = self.state(self.bob)

        def fail_second(user_id, share, *, progress):
            if user_id == self.alice.pk:
                raise StateConflict("Выдача прервана.")
            return receive_reward(user_id, share, progress=progress)

        with patch("expeditions.squad_combat.receive_reward", side_effect=fail_second) as payment:
            self.hit(self.bob, status=409)
            self.assertEqual(payment.call_count, 2)
        self.assertFalse(MonsterReward.objects.exists())
        self.assertFalse(MonsterRewardShare.objects.exists())
        self.assertFalse(AutomaticGrant.objects.filter(source="VICTORY").exists())
        self.assertEqual(self.state(self.bob), before)
        self.assertEqual(self.hit(self.bob)["event"], "VICTORY")
        self.assertEqual(MonsterReward.objects.get().shares.count(), 2)

    def test_escape_releases_only_one_member_and_preserves_partial_damage(self):
        self.enter()
        self.hit(self.alice)
        with patch("expeditions.combat.randrange", return_value=0):
            escaped = self.post(self.bob, "action", action="FLEE")
        self.assertEqual((escaped["position"], escaped["battle"], escaped["steps"]), (0, None, 4))
        self.assertFalse(Squad.objects.exists())
        self.post(self.bob, "move", direction="RIGHT", status=409)
        self.assertEqual(self.state(self.alice)["battle"]["health"], 2)
        self.assertEqual(self.state(self.alice)["hero"]["health"], 3)
        self.assertEqual(self.hit(self.alice)["hero"]["coins"], 5)
        self.assertEqual(self.state(self.bob)["hero"]["coins"], 0)

    @patch("expeditions.combat.randrange", return_value=0)
    def test_last_player_escapes_and_first_player_dies_in_one_request(self, roll):
        self.attack.value = 7
        self.attack.save()
        self.enter()
        self.hit(self.alice)
        escaped = self.post(self.bob, "action", action="FLEE")
        self.assertEqual((escaped["event"], escaped["position"], escaped["battle"]), ("FLEE", 0, None))
        self.assertFalse(escaped["respawn_pending"])
        self.assertIsNone(escaped["movement_locked_until"])
        lost = self.state(self.alice)
        self.assertTrue(lost["respawn_pending"])
        self.assertIsNotNone(lost["movement_locked_until"])
        self.assertFalse(Squad.objects.exists())
        self.assertFalse(MonsterReward.objects.exists())
        self.game.refresh_from_db()
        self.assertEqual((self.game.fallen_cells, self.game.slain), ([1], []))
        roll.assert_called_once_with(100)

    @patch("expeditions.companion_combat.randrange", return_value=0)
    def test_banshee_releases_only_her_owner_and_keeps_the_final_hit(self, chance):
        Progress.objects.filter(student=self.alice).update(companion="BANSHEE")
        self.attack.value = 10
        self.attack.save()
        self.enter()
        self.hit(self.alice)
        reply = self.post(self.bob, "action", action="END_TURN")
        self.assertEqual((reply["event"], reply["position"], reply["hero"]["health"]), ("END_TURN", 1, 5))
        escaped = self.state(self.alice)
        self.assertEqual((escaped["position"], escaped["battle"]), (0, None))
        self.assertEqual((escaped["hero"]["health"], escaped["hero"]["companion"]["daily_cost"]), (1, 2))
        self.assertFalse(Squad.objects.exists())
        self.assertEqual(self.state(self.bob)["battle"]["health"], 2)
        self.assertEqual(self.hit(self.bob)["hero"]["coins"], 5)
        self.assertFalse(Progress.objects.get(student=self.alice).after_victory)
        chance.assert_called_once_with(100)

    @patch("expeditions.companion_combat.randrange", return_value=0)
    def test_banshee_rescues_proposer_from_patrol_and_ally_remains_in_battle(self, chance):
        Progress.objects.filter(student=self.alice).update(companion="BANSHEE")
        self.enemy.intelligence, self.enemy.radius, self.enemy.health = "SMART", 2, 2
        self.enemy.save()
        self.attack.value = 7
        self.attack.save()
        maze = self.game.maze
        maze.placements[-1] = instance(2, self.enemy)
        maze.save(update_fields=["placements"])
        confirmed = self.enter()
        self.assertEqual((confirmed["event"], confirmed["position"], confirmed["steps"]), ("MOVE", 1, 4))
        self.assertTrue(confirmed["battle"]["monster_first"])
        rescued = self.state(self.alice)
        self.assertEqual((rescued["position"], rescued["steps"], rescued["hero"]["health"]), (0, 4, 1))
        self.assertIsNone(rescued["battle"])
        self.assertIsNone(rescued["movement_locked_until"])
        self.assertEqual(self.hit(self.bob)["event"], "VICTORY")
        chance.assert_called_once_with(100)

    def test_only_the_defeated_player_returns_to_start_and_waits_until_midnight(self):
        self.attack.value = 7
        self.attack.save()
        self.enter()
        self.hit(self.alice)
        self.post(self.bob, "action", action="END_TURN")
        lost = self.state(self.alice)
        self.assertTrue(lost["respawn_pending"])
        self.assertFalse(Squad.objects.exists())
        returned = self.post(self.alice, "action", action="RESPAWN")
        self.assertEqual(returned["position"], 0)
        self.assertIsNotNone(returned["movement_locked_until"])
        self.assertIsNone(self.state(self.bob)["movement_locked_until"])
        self.assertEqual(self.hit(self.bob)["hero"]["coins"], 5)
        self.post(self.alice, "move", direction="RIGHT", status=409)

    def test_defeat_clears_only_the_fallen_members_map_memory(self):
        for player in self.clients:
            StudentStats.objects.create(student=player, intellect=10)
        self.attack.value = 7
        self.attack.save()
        self.join(self.eve)
        self.enter()
        self.post(self.eve, "squad", action="CONFIRM")
        route = [{"index": 0, "path": 8}, {"index": 1, "path": 4}]
        self.assertEqual(self.state(self.alice)["memory"], route)

        order = self.hit(self.alice)["squad"]["order"]
        by_id = {p.pk: p for p in (self.bob, self.eve)}
        for uid in order[1:]:
            self.post(by_id[uid], "action", action="END_TURN")
        self.assertEqual(Progress.objects.get(assignment=self.game, student=self.alice).trail, [])
        returned = self.post(self.alice, "action", action="RESPAWN")
        self.assertEqual(returned["memory"], [{"index": 0, "path": 0}])
        self.assertFalse(returned["fallen"])
        self.assertEqual(self.state(self.alice)["memory"], returned["memory"])
        for survivor in (self.bob, self.eve):
            state = self.state(survivor)
            self.assertEqual(state["memory"], route)
            self.assertTrue(state["fallen"])

    def test_lethal_patrol_ambush_targets_proposer_and_survivor_finishes_at_patrol_position(self):
        self.enemy.intelligence, self.enemy.radius, self.enemy.health = "SMART", 2, 2
        self.enemy.save()
        self.attack.value = 7
        self.attack.save()
        maze = self.game.maze
        maze.placements[-1] = instance(2, self.enemy)
        maze.save(update_fields=["placements"])
        confirmed = self.enter()
        self.assertEqual((confirmed["position"], confirmed["event"], confirmed["hero"]["health"]), (1, "MOVE", 5))
        self.assertTrue(confirmed["battle"]["monster_first"])
        lost = self.state(self.alice)
        self.assertTrue(lost["respawn_pending"])
        self.assertEqual((lost["steps"], confirmed["steps"]), (4, 4))
        self.assertFalse(Squad.objects.exists())
        self.assertEqual(self.hit(self.bob)["event"], "VICTORY")
        self.game.refresh_from_db()
        self.assertEqual((self.game.slain, self.game.patrols), ([2], {}))

    def test_timeout_skip_checks_current_revision_and_does_not_attack(self):
        self.enter()
        self.clock.return_value += timedelta(seconds=59)
        self.post(self.bob, "squad", action="SKIP", status=409)
        self.clock.return_value += timedelta(seconds=1)
        timed_out = self.state(self.bob)
        self.assertTrue(timed_out["squad"]["can_skip"])
        skipped = self.post(self.bob, "squad", action="SKIP", revision=timed_out["revision"])
        self.assertEqual((skipped["squad"]["turn_id"], skipped["event"]), (self.bob.pk, "SKIP"))
        self.assertEqual(self.state(self.alice)["hero"]["health"], 5)
        self.post(self.bob, "squad", action="SKIP", revision=timed_out["revision"], status=409)
        self.assertEqual(self.hit(self.bob)["battle"]["health"], 2)

    def test_teacher_disables_squads_during_fight_and_dissolution_waits_for_victory(self):
        self.enter()
        before = self.state(self.alice)["squad"]
        self.assertEqual([row["id"] for row in before["cellmates"]], [self.bob.pk])
        self.assertEqual(before["nearby"], [])
        reply = self.teacher.patch(self.group_url, {"allow_squads": False}, content_type="application/json")
        self.assertEqual(reply.status_code, 200, reply.content)
        after = self.state(self.alice)["squad"]
        self.assertEqual(after["turn_id"], self.alice.pk)
        self.assertEqual(after["cellmates"], [])
        self.assertEqual(after["nearby"], [])
        self.hit(self.alice)
        self.assertEqual(self.hit(self.bob)["event"], "VICTORY")
        self.assertNotIn("squad", self.state(self.alice))
        self.assertFalse(Squad.objects.exists())
        self.assertFalse(Progress.objects.filter(squad__isnull=False).exists())

    def test_removing_current_fighter_from_trio_does_not_free_the_enemy(self):
        self.join(self.eve)
        proposal = self.enter()
        self.assertIsNone(proposal["battle"])
        self.post(self.eve, "squad", action="CONFIRM")
        before = self.state(self.bob)["squad"]
        self.assertEqual(before["turn_id"], self.alice.pk)
        result = self.teacher.delete(f"{self.group_url}students/{self.alice.pk}/")
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(self.clients[self.alice].get(self.url).status_code, 404)
        self.assertEqual(Progress.objects.get(student=self.alice).battle, {})
        self.assertEqual(self.state(self.bob)["squad"]["order"], before["order"][1:])
        by_id = {p.pk: p for p in (self.bob, self.eve)}
        self.hit(by_id[before["order"][1]])
        self.assertEqual(self.hit(by_id[before["order"][2]])["event"], "VICTORY")
