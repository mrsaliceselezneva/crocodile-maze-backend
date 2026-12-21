"""Автономные проверки допуска к публикации. Git и HTTPS заменены локальными ответами."""

import json
import subprocess
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

if __package__:
    from . import github_gate as gate
else:
    import github_gate as gate


VERSIONS = {"backend": "ab" * 20, "frontend": "cd" * 20}


def run(project="backend", number=12, attempt=1, **overrides):
    repo = {"full_name": f"mrsaliceselezneva/crocodile-maze-{project}"}
    return {
        "id": 1000 + number, "workflow_id": 321, "run_number": number, "run_attempt": attempt,
        "name": f"{project.title()} CI", "path": ".github/workflows/ci.yml",
        "repository": repo, "head_repository": repo, "event": "push",
        "head_branch": "main", "head_sha": VERSIONS[project],
        "status": "completed", "conclusion": "success", **overrides,
    }


def page(*runs):
    return {"total_count": len(runs), "workflow_runs": list(runs)}


class GitHubGateTests(unittest.TestCase):
    def setUp(self):
        self.git = self.enterContext(patch.object(gate.subprocess, "run"))
        self.http = self.enterContext(patch.object(gate, "HTTPSConnection"))

    def reply(self, body, status=200):
        client = MagicMock()
        response = client.getresponse.return_value
        response.__enter__.return_value = response
        response.status = status
        response.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()
        return client

    def allowed(self, *runs):
        self.http.side_effect = [self.reply(page(*runs)), self.reply(page(run("frontend")))]
        return gate.ready(VERSIONS)

    def test_exact_main_refs_without_credentials_or_rest_calls(self):
        self.git.side_effect = [
            subprocess.CompletedProcess([], 0, stdout=f"{sha}\trefs/heads/main\n") for sha in VERSIONS.values()
        ]
        self.assertEqual(gate.heads(), VERSIONS)
        self.assertEqual(self.git.call_count, 2)
        for project, call in zip(VERSIONS, self.git.call_args_list, strict=True):
            command = call.args[0]
            self.assertIn("ls-remote", command)
            self.assertEqual(command[-2:], [
                f"https://github.com/mrsaliceselezneva/crocodile-maze-{project}.git", "refs/heads/main",
            ])
            self.assertTrue(call.kwargs["check"])
            self.assertGreater(call.kwargs["timeout"], 0)
            self.assertEqual(call.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(call.kwargs["env"]["GIT_ALLOW_PROTOCOL"], "https")
        self.http.assert_not_called()

    def test_invalid_ref_or_failure_never_produces_a_partial_pair(self):
        sha = VERSIONS["frontend"]
        line = f"{sha}\trefs/heads/main\n"
        for value in ("", line * 2, line + "junk", line.replace("heads", "tags"), line.replace("main", "main2"),
                      line.replace(sha, "0" * 40), line.replace(sha, "z" * 40), line.replace(sha, sha[:7])):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                self.git.return_value = subprocess.CompletedProcess([], 0, stdout=value)
                gate.heads()
        for error in (OSError(), subprocess.TimeoutExpired("git", 15), subprocess.CalledProcessError(2, "git")):
            with self.subTest(error=error), self.assertRaises(RuntimeError):
                self.git.side_effect = [subprocess.CompletedProcess([], 0, stdout=line), error]
                gate.heads()

    def test_checks_both_workflow_files_and_all_push_outcomes(self):
        clients = [
            self.reply(page(run(path=".github/workflows/ci.yml@main"))),
            self.reply(page(run("frontend", path=".github/workflows/ci.yml@refs/heads/main"))),
        ]
        self.http.side_effect = clients
        self.assertTrue(gate.ready(VERSIONS))
        for project, client, call in zip(VERSIONS, clients, self.http.call_args_list, strict=True):
            self.assertEqual(call.args, ("api.github.com",))
            self.assertGreater(call.kwargs["timeout"], 0)
            method, url = client.request.call_args.args
            self.assertEqual(method, "GET")
            parts = urlsplit(url)
            self.assertEqual(parts.path, f"/repos/mrsaliceselezneva/crocodile-maze-{project}/actions/workflows/ci.yml/runs")
            params = parse_qs(parts.query)
            self.assertEqual((params["branch"], params["event"]), (["main"], ["push"]))
            self.assertNotIn("status", params)
            self.assertNotIn("head_sha", params)
            self.assertNotIn("Authorization", client.request.call_args.kwargs["headers"])
            client.close.assert_called_once()
        self.git.assert_not_called()

    def test_success_for_wrong_repo_branch_sha_or_workflow_is_rejected(self):
        for change in (
            {"repository": {"full_name": "fork/project"}}, {"head_repository": {"full_name": "fork/project"}},
            {"event": "pull_request"}, {"event": "workflow_dispatch"}, {"head_branch": "other"},
            {"head_sha": VERSIONS["frontend"]}, {"path": ".github/workflows/other.yml"},
            {"path": ".github/workflows/ci.yml@other"}, {"run_attempt": None}, {"workflow_id": False},
        ):
            with self.subTest(change=change):
                self.assertFalse(self.allowed(run(**change)))
        self.http.side_effect = [self.reply(page(run())), self.reply(page(run("frontend", conclusion="failure")))]
        self.assertFalse(gate.ready(VERSIONS))

    def test_latest_run_and_rerun_take_precedence_even_if_returned_out_of_order(self):
        for change in (
            {"status": "queued"}, {"status": "in_progress", "conclusion": None},
            {"conclusion": "cancelled"}, {"conclusion": "failure"}, {"conclusion": "skipped"},
            {"conclusion": "timed_out"}, {"head_sha": "f" * 40},
        ):
            with self.subTest(change=change):
                self.assertFalse(self.allowed(run(), run(number=13, **change)))
        self.assertFalse(self.allowed(run(attempt=2, status="in_progress"), run()))
        self.assertTrue(self.allowed(run(conclusion="failure"), run(attempt=2)))
        self.assertTrue(self.allowed(run(attempt=3)))
        self.assertFalse(self.allowed(run(number=11, attempt=4), run(conclusion="failure")))
        self.assertFalse(self.allowed(run(), run(attempt=2, id=99)))
        self.assertFalse(self.allowed(run(), run(number=11, id=1012)))
        self.assertFalse(self.allowed(run(), run()))

    def test_only_the_first_page_is_needed_for_a_long_run_history(self):
        payload = page(run(number=300), *(run(number=300-i, conclusion="failure") for i in range(1, gate.PAGE_SIZE)))
        payload["total_count"] = 300
        self.http.side_effect = [self.reply(payload), self.reply(page(run("frontend")))]
        self.assertTrue(gate.ready(VERSIONS))
        self.assertEqual(self.http.call_count, 2)

    def test_bad_versions_do_not_contact_github(self):
        for versions in ({}, {"frontend": "a" * 40}, {**VERSIONS, "extra": "b" * 40},
                         {**VERSIONS, "backend": None}, {**VERSIONS, "backend": "0" * 40}):
            self.assertFalse(gate.ready(versions))
        self.http.assert_not_called()

    def test_errors_missing_or_incomplete_pages_fail_closed(self):
        for payload in (
            b"not-json", b" " * gate.MAX_RESPONSE + b"{}", {}, None, [], page(), page(None),
            {"total_count": 2, "workflow_runs": [run()]}, {"total_count": True, "workflow_runs": [run()]},
            page(run(), {"run_number": 99}), page(run(), run(number=11, workflow_id=88)),
        ):
            self.http.side_effect = [self.reply(payload)]
            self.assertFalse(gate.ready(VERSIONS))
        for status in (301, 304, 403, 404, 429, 503):
            self.http.side_effect = [self.reply(page(run()), status=status)]
            self.assertFalse(gate.ready(VERSIONS))
        for error in (TimeoutError(), ConnectionError(), gate.HTTPException()):
            self.http.side_effect = [self.reply(page(run())), error]
            self.assertFalse(gate.ready(VERSIONS))


if __name__ == "__main__":
    unittest.main()
