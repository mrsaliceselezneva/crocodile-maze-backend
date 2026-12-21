"""Одна публичная страница посылок. Никаких записей в БД или повторных запросов."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

PAGE_SIZE = 250
_MAX_BYTES = 4 * 1024 * 1024
_INVALID = "Codeforces вернул неполные или некорректные данные посылок."
_BUSY = "Codeforces ограничил частоту запросов. Попробуйте позже."


class CodeforcesError(Exception):
    pass


class UnknownHandle(CodeforcesError):
    """Повторять тот же запрос в течение ночи бессмысленно."""


@dataclass(frozen=True, slots=True)
class Submission:
    id: int
    problem: str
    created_at: datetime
    verdict: str
    rating: int | None


def _positive(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise CodeforcesError(_INVALID)
    return value


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise CodeforcesError(_INVALID)
    return value.strip()


def _submission(row: object) -> Submission:
    if not isinstance(row, dict) or not isinstance(row.get("problem"), dict):
        raise CodeforcesError(_INVALID)
    problem = row["problem"]
    contest = problem.get("contestId", row.get("contestId"))
    scope = str(_positive(contest)) if contest is not None else _text(problem.get("problemsetName"))
    index = _text(problem.get("index"))
    rating = problem.get("rating")
    if rating is not None and (type(rating) is not int or not 0 <= rating <= 2**31 - 1):
        raise CodeforcesError(_INVALID)
    try:
        submitted = datetime.fromtimestamp(_positive(row.get("creationTimeSeconds")), UTC)
    except (OverflowError, OSError, ValueError):
        raise CodeforcesError(_INVALID) from None
    # До завершения проверки Codeforces может не вернуть verdict.
    verdict = row.get("verdict")
    return Submission(
        id=_positive(row.get("id")), problem=f"{scope}/{index}", created_at=submitted,
        verdict="TESTING" if verdict is None else _text(verdict), rating=rating,
    )


def _page(raw: bytes) -> list[Submission]:
    if len(raw) > _MAX_BYTES:
        raise CodeforcesError(_INVALID)
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise CodeforcesError(_INVALID) from None
    if not isinstance(payload, dict):
        raise CodeforcesError(_INVALID)
    if payload.get("status") == "FAILED":
        comment = str(payload.get("comment", "")).casefold()
        if "handle" in comment and ("not found" in comment or "invalid" in comment):
            raise UnknownHandle("Пользователь не найден в Codeforces. Проверьте хендл.")
        if "limit exceeded" in comment:
            raise CodeforcesError(_BUSY)
        raise CodeforcesError("Codeforces отклонил запрос посылок.")
    rows = payload.get("result")
    if payload.get("status") != "OK" or not isinstance(rows, list) or len(rows) > PAGE_SIZE:
        raise CodeforcesError(_INVALID)
    entries = [_submission(row) for row in rows]
    return sorted(entries, key=lambda entry: (entry.created_at, entry.id), reverse=True)


def fetch_page(handle: str, offset: int) -> list[Submission]:
    """Загрузить до PAGE_SIZE посылок по позиции от 1, от новых к старым."""
    if not isinstance(handle, str) or not handle.strip():
        raise CodeforcesError("Укажите хендл Codeforces.")
    if type(offset) is not int or offset < 1:
        raise CodeforcesError("Номер первой посылки должен быть положительным целым числом.")
    try:
        query = urlencode({"handle": handle.strip(), "from": offset, "count": PAGE_SIZE})
        request = Request(
            "https://codeforces.com/api/user.status?" + query,
            headers={"Accept": "application/json", "User-Agent": "CrocodileMaze/1.0"},
        )
        try:
            response = urlopen(request, timeout=6)
        except HTTPError as error:
            # Ответ FAILED с причиной приходит и при HTTP 400, в частности для незнакомого хендла.
            if error.code == 400:
                with error:
                    _page(error.read(_MAX_BYTES + 1))
            else:
                error.close()
            if error.code == 429:
                raise CodeforcesError(_BUSY) from None
            raise CodeforcesError(f"Codeforces недоступен (HTTP {error.code}). Попробуйте позже.") from None
        with response:
            return _page(response.read(_MAX_BYTES + 1))
    except TimeoutError:
        raise CodeforcesError("Codeforces не ответил за 6 секунд. Попробуйте позже.") from None
    except (URLError, OSError, HTTPException, ValueError):
        raise CodeforcesError("Не удалось получить посылки Codeforces. Попробуйте позже.") from None
