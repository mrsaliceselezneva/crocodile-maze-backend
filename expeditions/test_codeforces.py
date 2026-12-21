import json
from datetime import UTC, datetime
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from .codeforces import PAGE_SIZE, CodeforcesError, Submission, UnknownHandle, fetch_page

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
