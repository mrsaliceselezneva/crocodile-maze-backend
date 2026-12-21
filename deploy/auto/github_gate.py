"""Проверка двух публичных main и их последних запусков CI без токена GitHub."""

from contextlib import closing
from http.client import HTTPException, HTTPSConnection
import json
import os
import re
import subprocess
from urllib.parse import urlencode


REPOSITORIES = {
    "backend": "mrsaliceselezneva/crocodile-maze-backend",
    "frontend": "mrsaliceselezneva/crocodile-maze-frontend",
}
BRANCH = "main"
REF = f"refs/heads/{BRANCH}"
WORKFLOW = "ci.yml"
PATH = f".github/workflows/{WORKFLOW}"
PAGE_SIZE = 5
MAX_RESPONSE = 1_048_576


def _sha(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{40}", value)) and value != "0" * 40


def _head(repo: str) -> str:
    # Не используем авторизацию, подмену URL или настройки из рабочей копии.
    try:
        result = subprocess.run(
            [
                "git", "-c", "http.followRedirects=false", "ls-remote", "--refs", "--exit-code",
                f"https://github.com/{repo}.git", REF,
            ],
            env={
                "PATH": os.defpath, "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https",
            },
            cwd="/", stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15,
            encoding="ascii",
        )
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        raise RuntimeError(f"Не удалось прочитать {repo} {REF}.") from error
    sha, _, ref = result.stdout.removesuffix("\n").partition("\t")
    if ref != REF or not _sha(sha):
        raise RuntimeError(f"Неоднозначный ответ git для {repo} {REF}.")
    return sha


def heads() -> dict[str, str]:
    """Вернуть обе ревизии или остановить проверку с RuntimeError."""
    return {project: _head(repo) for project, repo in REPOSITORIES.items()}


def _runs(repo: str):
    # Не фильтруем по SHA и успеху. Иначе при новом push можно увидеть
    # старый зелёный запуск, пока актуальная проверка ещё не завершена.
    query = urlencode({
        "branch": BRANCH, "event": "push", "per_page": PAGE_SIZE, "exclude_pull_requests": "true",
    })
    path = f"/repos/{repo}/actions/workflows/{WORKFLOW}/runs?{query}"
    with closing(HTTPSConnection("api.github.com", timeout=10)) as client:
        client.request("GET", path, headers={
            "User-Agent": "crocodile-maze-deploy",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2026-03-10",
            "Cache-Control": "no-cache",
        })
        with client.getresponse() as response:
            if response.status != 200:
                return None
            data = response.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                return None
            return json.loads(data)


def _latest_success(payload: object, repo: str, sha: str) -> bool:
    if not isinstance(payload, dict):
        return False
    count, runs = payload.get("total_count"), payload.get("workflow_runs")
    if type(count) is not int or count < 1 or not isinstance(runs, list) or len(runs) != min(count, PAGE_SIZE):
        return False

    # run_number растёт при новом запуске этого workflow. У повторной
    # попытки прежние id и run_number, меняется только run_attempt.
    attempts = {}
    ids = {}
    for run in runs:
        if not isinstance(run, dict):
            return False
        if any(type(run.get(k)) is not int or run[k] < 1 for k in ("id", "workflow_id", "run_number", "run_attempt")):
            return False
        number, attempt = run["run_number"], run["run_attempt"]
        if run["workflow_id"] != runs[0]["workflow_id"] or ids.setdefault(number, run["id"]) != run["id"]:
            return False
        if (number, attempt) in attempts:
            return False
        attempts[number, attempt] = run

    if len(set(ids.values())) != len(ids):
        return False
    latest = attempts[max(attempts)]
    for key in ("repository", "head_repository"):
        source = latest.get(key)
        if not isinstance(source, dict) or source.get("full_name") != repo:
            return False
    return (
        latest.get("path") in (PATH, f"{PATH}@{BRANCH}", f"{PATH}@{REF}", f"{PATH}@{sha}")
        and latest.get("event") == "push"
        and latest.get("head_branch") == BRANCH
        and latest.get("head_sha") == sha
        and latest.get("status") == "completed"
        and latest.get("conclusion") == "success"
    )


def ready(versions: dict[str, str]) -> bool:
    """При нехватке данных или недоступности GitHub остаёмся на текущем релизе."""
    if not isinstance(versions, dict) or versions.keys() != REPOSITORIES.keys() or not all(map(_sha, versions.values())):
        return False
    try:
        return all(_latest_success(_runs(repo), repo, versions[project]) for project, repo in REPOSITORIES.items())
    except (OSError, HTTPException, ValueError, RecursionError):
        return False
