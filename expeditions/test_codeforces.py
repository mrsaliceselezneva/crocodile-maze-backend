import hashlib
import json
import traceback
from datetime import UTC, datetime
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from .codeforces import (
    PAGE_SIZE, CodeforcesError, Credentials, Submission, UnknownHandle, fetch_contest_ids, fetch_contest_page, fetch_page,
)

ROW = {
    "id": 12, "creationTimeSeconds": 1700000000, "verdict": "OK",
    "problem": {"contestId": 99, "index": "C1", "rating": 1500},
}


def body(data: object) -> BytesIO:
    return BytesIO(json.dumps(data).encode())


class CodeforcesPageTests(TestCase):
    def setUp(self) -> None:
        self.open = self.enterContext(patch("expeditions.codeforces.urlopen"))

    def test_only_one_page_is_loaded_and_sorted(self) -> None:
        pending = {
            "id": 13, "creationTimeSeconds": ROW["creationTimeSeconds"],
            "problem": {"problemsetName": "acmsguru", "index": "100"},
        }
        later = {**ROW, "id": 14, "creationTimeSeconds": 1700000010, "verdict": "WRONG_ANSWER"}
        self.open.return_value = body({"status": "OK", "result": [ROW, pending, later]})
        entries = fetch_page("a+b&c", PAGE_SIZE + 1)
        self.open.assert_called_once()
        parts = urlsplit(self.open.call_args.args[0].full_url)
        self.assertEqual((parts.scheme, parts.netloc, parts.path), ("https", "codeforces.com", "/api/user.status"))
        self.assertEqual(parse_qs(parts.query), {"handle": ["a+b&c"], "from": ["251"], "count": ["250"]})
        self.assertEqual(self.open.call_args.kwargs["timeout"], 6)
        self.assertEqual([row.id for row in entries], [14, 13, 12])
        self.assertEqual(entries[0].verdict, "WRONG_ANSWER")
        when = datetime.fromtimestamp(1700000000, UTC)
        self.assertEqual(entries[1], Submission(13, "acmsguru/100", when, "TESTING", None))
        self.assertEqual(entries[2], Submission(12, "99/C1", when, "OK", 1500))
        self.assertTrue(self.open.return_value.closed)

    def test_empty_page_is_allowed(self) -> None:
        self.open.return_value = body({"status": "OK", "result": []})
        self.assertEqual(fetch_page("student", 1), [])

    def test_invalid_inputs_do_not_make_requests(self) -> None:
        for handle, offset in (("", 1), (" ", 1), ("test", 0), ("test", True), ("test", 1.5)):
            with self.subTest(handle=handle, offset=offset), self.assertRaises(CodeforcesError):
                fetch_page(handle, offset)
        self.open.assert_not_called()

    def test_invalid_page_never_returns_partial_data(self) -> None:
        for data in (None, {}, {"status": "OK"}, {"status": "OK", "result": {}},
                     {"status": "OK", "result": [ROW] * 251}, {"status": "FAILED"}):
            self.open.return_value = body(data)
            with self.assertRaises(CodeforcesError):
                fetch_page("student", 1)
        for changes in (
            {"id": 0}, {"id": True}, {"problem": None}, {"problem": {"index": "B"}},
            {"problem": {**ROW["problem"], "rating": False}}, {"creationTimeSeconds": 2**63 - 1},
            {"verdict": []}, {"creationTimeSeconds": "123"},
        ):
            self.open.return_value = body({"status": "OK", "result": [ROW, {**ROW, **changes}]})
            with self.subTest(changes=changes), self.assertRaises(CodeforcesError):
                fetch_page("student", 1)
        self.open.return_value = BytesIO(b"<html>not json</html>")
        with self.assertRaises(CodeforcesError):
            fetch_page("student", 1)

    def test_unknown_handle_and_transport_errors(self) -> None:
        failed = {"status": "FAILED", "comment": "handle: User with handle missing not found"}
        self.open.return_value = body(failed)
        with self.assertRaisesRegex(UnknownHandle, "хендл"):
            fetch_page("missing", 1)
        for error, message in (
            (HTTPError("url", 400, "", {}, body(failed)), "хендл"),
            (HTTPError("url", 429, "", {}, BytesIO()), "частоту"),
            (HTTPError("url", 503, "", {}, BytesIO()), "503"),
            (URLError("offline"), "получить"), (TimeoutError(), "6 секунд"),
        ):
            self.open.side_effect = error
            with self.subTest(error=error), self.assertRaisesRegex(CodeforcesError, message):
                fetch_page("student", 1)


class PrivateContestTests(TestCase):
    def setUp(self):
        self.auth = Credentials("fixture-key", "fixture-secret")
        self.signed = self.enterContext(patch("expeditions.codeforces._signed_open"))
        self.public = self.enterContext(patch("expeditions.codeforces.urlopen"))
        self.enterContext(patch("expeditions.codeforces.time", return_value=1700000001.9))

    def test_signed_status_scopes_mashup_and_keeps_guests_for_pagination(self):
        self.enterContext(patch("expeditions.codeforces.secrets.token_hex", return_value="15cbce"))
        team = {"members": [{"handle": "foo"}, {"handle": "bar"}]}
        guest = {"participantType": "GHOST", "members": [{"name": "Guest"}]}
        rows = [{**ROW, "contestId": 501, "author": team}, {**ROW, "id": 13, "author": guest}]
        self.signed.return_value = body({"status": "OK", "result": rows})
        data = fetch_contest_page(self.auth, 501, 251)
        self.assertEqual([(s.id, s.problem, handles) for s, handles in data], [
            (13, "501/C1", ()), (12, "501/C1", ("foo", "bar")),
        ])
        self.public.assert_not_called()
        request = self.signed.call_args.args[0]
        self.assertNotIn(self.auth.secret, request.full_url)
        parts = urlsplit(request.full_url)
        self.assertEqual(parts.path, "/api/contest.status")
        canonical = b"15cbce/contest.status?apiKey=fixture-key&contestId=501&count=250&from=251&time=1700000001#fixture-secret"
        self.assertEqual(parse_qs(parts.query), {
            "apiKey": ["fixture-key"], "from": ["251"], "count": ["250"], "contestId": ["501"],
            "time": ["1700000001"], "apiSig": ["15cbce" + hashlib.sha512(canonical).hexdigest()],
        })

    def test_same_problem_key_in_user_and_contest_status(self):
        row = {**ROW, "contestId": 501, "author": {"members": [{"handle": "foo"}]}}
        self.signed.side_effect = [body({"status": "OK", "result": [row]}) for _ in range(2)]
        submission, = fetch_page("foo", 1, auth=self.auth)
        self.assertIn("/api/user.status?", self.signed.call_args.args[0].full_url)
        self.assertEqual(fetch_contest_page(self.auth, 501, 1), [(submission, ("foo",))])

    def test_contest_list_has_no_page_limit_and_excludes_planned_starts(self):
        rows = [{"id": i, "phase": "FINISHED"} for i in range(1, 320)]
        rows += [{"id": 320, "startTimeSeconds": 1700000001}, {"id": 321, "startTimeSeconds": 1700000002},
                 {"id": 322, "phase": "BEFORE"}, {"id": 323}]
        self.signed.return_value = body({"status": "OK", "result": rows})
        self.assertEqual(fetch_contest_ids(self.auth, "abcXYZ"), set(range(1, 321)))
        parts = urlsplit(self.signed.call_args.args[0].full_url)
        self.assertEqual(parts.path, "/api/contest.list")
        self.assertEqual(parse_qs(parts.query)["groupCode"], ["abcXYZ"])
        self.public.return_value = body({"status": "OK", "result": [{"id": 323}]})
        self.assertEqual(fetch_contest_ids(None), {323})
        self.assertEqual(self.public.call_args.args[0].full_url, "https://codeforces.com/api/contest.list?gym=true")

    def test_no_partial_page_for_bad_author_or_contest(self):
        valid = {**ROW, "author": {"members": [{"handle": "foo"}]}}
        for fields in ({"contestId": 999}, {"author": None}, {"author": {"members": "foo"}},
                       {"author": {"members": [{"handle": 42}]}}, {"author": {"members": [{}]}}):
            self.signed.return_value = body({"status": "OK", "result": [valid, {**valid, **fields}]})
            with self.subTest(fields=fields), self.assertRaises(CodeforcesError):
                fetch_contest_page(self.auth, 501, 1)

    def test_no_secrets_in_errors_or_repr(self):
        raw = body({"status": "FAILED", "comment": f"{self.auth.key} {self.auth.secret}"})
        self.signed.side_effect = HTTPError("https://example.invalid/", 400, self.auth.key, {}, raw)
        with self.assertRaises(CodeforcesError) as caught:
            fetch_contest_ids(self.auth)
        text = repr(self.auth) + "".join(traceback.format_exception(caught.exception))
        self.assertNotIn(self.auth.secret, text)
        self.assertNotIn(self.auth.key, text)
        self.assertTrue(raw.closed)
        self.public.assert_not_called()

    def test_signed_requests_never_follow_redirects(self):
        from .codeforces import _NoRedirect

        self.assertIsNone(_NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.invalid/"))

    def test_invalid_credentials_and_contest_parameters(self):
        for key, secret in (("", ""), ("a", " "), ("\n", "x")):
            with self.assertRaises(CodeforcesError):
                Credentials(key, secret)
        for contest, offset in ((-1, 1), (True, 1), (32, False), (42, 0)):
            with self.assertRaises(CodeforcesError):
                fetch_contest_page(self.auth, contest, offset)
        self.signed.assert_not_called()
        self.public.assert_not_called()
