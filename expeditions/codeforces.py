"""Запросы к Codeforces без записей в БД и повторных обращений к API."""

import hashlib
import json
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.client import HTTPException
from time import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

PAGE_SIZE = 250
_MAX_BYTES = 4 * 1024 * 1024
_MAX_LIST_BYTES = 24 * 1024 * 1024
_INVALID = "Codeforces вернул неполные или некорректные данные посылок."
_BUSY = "Codeforces ограничил частоту запросов. Попробуйте позже."


class CodeforcesError(Exception):
    pass


class UnknownHandle(CodeforcesError):
    """Повторять тот же запрос в течение ночи бессмысленно."""


@dataclass(frozen=True, slots=True)
class Credentials:
    key: str = field(repr=False)
    secret: str = field(repr=False)

    def __post_init__(self) -> None:
        if not all(isinstance(v, str) and v and v.isprintable() and " " not in v for v in (self.key, self.secret)):
            raise CodeforcesError("Проверьте ключ API Codeforces и его секрет.")


class _NoRedirect(HTTPRedirectHandler):
    # Не передаём подписанный URL другому серверу даже по ответу 30x.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_signed_open = build_opener(_NoRedirect).open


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


def _submission(row: dict, contest_id: int | None = None) -> Submission:
    if not isinstance(row.get("problem"), dict):
        raise CodeforcesError(_INVALID)
    problem = row["problem"]
    # В мэшапе problem.contestId может относиться к исходной задаче.
    contest = _positive(row["contestId"]) if "contestId" in row else contest_id
    if contest_id is not None and contest != contest_id:
        raise CodeforcesError(_INVALID)
    if contest is None:
        contest = problem.get("contestId")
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


def _rows(raw: bytes, limit: int) -> list[dict]:
    if len(raw) > limit:
        raise CodeforcesError(_INVALID)
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise CodeforcesError(_INVALID) from None
    if not isinstance(payload, dict):
        raise CodeforcesError(_INVALID)
    if payload.get("status") == "FAILED":
        # Сообщение Codeforces может содержать параметры запроса, включая ключ.
        comment = payload.get("comment")
        comment = comment.casefold() if isinstance(comment, str) else ""
        if "handle" in comment and ("not found" in comment or "invalid" in comment):
            raise UnknownHandle("Пользователь не найден в Codeforces. Проверьте хендл.")
        if "limit exceeded" in comment:
            raise CodeforcesError(_BUSY)
        raise CodeforcesError("Codeforces отклонил запрос.")
    rows = payload.get("result")
    if payload.get("status") != "OK" or not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise CodeforcesError(_INVALID)
    if limit == _MAX_BYTES and len(rows) > PAGE_SIZE:
        raise CodeforcesError(_INVALID)
    return rows


def _request(method: str, params: dict, auth: Credentials | None, now: int) -> list[dict]:
    limit = _MAX_LIST_BYTES if method == "contest.list" else _MAX_BYTES
    try:
        if auth is not None:
            params = {**params, "apiKey": auth.key, "time": now}
            prefix = secrets.token_hex(3)
            pairs = "&".join(f"{key}={value}" for key, value in sorted(params.items()))
            message = f"{prefix}/{method}?{pairs}#{auth.secret}"
            params["apiSig"] = prefix + hashlib.sha512(message.encode()).hexdigest()
        request = Request(
            f"https://codeforces.com/api/{method}?" + urlencode(params),
            headers={"Accept": "application/json", "User-Agent": "CrocodileMaze/1.0"},
        )
        try:
            response = (urlopen if auth is None else _signed_open)(request, timeout=6)
        except HTTPError as error:
            # Ответ FAILED с причиной приходит и при HTTP 400, в частности для незнакомого хендла.
            if error.code == 400:
                with error:
                    try:
                        _rows(error.read(limit + 1), limit)
                    except CodeforcesError as exc:
                        raise exc from None
            else:
                error.close()
            if error.code == 429:
                raise CodeforcesError(_BUSY) from None
            raise CodeforcesError(f"Codeforces недоступен (HTTP {error.code}). Попробуйте позже.") from None
        with response:
            return _rows(response.read(limit + 1), limit)
    except TimeoutError:
        raise CodeforcesError("Codeforces не ответил за 6 секунд. Попробуйте позже.") from None
    except (URLError, OSError, HTTPException, ValueError):
        raise CodeforcesError("Не удалось получить данные Codeforces. Попробуйте позже.") from None


def _pagination(offset: int) -> dict:
    if type(offset) is not int or not 1 <= offset <= 2**63 - 1:
        raise CodeforcesError("Номер первой посылки должен быть положительным целым числом.")
    return {"from": offset, "count": PAGE_SIZE}


def fetch_page(handle: str, offset: int, *, auth: Credentials | None = None) -> list[Submission]:
    """Загрузить до PAGE_SIZE посылок по позиции от 1, от новых к старым."""
    if not isinstance(handle, str) or not handle.strip():
        raise CodeforcesError("Укажите хендл Codeforces.")
    params = {"handle": handle.strip(), **_pagination(offset)}
    rows = _request("user.status", params, auth, int(time()))
    return sorted(map(_submission, rows), key=lambda entry: (entry.created_at, entry.id), reverse=True)


def fetch_contest_ids(auth: Credentials | None, group: str = "") -> set[int]:
    """Доступные тренировки, кроме будущих и отложенных стартов."""
    params = {"gym": "true"}
    if group:
        params["groupCode"] = _text(group)
    now = int(time())
    contests = set()
    for row in _request("contest.list", params, auth, now):
        contest = _positive(row.get("id"))
        start = row.get("startTimeSeconds")
        if start is not None and type(start) is not int:
            raise CodeforcesError(_INVALID)
        phase = row.get("phase")
        if phase == "BEFORE" or (start is not None and start > now):
            continue
        # В публичном списке дат может не быть. Его ID всё равно нужны для исключения открытых тренировок.
        started = phase in ("CODING", "PENDING_SYSTEM_TEST", "SYSTEM_TEST", "FINISHED")
        if auth is None or (start is not None and start > 0) or started:
            contests.add(contest)
    return contests


def _handles(author: object) -> tuple[str, ...]:
    if not isinstance(author, dict) or not isinstance(author.get("members"), list):
        raise CodeforcesError(_INVALID)
    handles = []
    for member in author["members"]:
        if not isinstance(member, dict):
            raise CodeforcesError(_INVALID)
        if not member.get("handle") and (member.get("name") or author.get("participantType") in ("GHOST", "VIRTUAL")):
            continue
        handles.append(_text(member.get("handle")))
    return tuple(handles)


def fetch_contest_page(
    auth: Credentials, contest_id: int, offset: int,
) -> list[tuple[Submission, tuple[str, ...]]]:
    """Сохраняем длину страницы для пагинации, даже если у гостя нет хендла."""
    if not isinstance(auth, Credentials):
        raise CodeforcesError("Укажите ключ API Codeforces.")
    params = {"contestId": _positive(contest_id), **_pagination(offset)}
    rows = _request("contest.status", params, auth, int(time()))
    entries = [(_submission(row, contest_id), _handles(row.get("author"))) for row in rows]
    return sorted(entries, key=lambda pair: (pair[0].created_at, pair[0].id), reverse=True)
