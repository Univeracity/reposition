"""Public release ancestry and GitHub line permalinks are separate observations."""

import base64
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from reposition.capture import capture_pr
from reposition.cli import main

REPO = "example/tools"
SITE = f"https://github.com/{REPO}"
API = f"/repos/{REPO}"
PR_URL = f"{SITE}/pull/7"
MERGE, TIP, TAG_OBJECT, OTHER = (letter * 40 for letter in "abcd")
TAG = "series/v2"
FILE = "docs/usage é.md"
ENCODED_FILE = "docs/usage%20%C3%A9.md"
FILE_URL = f"{SITE}/blob/{TIP}/{ENCODED_FILE}"
FILE_ENDPOINT = f"{API}/contents/{ENCODED_FILE}?ref={TIP}"
SOURCE = "é🙂\r\nneedle\u2028here\r\nlast line"


def file_response(content):
    return {
        "type": "file",
        "encoding": "base64",
        "path": FILE,
        "html_url": FILE_URL,
        "sha": hashlib.sha1(
            b"blob %d\0" % len(content) + content, usedforsecurity=False
        ).hexdigest(),
        "content": base64.encodebytes(content).decode(),
        "size": len(content),
    }


class GitHubContextTests(unittest.TestCase):
    def setUp(self):
        self.pr = {
            "html_url": PR_URL,
            "number": 7,
            "base": {"repo": {"full_name": REPO}},
            "title": "Example change",
            "body": "PR body",
            "merged": True,
            "merge_commit_sha": MERGE,
        }
        self.ref = {"ref": f"refs/tags/{TAG}", "object": {"type": "tag", "sha": TAG_OBJECT}}
        self.tag = {"sha": TAG_OBJECT, "object": {"type": "commit", "sha": TIP}}
        self.routes = {
            f"{API}/pulls/7": self.pr,
            f"{API}/releases/tags/series%2Fv2": {
                "tag_name": TAG,
                "id": 99,
                "draft": False,
                "prerelease": True,
                "body": "Fixed latency",
                "name": None,
                "html_url": f"{SITE}/releases/tag/{TAG}",
            },
            f"{API}/git/ref/tags/{TAG}": self.ref,
            f"{API}/git/tags/{TAG_OBJECT}": self.tag,
            FILE_ENDPOINT: file_response(SOURCE.encode()),
        }

        def respond(path, **kwargs):
            if path not in self.routes:
                self.fail(f"unexpected request {path}")
            return self.routes[path]

        patcher = patch("reposition._github.get_object", side_effect=respond)
        self.addCleanup(patcher.stop)
        self.get = patcher.start()

    def compare(self, tip, status, common):
        self.tag["object"]["sha"] = tip
        pair = f"{MERGE}...{tip}"
        response = {
            "html_url": f"{SITE}/compare/{pair}",
            "status": status,
            "base_commit": {"sha": MERGE},
            "merge_base_commit": {"sha": common},
        }
        self.routes[f"{API}/compare/{pair}?per_page=1&page=2"] = response
        return response

    def test_release_ancestry_in_both_directions_and_edited_notes(self):
        for status, tip, common, contains in (
            ("identical", MERGE, MERGE, True),
            ("ahead", TIP, MERGE, True),
            ("behind", TIP, TIP, False),
            ("diverged", TIP, OTHER, False),
        ):
            with self.subTest(status=status):
                self.compare(tip, status, common)
                snap = capture_pr(PR_URL, release=TAG)
                self.get.assert_any_call(f"{API}/pulls/7", version="2022-11-28")
                ev = snap.coverage["release"]
                self.assertEqual(
                    (ev["tag_commit"], ev["merge_commit"], ev["contains_merge_commit"]),
                    (tip, MERGE, contains),
                )
                self.assertEqual(ev["tag_object"], TAG_OBJECT)
                self.assertTrue(ev["prerelease"])
                self.assertEqual(snap.records[1].text, "Fixed latency")
        self.routes[f"{API}/releases/tags/series%2Fv2"]["body"] = "Edited after publication"
        revised = capture_pr(PR_URL, release=TAG)
        self.assertNotEqual(snap.digest, revised.digest)
        self.assertNotEqual(snap.records[1].source_revision, revised.records[1].source_revision)

    def test_unmerged_pr_with_preview_merge_sha_never_compared(self):
        self.pr["merged"] = False
        self.ref["object"] = {"type": "commit", "sha": TIP}
        release = capture_pr(PR_URL, release=TAG).coverage["release"]
        self.assertIsNone(release["contains_merge_commit"])
        self.assertEqual(release["compare_status"], "pr_unmerged")
        self.assertEqual(self.get.call_count, 3)

    def test_git_evidence_with_wrong_identity_or_inconsistent_status_refused(self):
        comparison = self.compare(TIP, "ahead", MERGE)
        for obj, key, value in (
            (self.ref, "ref", "refs/heads/series/v2"),
            (self.tag, "sha", OTHER),
            (comparison, "base_commit", {"sha": OTHER}),
            (comparison, "status", "behind"),
            (comparison, "html_url", f"{SITE}/compare/{TIP}...{MERGE}"),
            (self.pr, "merge_commit_sha", None),
        ):
            with (
                self.subTest(key=key),
                patch.dict(obj, {key: value}),
                self.assertRaises(ValueError),
            ):
                capture_pr(PR_URL, release=TAG)
        with patch.dict(self.tag, {"object": {"type": "tag", "sha": TAG_OBJECT}}):
            with self.assertRaisesRegex(ValueError, "four annotated tags"):
                capture_pr(PR_URL, release=TAG)

    def test_capture_and_offline_retrieval_keep_source_coordinates(self):
        self.compare(TIP, "ahead", MERGE)
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "test.sqlite")

            def cli(*args):
                stream = io.StringIO()
                with redirect_stdout(stream):
                    self.assertEqual(main([*args, "--db", db]), 0)
                return json.loads(stream.getvalue())

            original = cli("capture", PR_URL, "--lines", FILE_URL + "#L2-L3", "--release", TAG)
            with (
                patch.dict(self.routes[FILE_ENDPOINT], {"sha": OTHER}),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(
                    main(["capture", PR_URL, "--lines", FILE_URL + "#L2", "--replace", "--db", db]),
                    2,
                )
            self.get.side_effect = AssertionError("offline retrieval contacted GitHub")
            self.assertEqual(cli("info"), original)
            result = cli("search", "needle", "--component", "source_lines", "--json")
            record = result["search"]["hits"][0]["record"]
            self.assertEqual(record["text"], "needle\u2028here\r\nlast line")
            self.assertEqual(record["source_start"], len("é🙂\r\n"))
            self.assertEqual(record["uri"], FILE_URL + "#L2-L3")
            excerpt = result["evidence"]["excerpts"][0]
            self.assertEqual(
                SOURCE[excerpt["source_start"] : excerpt["source_end"]], excerpt["text"]
            )
            self.assertEqual(
                excerpt["sha256"], hashlib.sha256(excerpt["text"].encode()).hexdigest()
            )
            self.assertEqual(
                cli("search", "latency", "--component", "release_notes", "--json")["search"][
                    "hits"
                ][0]["record"]["uri"],
                f"{SITE}/releases/tag/{TAG}",
            )

    def test_refuse_unpinned_foreign_and_out_of_bounds_line_selections(self):
        for link in (
            FILE_URL.replace(TIP, "main") + "#L2",
            FILE_URL.replace(REPO, "other/tools") + "#L2",
            FILE_URL + "#L3-L1",
            FILE_URL + "#L2-L202",
            FILE_URL + "#L0",
            FILE_URL,
        ):
            with self.subTest(link=link), self.assertRaises(ValueError):
                capture_pr(PR_URL, lines=link)
        self.get.assert_not_called()
        for content, anchor in (
            (b"ok\n", "#L2"),
            (b"", "#L1"),
            (b"x\x00y", "#L1"),
            (b"\xff", "#L1"),
            (b"x" * 65537, "#L1"),
        ):
            with (
                self.subTest(size=len(content)),
                patch.dict(self.routes, {FILE_ENDPOINT: file_response(content)}),
            ):
                with self.assertRaises(ValueError):
                    capture_pr(PR_URL, lines=FILE_URL + anchor)
