"""Exercise the installed CLI path with private temporary stores and synthetic GitHub responses."""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

from reposition import _draft_github as github
from reposition.cli import main
from reposition.drafts import open_store

REPO = "https://github.com/example/tools"
BASE = "/repos/example/tools"
ISSUE = REPO + "/issues/42"
NEW = REPO + "/issues/new"
PR = REPO + "/pull/17"
SHA = "a" * 40


class DraftTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "private" / "draft.sqlite"
        for name in ("credential", "request"):
            p = patch.object(github, name, autospec=True)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)
        self.credential.return_value = "synthetic"
        self.request.side_effect = self.api
        self.posted = {}

    def cli(self, *args, ok=True):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = main(["draft", "--store", str(self.path), *args])
        self.assertEqual(status, 0 if ok else 2, err.getvalue())
        return json.loads(out.getvalue()) if ok else err.getvalue()

    def api(self, token, method, path, data=None):
        self.assertEqual(token, "synthetic")
        if method == "GET":
            targets = {
                BASE: {"html_url": REPO},
                BASE + "/issues/42": {"html_url": ISSUE},
                BASE + "/pulls/17": {"html_url": PR, "head": {"sha": SHA}},
            }
            return (targets | self.posted)[path]
        self.assertEqual(method, "POST")
        if path == BASE + "/issues":
            receipt = dict(data, id=755, number=93, html_url=REPO + "/issues/93")
            self.posted[BASE + "/issues/93"] = receipt
        elif path == BASE + "/issues/42/comments":
            receipt = dict(data, id=99, html_url=ISSUE + "#issuecomment-99")
            self.posted[BASE + "/issues/comments/99"] = receipt
        elif path == BASE + "/pulls/17/reviews":
            self.assertEqual(data["event"], "COMMENT")
            self.assertEqual(data["commit_id"], SHA)
            receipt = dict(data, state="COMMENTED", id=99, html_url=PR + "#pullrequestreview-99")
            self.posted[path + "/99"] = receipt
        else:
            self.fail(path)
        return receipt

    def test_offline_workflow_across_invocations(self):
        file = self.root / "body.md"
        file.write_text("Café\n\nA second line.\n", encoding="utf-8")
        a = self.cli("new", ISSUE, "--body-file", str(file))
        b = self.cli("new", PR)
        c = self.cli("new", ISSUE.replace("example", "another"))
        self.assertEqual([x["id"] for x in self.cli("list", "--target", ISSUE)], [a["id"]])
        self.assertEqual({x["id"] for x in self.cli("list")}, {x["id"] for x in (a, b, c)})
        self.assertNotIn("body", self.cli("list")[0])
        self.assertEqual(self.cli("show", a["id"])["body"], file.read_text(encoding="utf-8"))
        with patch("sys.stdin", io.StringIO("revised ✓")):
            edited = self.cli("edit", a["id"], "--revision", "1", "--body-file", "-")
        self.assertEqual((edited["body"], edited["revision"]), ("revised ✓", 2))
        preview = self.cli("show", a["id"], "--payload")
        self.assertEqual(preview["path"], BASE + "/issues/42/comments")
        self.assertEqual(
            preview["payload"]["body"], f"revised ✓\n\n<!-- reposition-draft:{a['id']}:2 -->"
        )
        for args in [("edit", "--body", "oops"), ("discard",), ("publish",)]:
            self.assertIn(
                "changed", self.cli(args[0], a["id"], *args[1:], "--revision", "1", ok=False)
            )
        self.cli("discard", a["id"], "--revision", "2")
        self.assertIn("unknown draft", self.cli("show", a["id"], ok=False))
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.request.assert_not_called()
        self.credential.assert_not_called()

    def test_distinct_destinations_and_idempotent_receipts(self):
        for url, args in [(NEW, ["--title", "Report"]), (ISSUE, []), (PR, ["--commit", SHA])]:
            with self.subTest(url=url):
                d = self.cli("new", url, "--body", "Evidence", *args)
                sent = self.cli("publish", d["id"])
                self.assertTrue(sent["receipt"].startswith(REPO))
                self.assertEqual(sent["state"], "published")
                data = self.request.call_args.args[-1]
                self.assertEqual(data["body"], f"Evidence\n\n<!-- reposition-draft:{d['id']}:1 -->")
                self.request.reset_mock()
                self.assertEqual(self.cli("publish", d["id"]), sent)
                self.cli("discard", d["id"], ok=False)
                self.cli("edit", d["id"], "--body", "changed", ok=False)
                self.request.assert_not_called()

    def test_drafts_allow_incomplete_text_but_publish_checks_before_network(self):
        for url in (NEW, ISSUE, PR):
            d = self.cli("new", url)
            self.cli("publish", d["id"], ok=False)
        self.cli("new", ISSUE, "--commit", SHA, ok=False)
        self.cli("new", PR, "--commit", "abc", ok=False)
        self.cli("new", PR, "--title", "wrong type", ok=False)
        for url in (
            ISSUE + "#comment",
            ISSUE.replace("github.com", "github.com@bad.test"),
            ISSUE.replace("/tools/", "/../"),
            ISSUE + "?x=1",
            REPO + "/issues/0",
        ):
            self.cli("new", url, ok=False)
        self.credential.assert_not_called()

    def test_stale_head_and_wrong_target_preserve_editable_state(self):
        d = self.cli("new", PR, "--commit", "b" * 40, "--body", "findings")
        self.assertIn("head changed", self.cli("publish", d["id"], ok=False))
        self.cli("edit", d["id"], "--commit", SHA)
        self.request.side_effect = lambda *_: {"html_url": ISSUE}
        self.assertIn("different destination", self.cli("publish", d["id"], ok=False))
        self.assertEqual(self.cli("show", d["id"])["state"], "draft")
        self.assertTrue(all(c.args[1] == "GET" for c in self.request.call_args_list))

    def test_definite_rejection_allows_retry(self):
        d = self.cli("new", PR, "--body", "Findings")
        self.request.side_effect = [
            self.api("synthetic", "GET", BASE + "/pulls/17"),
            github.Rejected("HTTP 422"),
        ]
        self.assertIn("422", self.cli("publish", d["id"], ok=False))
        self.assertEqual(self.cli("show", d["id"])["state"], "draft")
        self.request.side_effect = self.api
        self.assertEqual(self.cli("publish", d["id"])["state"], "published")

    def test_unknown_outcome_requires_verified_receipt_and_never_resends(self):
        def lost_response(*args):
            response = self.api(*args)
            if args[1] == "POST":
                raise TimeoutError
            return response

        for url in (ISSUE, PR, NEW):
            with self.subTest(url=url):
                args = ["--title", "New issue"] if url == NEW else []
                d = self.cli("new", url, "--body", "Source", *args)
                self.request.side_effect = lost_response
                self.assertIn("unconfirmed", self.cli("publish", d["id"], ok=False))
                self.request.reset_mock()
                self.cli("publish", d["id"], ok=False)
                self.cli("discard", d["id"], ok=False)
                self.cli("edit", d["id"], "--body", "other", ok=False)
                self.cli("recover", d["id"], "--url", ISSUE.replace("example", "other"), ok=False)
                self.request.assert_not_called()
                _, receipt = next(reversed(self.posted.items()))
                link = receipt["html_url"]
                self.request.side_effect = [dict(receipt, body="same text, different draft")]
                self.cli("recover", d["id"], "--url", link, ok=False)
                self.assertEqual(self.cli("show", d["id"])["state"], "unconfirmed")
                self.request.side_effect = self.api
                done = self.cli("recover", d["id"], "--url", link)
                self.assertEqual((done["state"], done["receipt"]), ("published", link))
                self.assertTrue(all(c.args[1] == "GET" for c in self.request.call_args_list))

    def test_recovery_after_interrupted_attempt_without_a_receipt(self):
        d = self.cli("new", ISSUE, "--body", "Hello")
        self.request.side_effect = [{"html_url": ISSUE}, KeyboardInterrupt]
        with self.assertRaises(KeyboardInterrupt):
            self.cli("publish", d["id"])
        self.assertEqual(self.cli("show", d["id"])["state"], "unconfirmed")
        self.request.reset_mock()
        reset = self.cli("recover", d["id"], "--confirmed-unpublished")
        self.assertEqual((reset["state"], reset["revision"]), ("draft", 2))
        self.request.assert_not_called()

    def test_edit_during_preflight_is_not_sent(self):
        d = self.cli("new", ISSUE, "--body", "older")

        def concurrent_edit(*args):
            with open_store(self.path) as other:
                other.edit(d["id"], body="newer")
            return self.api(*args)

        self.request.side_effect = concurrent_edit
        self.assertIn("changed", self.cli("publish", d["id"], ok=False))
        self.assertEqual(self.request.call_count, 1)
        self.assertEqual(self.cli("show", d["id"])["body"], "newer")

    def test_competing_publishers_send_only_one_request(self):
        d = self.cli("new", ISSUE, "--body", "Reply")
        posting, finish = Event(), Event()

        def blocked(*args):
            if args[1] == "POST":
                posting.set()
                self.assertTrue(finish.wait(5))
            return self.api(*args)

        self.request.side_effect = blocked
        errors = []

        def publish():
            try:
                with open_store(self.path) as store:
                    store.publish(d["id"])
            except Exception as exc:
                errors.append(exc)

        first = Thread(target=publish)
        first.start()
        try:
            self.assertTrue(posting.wait(5))
            with open_store(self.path) as second:
                self.assertEqual(second.get(d["id"])["state"], "unconfirmed")
                with self.assertRaisesRegex(ValueError, "unconfirmed"):
                    second.publish(d["id"])
        finally:
            finish.set()
            first.join()
        self.assertFalse(errors)
        self.assertEqual(sum(c.args[1] == "POST" for c in self.request.call_args_list), 1)

    def test_default_location_and_foreign_store(self):
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(self.root / "xdg")}):
            os.environ.pop("REPOSITION_STORE", None)
            with open_store() as store:
                store.create(NEW, "Title", "", None)
        self.assertTrue((self.root / "xdg/reposition/drafts.sqlite").is_file())
        self.path.parent.mkdir()
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE evidence(x)")
        self.assertIn("unrecognized", self.cli("list", ok=False))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(
                db.execute("SELECT name FROM sqlite_master").fetchall(), [("evidence",)]
            )


class DraftTransportTests(unittest.TestCase):
    def setUp(self):
        conn = patch.object(github, "HTTPSConnection", autospec=True)
        self.connect = conn.start()
        self.addCleanup(conn.stop)
        self.connection = self.connect.return_value
        self.response = self.connection.getresponse.return_value.__enter__.return_value

    def test_authenticated_request_with_exact_json(self):
        self.response.status = 201
        self.response.read.return_value = b'{"id":123}'
        result = github.request("example-token", "POST", BASE + "/issues", {"body": "Résumé"})
        self.assertEqual(result, {"id": 123})
        self.connect.assert_called_once_with("api.github.com", timeout=15)
        method, path, raw, headers = self.connection.request.call_args.args
        self.assertEqual((method, path), ("POST", BASE + "/issues"))
        self.assertEqual(json.loads(raw), {"body": "Résumé"})
        self.assertEqual(headers["Authorization"], "Bearer example-token")
        self.connection.close.assert_called_once()

    def test_review_creation_accepts_documented_http_200_and_records_commit(self):
        with tempfile.TemporaryDirectory() as tmp, open_store(Path(tmp) / "drafts") as store:
            draft = store.create(PR, None, "Finding", SHA)
            body = f"Finding\n\n<!-- reposition-draft:{draft['id']}:1 -->"
            url = PR + "#pullrequestreview-812"
            self.response.status = 200
            self.response.read.side_effect = [
                json.dumps({"html_url": PR, "head": {"sha": SHA}}).encode(),
                json.dumps(
                    {
                        "html_url": url,
                        "id": 812,
                        "state": "COMMENTED",
                        "commit_id": SHA,
                        "body": body,
                    }
                ).encode(),
            ]
            with patch.dict(os.environ, {"GH_TOKEN": "synthetic"}):
                published = store.publish(draft["id"])
            self.assertEqual((published["state"], published["receipt"]), ("published", url))
            method, path, raw, _ = self.connection.request.call_args.args
            self.assertEqual((method, path), ("POST", BASE + "/pulls/17/reviews"))
            self.assertEqual(json.loads(raw), {"event": "COMMENT", "commit_id": SHA, "body": body})

    def test_redirects_rejections_and_ambiguous_results(self):
        for status in (301, 401, 403, 404, 422, 429):
            with self.subTest(status=status):
                self.response.status = status
                with self.assertRaises(github.Rejected):
                    github.request("example-token", "POST", BASE + "/issues", {})
                self.assertEqual(self.connection.request.call_count, 1)
                self.connection.reset_mock()
        for status, raw in (
            (503, b""),
            (201, b"[]"),
            (201, b"{"),
            (201, b"X" * (github.MAX_RESPONSE_BYTES + 1)),
        ):
            with self.subTest(status=status, length=len(raw)):
                self.response.status, self.response.read.return_value = status, raw
                with self.assertRaises(ValueError) as error:
                    github.request("example-token", "POST", BASE + "/issues", {})
                self.assertNotIsInstance(error.exception, github.Rejected)

    def test_credentials_only_used_for_github(self):
        with patch.dict(os.environ, {"GH_TOKEN": "first", "GITHUB_TOKEN": "second"}, clear=True):
            self.assertEqual(github.credential(), "first")
        with patch.dict(os.environ, {}, clear=True), patch("subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b"from-gh\n"
            self.assertEqual(github.credential(), "from-gh")
            self.assertEqual(
                run.call_args.args[0], ["gh", "auth", "token", "--hostname", "github.com"]
            )
            run.side_effect = FileNotFoundError
            with self.assertRaisesRegex(ValueError, "gh auth login"):
                github.credential()
        with self.assertRaises(ValueError) as error:
            github.request("private-token\n", "GET", BASE)
        self.assertNotIn("private-token", str(error.exception))
        self.connect.assert_not_called()
