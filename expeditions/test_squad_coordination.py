from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from inventory.models import InventoryItem
from inventory.services import get_items
from inventory.starter import POTION, TENT

from .group_services import unassign_maze
from .models import Membership, Progress, StepBalance, StudyGroup
from .test_game import assign, camp_answer, move, start
from .test_squads import TeamSetup, command


class LeadershipTests(TeamSetup, TestCase):
    def test_election_private_note_direction_signal_and_shared_step(self):
        self.together(3)
        self.call(0, "ELECT", 3, status=409)
        self.call(0, "ELECT", status=400)
        self.call(0, "NOTE", note="Нет лидера", status=409)
        self.assertIsNone(self.call(0, "ELECT", 1)["squad"]["leader_id"])
        old = self.state(2)["revision"]
        won = self.call(1, "ELECT", 1)["squad"]
        self.assertEqual((won["leader_id"], won["ballots"]), (self.ids[1], []))
        self.assertEqual(move(self.clients[2], self.game, "UP", old).status_code, 409)
        self.call(1, "NOTE", note="Самому себе", status=409)
        self.call(2, "NOTE", note="!" * 101, status=400)
        self.call(2, "NOTE", note="  За углом волк  ")
        self.assertEqual(self.state(0)["squad"]["signals"], [])
        vote = self.move(2)
        self.assertEqual((vote["position"], vote["steps"], vote["moves"]), (0, 5, 0))
        self.assertEqual(self.state(1)["squad"]["signals"], [
            {"student_id": self.ids[2], "direction": "UP", "note": "За углом волк"},
        ])
        self.assertEqual(self.state(0)["squad"]["signals"][0]["note"], "")
        self.call(0, "CONFIRM", status=409)
        self.move(1)
        self.game.refresh_from_db()
        self.assertEqual(self.game.patrol_turn, 1)
        for i in range(3):
            run = self.state(i)
            self.assertEqual((run["position"], run["steps"], run["camp_pending"]), (3, 4, True))
            self.assertFalse(run["squad"]["signals"])
            self.assertEqual(camp_answer(self.clients[i], self.game, run["revision"]).status_code, 200)
            if i == 1:
                self.move(1, "RIGHT", status=409)
        self.assertEqual(self.move(1, "RIGHT")["position"], 4)
        self.assert_winners((0, 1, 2), self.move(1, "RIGHT"))

    def test_change_leader_restore_consensus_and_reset_when_roster_changes(self):
        self.together(3)
        self.call(0, "ELECT", 0)
        self.assertEqual(self.call(0, "ELECT", 0)["squad"]["ballots"], [])
        self.call(0, "ELECT", 1)
        self.call(2, "ELECT", 1)
        self.call(1, "ELECT", 2)
        self.assertEqual(self.call(2, "ELECT", 2)["squad"]["leader_id"], self.ids[2])
        self.call(0, "CONSENSUS")
        self.assertIsNone(self.call(2, "CONSENSUS")["squad"]["leader_id"])
        self.assertTrue(self.move(0)["squad"]["proposal"])
        self.call(0, "ELECT", 0, status=409)
        self.call(1, "CANCEL")
        self.call(2, "ELECT", 1)
        self.call(1, "ELECT", 1)
        self.call(0, "NOTE", note="Стой!")
        self.call(1, "LEAVE")
        team = self.state(2)["squad"]
        self.assertEqual((team["leader_id"], team["ballots"], team["signals"]), (None, [], []))

    def test_leader_cannot_move_a_member_out_of_steps(self):
        self.together()
        self.call(0, "ELECT", 0)
        self.call(1, "ELECT", 0)
        StepBalance.objects.filter(student=self.players[1]).update(steps=0)
        self.move(0, status=409)
        self.assertEqual((self.state(0)["steps"], self.state(1)["position"]), (5, 0))


class GiftTests(TeamSetup, TestCase):
    def setUp(self):
        super().setUp()
        self.together(3)
        self.bow, self.potion, self.dagger = get_items(self.ids[0])

    def test_removing_map_immediately_releases_offer_on_another_map(self):
        first = self.game
        self.call(0, "OFFER", 2, item_id=self.potion.pk)
        self.game = assign(StudyGroup.objects.create(name="Второй поход", allow_squads=True))
        for i in (0, 1):
            Membership.objects.create(group=self.game.group, student=self.players[i])
            self.assertEqual(start(self.clients[i], self.game).status_code, 200)
        self.together()
        self.call(0, "OFFER", 1, item_id=self.potion.pk, status=409)
        unassign_maze(self.group, first.maze_id)
        self.call(0, "OFFER", 1, item_id=self.potion.pk)
        self.call(1, "RECEIVE", item_id=self.potion.pk)
        self.potion.refresh_from_db()
        self.assertEqual(self.potion.inventory_id, self.ids[1])

    def test_personal_consent_and_no_duplicate_on_stale_accept(self):
        self.call(0, "OFFER", 0, item_id=self.potion.pk, status=409)
        self.call(0, "OFFER", 3, item_id=self.potion.pk, status=409)
        self.call(1, "OFFER", 0, item_id=self.potion.pk, status=409)
        self.call(0, "OFFER", 1, item_id=self.potion.pk)
        self.assertIsNone(self.state(2)["squad"]["gift"])
        recipient = self.state(1)
        self.assertEqual(recipient["squad"]["gift"]["item_id"], self.potion.pk)
        self.call(2, "RECEIVE", item_id=self.potion.pk, status=409)
        self.call(1, "RECEIVE", item_id=self.bow.pk, status=409)
        self.call(1, "WITHDRAW", item_id=self.potion.pk, status=409)
        self.potion.refresh_from_db()
        self.assertEqual(self.potion.inventory_id, self.ids[0])
        accepted = self.call(1, "RECEIVE", item_id=self.potion.pk)
        self.assertIsNone(accepted["squad"]["gift"])
        self.assertEqual(accepted["steps"], recipient["steps"])
        stale = command(self.clients[1], self.game, "RECEIVE", recipient["revision"], item_id=self.potion.pk)
        self.assertEqual(stale.status_code, 409)
        self.potion.refresh_from_db()
        self.assertEqual((self.potion.inventory_id, self.potion.slot), (self.ids[1], "bag_1"))
        self.assertNotIn(self.potion, get_items(self.ids[0]))

    def test_no_room_no_last_weapon_no_removal_before_acceptance(self):
        self.call(0, "OFFER", 1, item_id=self.dagger.pk)
        self.call(1, "RECEIVE", item_id=self.dagger.pk)
        self.call(0, "OFFER", 1, item_id=self.bow.pk, status=409)
        tent = InventoryItem.objects.create(inventory_id=self.ids[0], snapshot=TENT, slot="bag_1")
        self.call(0, "OFFER", 1, item_id=tent.pk)
        item = InventoryItem.objects.create(inventory_id=self.ids[1], snapshot=POTION, slot="bag_3")
        self.call(1, "RECEIVE", item_id=tent.pk, status=409)
        tent.refresh_from_db()
        self.assertEqual(tent.inventory_id, self.ids[0])
        item.delete()
        self.call(1, "RECEIVE", item_id=tent.pk)
        tent.refresh_from_db()
        self.assertEqual((tent.inventory_id, tent.slot), (self.ids[1], "bag_2"))

    def test_refusal_withdrawal_timeout_movement_and_battle(self):
        for actor, action in [(1, "REFUSE"), (0, "WITHDRAW")]:
            self.call(0, "OFFER", 1, item_id=self.dagger.pk)
            self.call(actor, action, item_id=self.dagger.pk)
            self.assertIsNone(self.state(1)["squad"]["gift"])
        self.call(0, "OFFER", 1, item_id=self.dagger.pk)
        with patch("expeditions.game.current_time", return_value=timezone.now() + timedelta(minutes=6)):
            self.call(1, "RECEIVE", item_id=self.dagger.pk, status=409)
        self.move(0)
        self.call(1, "CANCEL")
        self.assertIsNone(self.state(0)["squad"]["gift"])
        self.call(0, "OFFER", 1, item_id=self.dagger.pk)
        Progress.objects.filter(student=self.players[0]).update(battle={"defeated": True})
        self.call(1, "RECEIVE", item_id=self.dagger.pk, status=409)
        self.assertIn(self.dagger, get_items(self.ids[0]))
