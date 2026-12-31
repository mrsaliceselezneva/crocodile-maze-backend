"""Закрытые тренировки организатора. Один общий обход за все незакрытые сутки."""

import os
from collections.abc import Callable
from datetime import datetime, time, timedelta
from pathlib import Path

from django.utils import timezone

from config.game_time import GAME_ZONE
from users.models import User, codeforces_handle

from .codeforces import (
    PAGE_SIZE, CodeforcesError, Credentials, Submission, fetch_contest_ids, fetch_contest_page,
)
from .rewards import DAY, WINDOW, reserve_request


def credentials() -> Credentials | None:
    # На сервере файл монтирует systemd только в службу начислений.
    path = os.environ.get("CODEFORCES_CREDENTIAL_FILE", "").strip()
    if not path:
        return None
    try:
        key, secret = Path(path).read_text(encoding="utf-8").splitlines()
        if not key.strip() or not secret.strip():
            raise ValueError
    except (OSError, ValueError):
        raise CodeforcesError("Не удалось прочитать ключ организатора Codeforces.") from None
    return Credentials(key.strip(), secret.strip())


def _wait_for_slot(end: datetime, pause: Callable[[float], None]) -> None:
    while True:
        if timezone.now().astimezone(GAME_ZONE).date() != end.date():
            raise CodeforcesError("Начались новые игровые сутки. Перезапускаем обход.")
        due = reserve_request(day=end.date())
        if not due:
            return
        pause(max(0, (due - timezone.now()).total_seconds()))


def _players(player_ids: list[int], end: datetime) -> tuple[set[str], datetime]:
    handles = set()
    lower = end
    players = User.objects.filter(pk__in=player_ids).values_list(
        "username", "date_joined", "codeforces_sync__settled_day",
    )
    for name, joined, settled in players:
        handles.add(codeforces_handle(name).casefold())
        first = joined
        if settled:
            first = datetime.combine(settled + DAY, time.min, GAME_ZONE)
            if first + DAY < end:
                first -= WINDOW
        lower = min(lower, first)
    return handles, lower


def collect(
    auth: Credentials, player_ids: list[int], end: datetime, pause: Callable[[float], None],
    *, check_days: int = 0,
) -> tuple[int, dict[str, list[Submission]]]:
    handles, lower = _players(player_ids, end)
    if check_days:
        lower = end - check_days * DAY
    if not handles or lower >= end:
        return 0, {}

    def slot():
        _wait_for_slot(end, pause)

    # Разница исключает каталог публичных Gym. Учитываем и личные приглашения,
    # и новые мэшапы. Закрытые группы можно также указывать явно.
    slot()
    public = fetch_contest_ids(None)
    slot()
    visible = fetch_contest_ids(auth)
    if not public or not visible:
        raise CodeforcesError("Codeforces вернул пустой список тренировок.")
    contests = visible - public
    for group in os.environ.get("CODEFORCES_GROUPS", "").split():
        slot()
        contests.update(fetch_contest_ids(auth, group))
    for token in os.environ.get("CODEFORCES_CONTESTS", "").split():
        if not token.isascii() or not token.isdigit() or len(token) > 18 or not int(token):
            raise CodeforcesError("Проверьте номера дополнительных контестов Codeforces.")
        contests.add(int(token))
    results: dict[str, list[Submission]] = {}
    for cid in sorted(contests, reverse=True):
        offset = 1
        last_id = None
        while True:
            slot()
            try:
                page = fetch_contest_page(auth, cid, offset)
            except CodeforcesError as exc:
                raise CodeforcesError(f"Контест {cid}, позиция {offset}. {exc}") from exc
            for row, members in page:
                if not lower <= row.created_at < end:
                    continue
                participants = handles.intersection(name.casefold() for name in members)
                if not participants:
                    continue
                if (
                    row.verdict == "TESTING" and row.created_at >= end - DAY
                    and timezone.now() < end + timedelta(minutes=55)
                ):
                    raise CodeforcesError("Ещё проверяются посылки закрытого контеста.")
                if row.verdict == "OK":
                    for name in participants:
                        results.setdefault(name, []).append(row)
            if len(page) < PAGE_SIZE or max(row.created_at for row, _ in page) < lower:
                break
            oldest = min(row.id for row, _ in page)
            if last_id is not None and oldest >= last_id:
                raise CodeforcesError("Codeforces повторил страницу закрытого контеста.")
            last_id = oldest
            offset += len(page)
    return len(contests), results
