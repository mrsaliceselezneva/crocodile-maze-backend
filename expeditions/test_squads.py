from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.db import connections
from django.test import Client, TestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework_simplejwt.tokens import RefreshToken

from inventory.models import PendingLoot
from users.models import Role, User
from users.services import change_account_activity
from users.testing import RoleTransactionTestCase, bearer_client

from .group_services import remove_student, save_group
from .game_rules import midnight
from .models import Membership, Progress, Squad, SquadInvitation, StepBalance, StudyGroup
from .test_game import GAMES, assign, camp_answer, move, path, start, student


def command(client, assignment, action, revision, **kwargs):
    return client.post(path(assignment) + "squad/", {"action": action, "revision": revision, **kwargs},
                       content_type="application/json")


class TeamSetup:
    def setUp(self):
        super().setUp()
        self.group = StudyGroup.objects.create(name="Поход", allow_squads=True)
        self.game = assign(self.group)
        # Алфавитный порядок намеренно отличается от порядка ID победителей.
        self.players = [student(n, self.group, steps=4) for n in ("Douglas", "Cherry", "Birch", "Aster")]
        self.clients = [bearer_client(user) for user in self.players]
        self.ids = [user.pk for user in self.players]
        for client in self.clients:
            self.assertEqual(start(client, self.game).status_code, 200)

    def state(self, i):
        return self.clients[i].get(path(self.game)).json()

    def call(self, i, action, target=None, status=200, **kwargs):
        if target is not None:
            kwargs["student_id"] = self.ids[target]
        response = command(self.clients[i], self.game, action, self.state(i)["revision"], **kwargs)
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def move(self, i, direction="UP", status=200):
        response = move(self.clients[i], self.game, direction, self.state(i)["revision"])
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def together(self, count=2):
        for i in range(1, count):
            self.call(0, "INVITE", i)
        for i in range(1, count):
            self.call(i, "ACCEPT")

    def before_finish(self):
        Progress.objects.filter(assignment=self.game).update(position=4, moves=2, visited=[0, 3, 4], facing="RIGHT")

    def assert_winners(self, indices, *replies):
        self.game.refresh_from_db()
        winners = [self.players[i] for i in indices]
        self.assertEqual(list(self.game.winners.order_by("pk")), winners)
        self.assertEqual(self.game.winner_id, winners[0].pk if len(winners) == 1 else None)
        self.assertIsNotNone(self.game.won_at)
        names = [player.username for player in winners]
        listing = self.clients[3].get(GAMES).json()["results"][0]
        for state in (*replies, listing):
            self.assertEqual(state["winners"], names)
            self.assertEqual(state["winner"], names[0] if len(names) == 1 else None)
            self.assertEqual(state["won_at"], listing["won_at"])


class SquadTests(TeamSetup, TestCase):
    def test_every_member_rests_at_camp_before_crossing_at_midnight(self):
        self.together()
        Progress.objects.filter(student_id__in=self.ids[:2]).update(wounds=3, mana_spent=2)
        tomorrow = midnight(timezone.now(), 1)
        with patch("expeditions.game.current_time", return_value=tomorrow - timedelta(seconds=1)) as clock:
            self.move(0)
            self.call(1, "CONFIRM")
            for i, action in enumerate(("SAVE_CAMP", "SKIP_CAMP")):
                state = self.state(i)
                self.assertEqual((state["hero"]["health"], state["hero"]["mana"]), (2, 5))
                reply = camp_answer(self.clients[i], self.game, state["revision"], action)
                self.assertEqual(reply.status_code, 200)
            self.move(0, "RIGHT")
            clock.return_value = tomorrow
            self.call(1, "CONFIRM")
            for i in range(2):
                state = self.state(i)
                self.assertEqual((state["position"], state["hero"]["health"]), (4, 5))

    def test_cellmates_only_include_current_students_on_this_cell_and_assignment(self):
        elsewhere = assign(StudyGroup.objects.create(name="Другая", allow_squads=True), self.game.maze)
        stranger = student("stranger", elsewhere.group, self.group)
        start(bearer_client(stranger), elsewhere)
        self.assertNotIn("squad", bearer_client(stranger).get(path(self.game)).json())
        self.move(3)
        remove_student(self.group, self.ids[2])
        only = self.players[1]
        self.assertEqual(self.state(0)["squad"]["cellmates"], [{
            "id": only.pk, "username": only.username,
            "avatar": {field: getattr(only.avatar, field) for field in ("dice_type", "color", "accessory", "frame")},
        }])
        change_account_activity(only, active=False)
        self.assertEqual(self.state(0)["squad"]["cellmates"], [])

    def test_other_parties_and_busy_students_are_visible_but_cannot_be_invited(self):
        self.together()
        StepBalance.objects.filter(student=self.players[2]).update(movement_locked_until=timezone.now() + timedelta(days=1))
        observer = self.state(3)["squad"]
        self.assertCountEqual([row["id"] for row in observer["cellmates"]], self.ids[:3])
        self.assertEqual(observer["nearby"], [])
        self.call(3, "INVITE", 0, status=409)
        self.call(3, "INVITE", 2, status=409)
        leader = self.state(0)["squad"]
        self.assertCountEqual([row["id"] for row in leader["cellmates"]], self.ids[1:])
        self.assertEqual([row["id"] for row in leader["nearby"]], [self.ids[3]])
        after = self.call(0, "INVITE", 3)["squad"]
        self.assertEqual(after["cellmates"], leader["cellmates"])
        self.assertEqual(after["nearby"], [])

    def test_unresolved_loot_on_another_map_blocks_invites_for_target_and_team(self):
        self.together()
        other = assign(StudyGroup.objects.create(name="Другая"))
        member = Membership.objects.create(group=other.group, student=self.players[1])
        progress = Progress.objects.create(assignment=other, student=member.student, position=0)
        loot = PendingLoot.objects.create(
            progress=progress, membership=member, inventory_id=member.student_id, snapshot={"category": "WEAPON"},
        )
        self.assertFalse(self.state(0)["squad"]["nearby"])
        self.call(0, "INVITE", 2, status=409)
        self.call(0, "LEAVE")
        solo = self.state(0)["squad"]
        self.assertCountEqual([row["id"] for row in solo["cellmates"]], self.ids[1:])
        self.assertCountEqual([row["id"] for row in solo["nearby"]], self.ids[2:])
        self.call(0, "INVITE", 1, status=409)
        loot.delete()
        self.assertCountEqual([row["id"] for row in self.state(0)["squad"]["nearby"]], self.ids[1:])

    def test_poll_started_before_invitation_or_vote_does_not_offer_stale_confirmation(self):
        from .squads import state

        before = Progress.objects.get(assignment=self.game, student=self.players[1])
        self.call(0, "INVITE", 1)
        self.assertIsNone(state(before, timezone.now())["invited_by"])
        self.assertEqual(self.state(1)["squad"]["invited_by"]["id"], self.ids[0])
        self.call(1, "ACCEPT")
        before.refresh_from_db()
        self.move(0)
        self.assertIsNone(state(before, timezone.now())["proposal"])
        self.assertIsNotNone(self.state(1)["squad"]["proposal"])

    def test_only_neighbors_and_explicit_consent(self):
        elsewhere = assign(StudyGroup.objects.create(name="Другая", allow_squads=True))
        stranger = student("stranger", elsewhere.group)
        start(bearer_client(stranger), elsewhere)
        self.call(0, "INVITE", status=409, student_id=stranger.pk)
        self.call(0, "INVITE", 0, status=409)
        self.call(0, "INVITE", status=400)
        self.call(0, "ACCEPT", 1, status=400)
        self.call(0, "INVITE", 1, status=400, extra=1)
        self.move(3)
        nearby = self.state(0)["squad"]["nearby"]
        self.assertCountEqual([row["id"] for row in nearby], self.ids[1:3])
        self.assertEqual(set(nearby[0]), {"id", "username"})
        self.call(0, "INVITE", 3, status=409)
        self.call(0, "INVITE", 1)
        self.assertEqual(self.state(1)["squad"]["invited_by"]["id"], self.ids[0])
        self.call(2, "INVITE", 1, status=409)
        self.call(1, "DECLINE")
        self.call(1, "ACCEPT", status=409)
        self.call(0, "INVITE", 1)
        self.call(0, "REVOKE", 1)
        self.assertIsNone(self.state(1)["squad"]["invited_by"])
        self.call(0, "INVITE", 1)
        self.move(0)
        self.assertFalse(SquadInvitation.objects.exists())
        self.call(1, "ACCEPT", status=409)

    def test_invite_expires_and_cannot_be_used_to_accept_another_sender(self):
        t = timezone.now()
        with patch("expeditions.game.current_time", return_value=t):
            self.call(0, "INVITE", 1)
            old_revision = self.state(1)["revision"]
        with patch("expeditions.game.current_time", return_value=t + timedelta(minutes=5)):
            self.assertIsNone(self.state(1)["squad"]["invited_by"])
            self.call(1, "ACCEPT", status=409)
            self.call(2, "INVITE", 1)
            self.assertEqual(command(self.clients[1], self.game, "ACCEPT", old_revision).status_code, 409)
            self.assertFalse(Squad.objects.exists())

    def test_confirmations_advance_once_personal_camp_and_shared_finish(self):
        teacher = User.objects.create_user(username="mentor", role=Role.objects.get(code="TEACHER"))
        save_group(self.group, teacher=teacher)
        self.together(3)
        self.call(0, "INVITE", 3, status=409)
        self.assertEqual(len(self.state(1)["squad"]["members"]), 3)
        proposal = self.move(2)
        self.assertEqual(proposal["steps"], 5)
        self.assertEqual(proposal["squad"]["proposal"]["confirmed"], [self.ids[2]])
        self.call(2, "CONFIRM", status=409)
        self.move(1, status=409)
        self.call(0, "CONFIRM")
        self.assertEqual(self.state(2)["position"], 0)
        previous = self.state(1)["revision"]
        self.call(1, "CONFIRM")
        self.assertEqual(command(self.clients[1], self.game, "CONFIRM", previous).status_code, 409)
        self.game.refresh_from_db()
        self.assertEqual(self.game.patrol_turn, 1)
        for i in range(3):
            run = self.state(i)
            self.assertEqual((run["steps"], run["moves"], run["position"], run["camp_pending"]), (4, 1, 3, True))
            choice = "SAVE_CAMP" if i == 0 else "SKIP_CAMP"
            self.assertEqual(camp_answer(self.clients[i], self.game, run["revision"], choice).status_code, 200)
            if i == 0:
                self.move(0, "RIGHT", status=409)
        self.assertEqual(self.state(0)["checkpoint"], 3)
        self.assertIsNone(self.state(1)["checkpoint"])
        for _ in range(2):
            self.move(1, "RIGHT")
            self.call(2, "CONFIRM")
            finished = self.call(0, "CONFIRM")
        summary = bearer_client(teacher).get(f"/api/admin/groups/{self.group.pk}/")
        self.assertEqual(summary.status_code, 200, summary.content)
        self.assert_winners((0, 1, 2), finished, self.state(3), summary.json()["assignments"][0])
        self.assertEqual(self.game.patrol_turn, 3)
        self.assertFalse(Squad.objects.exists())
        for i in range(3):
            run = self.state(i)
            self.assertEqual(run["visited"], [0, 3, 4, 5])
            self.assertEqual(run["steps"], 2)
            self.assertEqual(run["finished_at"], finished["won_at"])
            self.assertEqual(run["winners"], finished["winners"])
            self.assertNotIn("squad", run)
        self.assertEqual(self.state(3)["steps"], 5)

    def test_departing_member_and_later_finishers_do_not_share_the_pairs_victory(self):
        self.before_finish()
        self.together(3)
        self.move(0, "RIGHT")
        self.call(0, "LEAVE")
        self.assertIsNone(self.state(1)["squad"]["proposal"])
        self.move(2, "RIGHT")
        first = self.call(1, "CONFIRM")
        self.assertEqual(first["event"], "FINISH")
        self.assert_winners((1, 2), first, self.state(2))
        self.assertIsNone(self.state(0)["finished_at"])
        self.assertFalse(Squad.objects.exists())
        with patch("expeditions.game.current_time", return_value=self.game.won_at + timedelta(seconds=5)):
            later = self.move(0, "RIGHT")
        self.assertEqual(later["event"], "FINISH")
        self.assertNotEqual(first["won_at"], later["finished_at"])
        self.assert_winners((1, 2), first, later, self.state(1))
        remove_student(self.group, self.ids[2])
        self.assert_winners((1, 2), self.state(1))
        self.assertTrue(self.players[2].won_assignments.filter(pk=self.game.pk).exists())

    def test_solo_finish_precedes_last_vote_and_later_squad_cannot_replace_the_winner(self):
        self.before_finish()
        self.together()
        proposed = self.move(1, "RIGHT")
        self.assertEqual((proposed["winner"], proposed["winners"]), (None, []))
        first = self.move(3, "RIGHT")
        self.assert_winners((3,), first, self.state(0))
        with patch("expeditions.game.current_time", return_value=self.game.won_at + timedelta(seconds=5)):
            later = self.call(0, "CONFIRM")
        self.assertEqual(later["event"], "FINISH")
        self.assertEqual(self.state(1)["finished_at"], later["finished_at"])
        self.assertNotEqual(later["finished_at"], first["won_at"])
        self.assert_winners((3,), first, later, self.state(1), self.state(3))

    def test_absent_third_player_never_votes_automatically_and_can_return_for_a_new_vote(self):
        self.together(3)
        self.move(0)
        rev = self.state(1)["revision"]
        self.call(1, "CANCEL")
        self.move(0)
        self.assertEqual(command(self.clients[1], self.game, "CONFIRM", rev).status_code, 409)
        self.call(1, "CONFIRM")
        with patch("expeditions.game.current_time", return_value=timezone.now() + timedelta(seconds=61)):
            self.call(2, "CONFIRM", status=409)
            for i in range(3):
                run = self.state(i)
                self.assertIsNone(run["squad"]["proposal"])
                self.assertEqual((run["position"], run["moves"], run["steps"]), (0, 0, 5))
            self.game.refresh_from_db()
            self.assertEqual(self.game.patrol_turn, 0)
            self.move(2)
            self.call(1, "CONFIRM")
            self.assertEqual(self.call(0, "CONFIRM")["position"], 3)

    def test_final_vote_rechecks_partners_balance_and_can_resume_after_top_up(self):
        self.together()
        proposed = self.move(0)
        leader = StepBalance.objects.filter(student=self.players[0])
        leader.update(steps=0)
        self.call(1, "CONFIRM", status=409)
        waiting = self.state(1)
        self.assertEqual((waiting["position"], waiting["steps"], waiting["squad"]["steps"]), (0, 5, 0))
        self.assertEqual(waiting["squad"]["proposal"], proposed["squad"]["proposal"])
        self.game.refresh_from_db()
        self.assertEqual(self.game.patrol_turn, 0)
        leader.update(steps=1)
        moved = self.call(1, "CONFIRM")
        self.assertEqual((moved["position"], moved["steps"], moved["squad"]["steps"]), (3, 4, 0))
        self.assertEqual(self.state(0)["steps"], 0)

    def test_logout_of_a_voter_cancels_the_proposal_without_disbanding_the_squad(self):
        self.together(3)
        self.move(0)
        vote = self.call(1, "CONFIRM")
        self.assertIn(self.ids[1], vote["squad"]["proposal"]["confirmed"])
        revision = self.state(2)["revision"]
        session = Client(enforce_csrf_checks=True)
        session.get("/api/auth/csrf/")
        session.cookies["refresh"] = str(RefreshToken.for_user(self.players[1]))
        logout = session.post("/api/auth/logout/", HTTP_X_CSRFTOKEN=session.cookies["csrftoken"].value)
        self.assertEqual(logout.status_code, 204, logout.content)
        self.assertEqual(command(self.clients[2], self.game, "CONFIRM", revision).status_code, 409)
        current = self.state(2)["squad"]
        self.assertIsNone(current["proposal"])
        self.assertCountEqual([p["id"] for p in current["members"]], self.ids[:3])
        self.assertEqual([p["steps"] for p in current["members"]], [5, 5, 5])
        self.assertFalse(Progress.objects.filter(assignment=self.game).exclude(position=0, moves=0).exists())
        self.game.refresh_from_db()
        self.assertEqual(self.game.patrol_turn, 0)

    def test_trio_spends_last_step_and_minimum_changes_after_top_up(self):
        self.assertIsNone(self.state(0)["squad"]["steps"])
        StepBalance.objects.filter(student=self.players[1]).update(steps=3)
        StepBalance.objects.filter(student=self.players[2]).update(steps=2)
        self.together(3)
        self.assertEqual(self.move(0)["squad"]["steps"], 2)
        self.call(1, "CONFIRM")
        self.assertEqual(self.call(2, "CONFIRM")["squad"]["steps"], 1)
        for i in range(3):
            reply = camp_answer(self.clients[i], self.game, self.state(i)["revision"], "SKIP_CAMP")
            self.assertEqual(reply.status_code, 200, reply.content)
        self.move(0, "RIGHT")
        self.call(1, "CONFIRM")
        last = self.call(2, "CONFIRM")
        self.assertEqual((last["steps"], last["squad"]["steps"], last["directions"]), (0, 0, []))
        for i, own in enumerate((3, 1, 0)):
            run = self.state(i)
            self.assertEqual((run["position"], run["steps"], run["squad"]["steps"]), (4, own, 0))
            self.assertEqual(run["directions"], [])
            self.assertEqual(run["visited_exits"], last["visited_exits"])
            self.move(i, "RIGHT", status=409)
        StepBalance.objects.filter(student=self.players[2]).update(steps=4)
        for i, own in enumerate((3, 1, 4)):
            run = self.state(i)
            self.assertEqual((run["steps"], run["squad"]["steps"]), (own, 1))
            self.assertIn("RIGHT", run["directions"])
            self.assertEqual(run["visited_exits"], last["visited_exits"])

    def test_leaving_a_stopped_pair_restores_personal_movement(self):
        self.together()
        StepBalance.objects.filter(student=self.players[0]).update(steps=0)
        self.move(1, status=409)
        solo = self.call(1, "LEAVE")
        self.assertFalse(Squad.objects.exists())
        self.assertIsNone(solo["squad"]["steps"])
        self.assertIn("UP", solo["directions"])
        self.assertEqual(self.move(1)["steps"], 4)

    def test_movement_lock_from_another_group_applies_at_confirmation(self):
        self.together()
        self.move(0)
        StepBalance.objects.filter(student=self.players[0]).update(movement_locked_until=timezone.now() + timedelta(hours=2))
        self.call(1, "CONFIRM", status=409)
        self.call(1, "CANCEL")
        self.call(1, "LEAVE")
        self.call(1, "INVITE", 0, status=409)
        self.assertNotIn(self.ids[0], [p["id"] for p in self.state(1)["squad"]["nearby"]])

    def test_changing_membership_cancels_the_vote_and_disabling_restores_solo(self):
        self.together(3)
        self.move(0)
        remove_student(self.group, self.ids[2])
        self.assertEqual(len(self.state(1)["squad"]["members"]), 2)
        self.assertIsNone(self.state(0)["squad"]["proposal"])
        self.call(1, "INVITE", 3)
        save_group(self.group, allow_squads=False)
        self.assertFalse(SquadInvitation.objects.exists())
        self.assertFalse(Squad.objects.exists())
        self.assertNotIn("squad", self.state(0))
        self.call(0, "INVITE", 1, status=409)
        self.assertEqual(self.move(0)["position"], 3)
        self.assertEqual(self.state(1)["position"], 0)

    def test_disabled_account_does_not_hold_partner_hostage(self):
        self.together()
        change_account_activity(self.players[1], active=False)
        self.assertFalse(self.state(0)["squad"]["members"])
        self.assertEqual(self.move(0)["position"], 3)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentSquadTests(TeamSetup, RoleTransactionTestCase):
    def confirm_at_once(self, *indices):
        revisions = {i: self.state(i)["revision"] for i in indices}
        gate = Barrier(len(indices))

        def confirm(i):
            try:
                client = bearer_client(self.players[i])
                gate.wait(timeout=10)
                return command(client, self.game, "CONFIRM", revisions[i])
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(indices)) as pool:
            return list(pool.map(confirm, indices, timeout=15))

    def test_concurrent_confirmation_charges_each_once(self):
        self.together()
        self.move(0)
        self.assertCountEqual([r.status_code for r in self.confirm_at_once(1, 1)], [200, 409])
        self.assertEqual([self.state(i)["steps"] for i in range(2)], [4, 4])
        self.game.refresh_from_db()
        self.assertEqual(self.game.patrol_turn, 1)

    def test_teammates_can_confirm_the_same_vote_simultaneously(self):
        self.together(3)
        self.move(0)
        self.assertEqual([r.status_code for r in self.confirm_at_once(1, 2)], [200, 200])
        self.assertEqual([self.state(i)["steps"] for i in range(3)], [4, 4, 4])
        self.game.refresh_from_db()
        self.assertEqual(self.game.patrol_turn, 1)

    def test_two_squads_finishing_simultaneously_record_one_complete_winning_pair(self):
        self.before_finish()
        self.together()
        self.call(2, "INVITE", 3)
        self.call(3, "ACCEPT")
        self.move(1, "RIGHT")
        self.move(3, "RIGHT")
        replies = self.confirm_at_once(0, 2)
        for reply in replies:
            self.assertEqual(reply.status_code, 200, reply.content)
            self.assertEqual(reply.json()["event"], "FINISH")
        self.game.refresh_from_db()
        ids = list(self.game.winners.order_by("pk").values_list("pk", flat=True))
        self.assertIn(ids, (self.ids[:2], self.ids[2:]))
        pair = (0, 1) if ids == self.ids[:2] else (2, 3)
        self.assert_winners(pair, *(reply.json() for reply in replies))
        runs = Progress.objects.filter(assignment=self.game)
        self.assertEqual(runs.filter(finished_at__isnull=False).count(), 4)
        self.assertEqual(runs.filter(student_id__in=ids, finished_at=self.game.won_at).count(), 2)
        self.assertFalse(Squad.objects.exists())
