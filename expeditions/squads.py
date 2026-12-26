"""Приглашения и совместные решения в одном назначении лабиринта.

Изменения выполняются в транзакции хода под блокировкой Assignment. Версии
личных прохождений меняются и при решениях напарников, поэтому старый
запрос не может подтвердить другое направление или повторить общий ход.
"""
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied

from core.management_api import StateConflict
from inventory.services import active_runs
from inventory.trade import active_loot
from users.models import Role, User

from . import companions, squad_gifts
from .models import Assignment, Membership, Progress, Squad, SquadInvitation, StepBalance

MAX_SIZE = 3
INVITE_TIME = timedelta(minutes=5)
VOTE_TIME = timedelta(seconds=60)
COOP_COMMANDS = {"ELECT", "CONSENSUS", "NOTE", *squad_gifts.COMMANDS}


def lock_players(assignment: Assignment, actor: User, command: str | None, target: int | None) -> dict[int, int]:
    """Один порядок блокировок для разных групп с пересекающимися составами."""
    ids = {actor.pk}
    records = Progress.objects.filter(assignment=assignment)
    if command == "ACCEPT":
        ids.update(SquadInvitation.objects.filter(
            recipient__student=actor, recipient__assignment=assignment,
        ).values_list("sender__student_id", flat=True))
    parties = records.filter(student_id__in=ids, squad__isnull=False).values_list("squad_id", flat=True)
    ids.update(records.filter(squad_id__in=parties).values_list("student_id", flat=True))
    if target:
        ids.add(target)
    memberships = dict(Membership.objects.select_for_update().filter(
        group_id=assignment.group_id, student_id__in=ids,
    ).order_by("student_id").values_list("student_id", "pk"))
    if actor.pk not in memberships:
        raise NotFound("Лабиринт недоступен.")
    sessions = dict(User.objects.select_for_update(of=("self",)).filter(
        pk__in=memberships, role__code=Role.Code.STUDENT, is_active=True,
    ).order_by("pk").values_list("pk", "session_version"))
    if sessions.get(actor.pk) != actor.session_version:
        raise PermissionDenied("Доступ к игре изменился.")
    return {pk: memberships[pk] for pk in sessions}


def _players(assignment):
    return Progress.objects.filter(
        assignment=assignment, finished_at__isnull=True, student__is_active=True,
        student__role__code=Role.Code.STUDENT, student__memberships__group_id=assignment.group_id,
    )


def _identity(p):
    return {"id": p.student_id, "username": p.student.username}


def _busy_runs(student_id, now):
    return active_runs(student_id, now).filter(Q(camp_membership__isnull=False) | ~Q(battle={}))


def _vote(squad: Squad, now: datetime) -> dict | None:
    data = squad.proposal
    if data and datetime.fromisoformat(data["until"]) > now:
        return data
    return None


def state(me: Progress, now: datetime):
    assignment = me.assignment
    enabled = assignment.group.allow_squads
    if not me.pk or me.finished_at or assignment.is_closed(now) or not (enabled or me.squad_id):
        return None
    squad = Squad.objects.filter(pk=me.squad_id).first() if me.squad_id else None
    players = _players(assignment).select_related("student")
    team = list(players.filter(squad=squad).select_related("student__step_balance", "student__avatar").order_by("student_id")) if squad else []
    balances = companions.preview_steps({
        p.student_id: p.student.step_balance.steps if hasattr(p.student, "step_balance") else 0 for p in team
    }, now)
    members = [{
        **_identity(p), "steps": balances[p.student_id], "avatar": getattr(p.student, "avatar", None),
        "companion_kind": p.companion or None,
    } for p in team]
    # Опрос может начаться до чужого хода и закончиться после него. Не показываем
    # новое предложение с ревизией, которая ещё не позволяет подтвердить его.
    current = any(p.pk == me.pk and p.revision == me.revision for p in team)
    proposal = _vote(squad, now) if current else None
    # Видны и занятые ученики, и участники других отрядов. После отключения
    # отрядов остаётся только порядок ходов уже начавшегося совместного боя.
    cell = players.filter(position=me.position)
    cellmates = list(cell.exclude(pk=me.pk).select_related("student__avatar").only(
        "student__username", "student__avatar",
    ).order_by("student__username")) if enabled else []
    nearby, invited, sender = [], [], None
    if enabled and not (me.battle or me.tent_day or me.camp_membership_id or proposal) and len(team) < MAX_SIZE:
        free = cell.filter(camp_membership_id=None, tent_day=None, battle={}).exclude(
            student__step_balance__movement_locked_until__gt=now,
        )
        invites = SquadInvitation.objects.filter(expires_at__gt=now)
        if not team:
            sender = free.filter(
                sent_invitations__recipient=me, sent_invitations__expires_at__gt=now,
                sent_invitations__recipient__actions=me.actions, sent_invitations__recipient__moves=me.moves,
            ).first()
        invited = [_identity(p) for p in free.filter(
            squad_invitation__sender=me, squad_invitation__expires_at__gt=now,
        )]
        pending = invites.filter(sender__in=team or [me]).count()
        if cellmates and not sender and max(1, len(team)) + pending < MAX_SIZE:
            # Как при отправке, проверяем занятость на всех картах сразу для
            # всего отряда и кандидатов. Аватар сам по себе права позвать не даёт.
            student = OuterRef("student_id")
            own = {p.pk for p in team or [me]}
            ready = set(free.filter(
                Q(squad=None) | Q(pk__in=own), ~Exists(_busy_runs(student, now)), ~Exists(active_loot(student, now)),
            ).exclude(
                pk__in=invites.filter(recipient__assignment=assignment).values("recipient_id"),
            ).values_list("pk", flat=True))
            if own <= ready:
                ready.difference_update(own)
                nearby = [_identity(p) for p in cellmates if p.pk in ready]
    turn = me.battle.get("squad_turn") if squad else None
    until = me.battle.get("squad_until")
    active = current and enabled and not me.battle
    leader = squad.leader_id if current else None
    gift = squad_gifts.current(squad, now) if active else None
    return {
        "leader_id": leader,
        "ballots": [{"student_id": int(voter), "candidate_id": target}
                    for voter, target in squad.ballots.items()] if active else [],
        "signals": [{"student_id": int(voter), "direction": data.get("direction"),
                     "note": data.get("note", "") if me.student_id in (int(voter), leader) else ""}
                    for voter, data in squad.signals.items()
                    if data.get("direction") or me.student_id in (int(voter), leader)] if active else [],
        "gift": gift if gift and me.student_id in (gift["sender_id"], gift["recipient_id"]) else None,
        "steps": min((member["steps"] for member in members), default=None),
        "cellmates": [{**_identity(p), "avatar": getattr(p.student, "avatar", None)} for p in cellmates],
        "members": members, "nearby": nearby, "invited_by": _identity(sender) if sender else None,
        "invited": invited, "proposal": proposal, "turn_id": turn,
        "can_skip": bool(turn and turn != me.student_id and until and now >= datetime.fromisoformat(until)),
        "order": me.battle.get("squad_order", []) if squad else [],
    }


def clear_invitations(rows):
    SquadInvitation.objects.filter(Q(sender__in=rows) | Q(recipient__in=rows)).delete()


@transaction.atomic
def cancel_moves_on_logout(student_id: int) -> None:
    """Выход из аккаунта отзывает согласие на шаг, но сохраняет состав отряда."""
    # Как и при ходе, сначала блокируем назначения и только затем читаем голоса.
    assignments = list(Assignment.objects.select_for_update(of=("self",)).filter(
        ended_at=None, progress__student_id=student_id, progress__squad__isnull=False,
    ).order_by("pk").values_list("pk", flat=True))
    for squad in Squad.objects.filter(assignment_id__in=assignments, members__student_id=student_id):
        proposal = _vote(squad, timezone.now())
        if proposal and proposal["direction"] != "OPEN" and student_id in proposal["confirmed"]:
            squad.proposal = {}
            squad.save(update_fields=["proposal"])
            squad.members.update(actions=F("actions") + 1)


def disable_squads(group_id: int) -> None:
    # Не разрываем уже начавшиеся бои. Последний боевой ход сам распустит отряд.
    assignments = list(Assignment.objects.select_for_update().filter(
        group_id=group_id, ended_at=None,
    ).order_by("pk").values_list("pk", flat=True))
    SquadInvitation.objects.filter(sender__assignment_id__in=assignments).delete()
    fighting = Progress.objects.filter(squad__isnull=False).exclude(battle={}).values("squad_id")
    idle = Squad.objects.filter(assignment_id__in=assignments).exclude(pk__in=fighting)
    Progress.objects.filter(squad__in=idle).update(squad=None, actions=F("actions") + 1)
    idle.delete()


def separate(team: list[Progress], leaving: Progress | None, now: datetime) -> None:
    """Обновляет объекты в памяти. Сохраняет вызывающий код вместе с результатом хода."""
    squad = team[0].squad
    clear_invitations(team)
    rest = [] if leaving is None else [p for p in team if p != leaving]
    if len(rest) < 2:
        rest = []
    for p in team:
        if p not in rest:
            p.squad = None
    if rest:
        squad.proposal = {}
        _reset_team(squad)
    else:
        squad.delete()
    fighters = [p for p in team if p != leaving and p.battle and not p.respawn_pending]
    if fighters:
        from .squad_combat import trim_order
        trim_order(fighters, now)


def remove_member(group_id: int | None, student_id: int) -> None:
    """Исключение из группы либо отзыв доступа ко всем группам при смене роли."""
    rows = Progress.objects.filter(assignment__ended_at=None, student_id=student_id)
    if group_id is not None:
        rows = rows.filter(assignment__group_id=group_id)
    clear_invitations(rows)
    for row in rows.exclude(squad_id=None):
        team = list(row.squad.members.select_for_update().order_by("student_id"))
        separate(team, row, timezone.now())
        for p in team:
            if p == row:
                p.battle = {}
            p.actions += 1
            p.save(update_fields=["squad", "actions", "battle"])


def team_for(me: Progress, memberships: dict[int, int]) -> list[Progress]:
    if not me.squad_id:
        return [me]
    others = list(Progress.objects.select_for_update().filter(
        assignment=me.assignment, squad_id=me.squad_id,
    ).exclude(pk=me.pk).order_by("student_id"))
    for p in others:
        p.assignment = me.assignment
        p.turn_rolls = []
    if any(p.student_id not in memberships for p in others):
        raise StateConflict("Состав группы изменился. Обнови страницу.")
    return [me, *others]


def check_ready(team, now):
    if len(team) > MAX_SIZE:
        raise StateConflict("В отряде может быть не больше трёх учеников.")
    if StepBalance.objects.filter(student_id__in=[p.student_id for p in team], movement_locked_until__gt=now).exists():
        raise StateConflict("После поражения участника нужно дождаться полуночи.")
    for p in team:
        if p.finished_at or p.position != team[0].position or p.tent_day or p.battle:
            raise StateConflict("Собраться можно на одной клетке вне боя и ночёвки.")
        if p.camp_membership_id or _busy_runs(p.student_id, now).exists() or active_loot(p.student_id, now).exists():
            raise StateConflict("Кто-то из участников ещё в бою, у костра или выбирает добычу.")


def change_team(me: Progress, command: str, target: int | None, memberships: dict[int, int], now: datetime):
    if not me.pk or me.battle:
        raise StateConflict("Состав можно менять только после входа в лабиринт и вне боя.")
    team = team_for(me, memberships)
    active = SquadInvitation.objects.filter(expires_at__gt=now)
    if command == "LEAVE":
        if not me.squad_id:
            raise StateConflict("Ты уже вне отряда.")
        separate(team, me, now)
    elif command == "DECLINE":
        if not active.filter(recipient=me).delete()[0]:
            raise StateConflict("Приглашение уже недействительно.")
    elif command == "REVOKE":
        if not active.filter(sender=me, recipient__student_id=target).delete()[0]:
            raise StateConflict("Приглашение уже недействительно.")
    elif command == "INVITE":
        if me.squad_id and _vote(me.squad, now):
            raise StateConflict("Сначала завершите голосование.")
        if target == me.student_id or target not in memberships or not me.assignment.group.allow_squads:
            raise StateConflict("Невозможно пригласить этого ученика.")
        other = Progress.objects.select_for_update().filter(
            assignment=me.assignment, student_id=target, squad=None, position=me.position,
        ).first()
        if not other or active.filter(recipient__in=[me, other]).exists():
            raise StateConflict("Ученик уже приглашён или недоступен.")
        if len(team) + active.filter(sender__in=team).count() >= MAX_SIZE:
            raise StateConflict("В отряде больше нет свободных мест.")
        check_ready([*team, other], now)
        SquadInvitation.objects.filter(recipient=other).delete()
        SquadInvitation.objects.create(sender=me, recipient=other, expires_at=now + INVITE_TIME)
        other.actions += 1
        other.save(update_fields=["actions"])
    elif command == "ACCEPT":
        invitation = active.filter(recipient=me).select_related("sender").first()
        if not invitation or me.squad_id or not me.assignment.group.allow_squads:
            raise StateConflict("Приглашение уже недействительно.")
        sender = invitation.sender
        if sender.student_id not in memberships or sender.assignment_id != me.assignment_id:
            raise StateConflict("Ученик больше недоступен.")
        if sender.squad_id and _vote(sender.squad, now):
            raise StateConflict("Отряд уже выбирает направление.")
        team = [*team_for(sender, memberships), me]
        check_ready(team, now)
        squad = sender.squad if sender.squad_id else Squad.objects.create(assignment=me.assignment)
        if sender.squad_id:
            _reset_team(squad)
        clear_invitations([me])
        SquadInvitation.objects.filter(recipient=sender).delete()
        if len(team) == MAX_SIZE:
            clear_invitations(team)
        for p in team:
            p.squad = squad
    else:
        raise StateConflict("Сейчас нельзя изменить отряд.")
    for p in team:
        p.actions += 1
        p.save(update_fields=["actions", "squad"])


def _reset_team(squad):
    # Новому составу нельзя навязывать старое согласие идти за лидером.
    squad.leader_id = None
    squad.ballots = {}
    squad.signals = {}
    squad.gift = {}
    squad.save(update_fields=["leader", "ballots", "signals", "gift", "proposal"])


def _signal(squad, actor, key, value):
    voter = str(actor.student_id)
    signal = squad.signals.setdefault(voter, {})
    if not value or (key == "direction" and signal.get(key) == value):
        signal.pop(key, None)
    else:
        signal[key] = value
    if not signal:
        squad.signals.pop(voter)
    squad.save(update_fields=["signals"])
    # Подсказка не требует согласия. Она не должна отменять одновременный ход лидера.
    actor.actions += 1
    actor.save(update_fields=["actions"])


def coordinate(actor, command, memberships, now, target_id, item_id, note):
    squad = actor.squad
    team = team_for(actor, memberships)
    members = {p.student_id: p for p in team}
    if not actor.assignment.group.allow_squads or len(team) < 2 or _vote(squad, now):
        raise StateConflict("Дождитесь окончания голосования или проверьте состав отряда.")
    if command not in ("REFUSE", "WITHDRAW"):
        check_ready(team, now)
    if command == "NOTE":
        if not squad.leader_id or actor.student_id == squad.leader_id:
            raise StateConflict("Пометку может оставить напарник для выбранного лидера.")
        return _signal(squad, actor, "note", note)
    if command in squad_gifts.COMMANDS:
        squad_gifts.respond(squad, members, actor, command, target_id, item_id, now)
        squad.save(update_fields=["gift"])
    else:
        if command == "ELECT" and target_id not in members:
            raise StateConflict("Выбери участника своего отряда.")
        if target_id == squad.leader_id:
            raise StateConflict("Этот режим уже действует.")
        voter = str(actor.student_id)
        if voter in squad.ballots and squad.ballots[voter] == target_id:
            del squad.ballots[voter]
        else:
            squad.ballots[voter] = target_id
        if list(squad.ballots.values()).count(target_id) <= len(team) // 2:
            squad.save(update_fields=["ballots"])
            actor.actions += 1
            actor.save(update_fields=["actions"])
            return
        squad.leader_id = target_id
        squad.ballots = {}
        squad.signals = {}
        squad.save(update_fields=["leader", "ballots", "signals"])
    for member in team:
        member.actions += 1
        member.save(update_fields=["actions", "log"] if command == "RECEIVE" else ["actions"])


def vote(team, actor, command, direction, now):
    """Возвращает подтверждённое решение лишь при последнем голосе."""
    squad = actor.squad
    proposal = _vote(squad, now)
    if squad.leader_id:
        if command or not direction:
            raise StateConflict("Сейчас отряд ведёт лидер.")
        if actor.student_id != squad.leader_id:
            return _signal(squad, actor, "direction", direction)
        clear_invitations(team)
        squad.signals = {}
        squad.gift = {}
        squad.save(update_fields=["signals", "gift"])
        return {"proposer_id": actor.student_id}
    if command == "CANCEL":
        if not proposal:
            raise StateConflict("Сейчас нет предложенного перехода.")
        proposal = {}
    elif command == "CONFIRM":
        if not proposal or actor.student_id in proposal["confirmed"]:
            raise StateConflict("Этот переход уже подтверждён или отменён.")
        proposal["confirmed"].append(actor.student_id)
    elif direction:
        if proposal:
            raise StateConflict("Уже предложен другой переход.")
        clear_invitations(team)
        squad.gift = {}
        proposal = {"direction": direction, "proposer_id": actor.student_id,
                    "confirmed": [actor.student_id], "until": (now + VOTE_TIME).isoformat()}
    else:
        raise StateConflict("Нет предложения для отряда.")
    agreed = proposal and set(proposal["confirmed"]) == {p.student_id for p in team}
    squad.proposal = {} if agreed else proposal
    squad.save(update_fields=["proposal", "gift"])
    if agreed:
        return proposal
    # Два разных игрока могут подтвердить одно предложение одновременно.
    # Только новое предложение или отмена меняют версию сразу у всех.
    for p in ([actor] if command == "CONFIRM" else team):
        p.actions += 1
        p.save(update_fields=["actions"])
    return None
