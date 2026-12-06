"""The opt-in network path saves exactly one summary for ordinary offline retrieval."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from reposition._github import MAX_RESPONSE_BYTES
from reposition.cli import main

URL = "https://github.com/Example/tools/pull/7"
PR = {
    "number": 7,
    "title": "Cache refresh",
    "body": "Café snapshots",
    "html_url": URL,
    "base": {"repo": {"full_name": "Example/tools"}},
    "comments": 5,
}


class CaptureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "index.sqlite"
        patcher = patch("reposition._github.HTTPSConnection", autospec=True)
        self.addCleanup(patcher.stop)
        self.connect = patcher.start()
        self.connection = self.connect.return_value
        self.response = self.connection.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.getheader.return_value = None
        self.response.read.return_value = json.dumps(PR).encode()

    def cli(self, *args, success=True):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = main([*args, "--db", str(self.db)])
        self.assertEqual(status, 0 if success else 2, err.getvalue() or out.getvalue())
        return json.loads(out.getvalue()) if success else err.getvalue()

    def test_one_get_then_offline_search_and_export(self):
        meta = self.cli("capture", URL.lower() + "/?from=review#discussion")
        self.connect.assert_called_once_with("api.github.com", timeout=15)
        request = self.connection.request.call_args
        self.assertEqual(request.args, ("GET", "/repos/example/tools/pulls/7"))
        self.assertNotIn("authorization", {k.lower() for k in request.kwargs["headers"]})
        self.response.read.assert_called_once_with(MAX_RESPONSE_BYTES + 1)
        self.connection.close.assert_called_once()
        self.connect.side_effect = AssertionError("offline command attempted a network request")
        self.assertEqual(meta["item_count"], 1)
        result = self.cli("search", "snapshots", "--json")["search"]
        self.assertEqual(meta["snapshot_digest"], result["snapshot_digest"])
        self.assertEqual(result["hits"][0]["record"]["uri"], URL)
        saved = self.cli("export")
        self.assertEqual([r["component"] for r in saved["records"]], ["summary"])
        self.assertEqual(saved["records"][0]["text"], "Café snapshots")
        self.assertEqual(saved["coverage"]["comments"], "not acquired")

    def test_only_accept_pr_urls_before_connecting(self):
        for url in (URL.replace("https:", "http:"), URL.replace("github.com", "other.example"),
                    URL.replace("/pull/", "/issues/"), URL.replace("/tools/", "/../"),
                    URL.replace("github.com", "acct@github.com")):
            with self.subTest(url=url):
                self.cli("capture", url, success=False)
        self.connect.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_failures_preserve_previous_snapshot_even_with_replace(self):
        original = self.cli("capture", URL)
        self.response.read.return_value = json.dumps(dict(PR, body="Updated")).encode()
        self.assertIn("--replace", self.cli("capture", URL, success=False))
        self.assertEqual(self.cli("info"), original)
        for status, payload in (
            (200, dict(PR, number=8)), (200, dict(PR, html_url=URL + "9")),
            (200, dict(PR, base={"repo": {"full_name": "other/tools"}})),
            (200, b"{"), (200, b"x" * (MAX_RESPONSE_BYTES + 1)), (404, b""), (301, b""),
            (429, b""),
        ):
            with self.subTest(status=status, size=len(payload)):
                self.response.status = status
                self.response.read.return_value = (
                    payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                )
                self.cli("capture", URL, "--replace", success=False)
                self.assertEqual(self.cli("info"), original)
        self.response.status = 200
        self.response.read.return_value = json.dumps(dict(PR, body=None)).encode()
        updated = self.cli("capture", URL, "--replace")
        self.assertNotEqual(updated["snapshot_digest"], original["snapshot_digest"])
        self.assertEqual(self.cli("export")["records"][0]["text"], "")
