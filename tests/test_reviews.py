import io
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from reposition import _draft_github as github
from reposition.cli import main
from reposition.drafts import APPLICATION_ID, open_store
from reposition.review_feed import observe

REPO = "some/tools"
BASE = "https://github.com/" + REPO
FIRST = "2025-04-03T11:22:33Z"
NEW = "2025-04-03T11:23:33Z"
START = "2025-04-01T00:00:00Z"
SHA = "a" * 40


def item(n, *, repo=REPO, pr=False, stamp=FIRST, state="open", **updates):
    return dict(
        {
            "id": 100 + n,
            "number": n,
            "updated_at": stamp,
            "title": "Investigate",
            "body": "A test",
            "state": state,
            "html_url": f"https://github.com/{repo}/{'pull' if pr else 'issues'}/{n}",
        },
        **({"head": {"sha": SHA}} if pr else {}),
        **updates,
    )


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "store.sqlite"
        self.issues = [item(3)]
        self.pulls = [item(5, pr=True), item(1, pr=True, state="closed")]
        for name in ("list_page", "request", "credential"):
            p = patch.object(github, name, autospec=True)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)
        self.credential.return_value = "example"
        self.list_page.side_effect = self.page
        self.request.side_effect = self.remote

    def page(self, path, token):
        if urlsplit(path).path.endswith("/issues"):
            return self.issues, False
        return self.pulls, False

    def remote(self, token, method, path, data=None):
        if method == "GET":
            return self.pulls[0] if "/pulls/" in path else self.issues[0]
        if "/pulls/" in path:
            return dict(
                id=21,
                html_url=BASE + "/pull/5#pullrequestreview-21",
                state={"REQUEST_CHANGES": "CHANGES_REQUESTED", "COMMENT": "COMMENTED"}[
                    data["event"]
                ],
                **data,
            )
        return dict(id=22, html_url=BASE + "/issues/3#issuecomment-22", **data)

    def cmd(self, command, *args, fail=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = main([command, "--store", str(self.store), *args])
        if fail is not None:
            self.assertEqual(status, 2, err.getvalue())
            self.assertIn(fail, err.getvalue())
        else:
            self.assertEqual(status, 0, err.getvalue())
            return json.loads(out.getvalue())

    def review(self, *args, **opts):
        return self.cmd("review", *args, **opts)

    def draft(self, *args, **opts):
        return self.cmd("draft", *args, **opts)

    def seed(self):
        return self.review("observe", REPO, "--since", START)

    def test_observe_paging_overlap_identity_and_atomic_retry(self):
        self.list_page.side_effect = [
            ([item(3), dict(item(5, pr=True), pull_request={})], True),
            ([item(4)], False),
            ([item(5, pr=True)], False),
        ]
        result = self.seed()
        self.assertEqual((result["pages"], result["added"]), (3, 3))
        self.assertEqual(self.review("show", REPO, "5")["head_sha"], SHA)
        self.assertEqual(
            [parse_qs(urlsplit(c.args[0]).query)["page"][0] for c in self.list_page.call_args_list],
            ["1", "2", "1"],
        )
        self.assertNotIn("since=", self.list_page.call_args.args[0])
        self.credential.assert_not_called()
        self.list_page.side_effect = [([item(3, stamp=NEW)], False), OSError("page failed")]
        self.review("observe", REPO, fail="page failed")
        self.assertIn("since=2025-04-03T11%3A21%3A32Z", self.list_page.call_args_list[-2].args[0])
        self.assertEqual(self.review("show", REPO, "3")["generation"], 1)
        self.list_page.side_effect = [([item(3, stamp=NEW)], False), ([item(5, pr=True)], False)]
        self.assertEqual(self.review("observe", REPO, "--auth")["updated"], 1)
        self.credential.assert_called_once()
        self.list_page.side_effect = [([item(3, stamp=NEW, id=999)], False), ([], False)]
        self.review("observe", REPO, fail="identity")
        self.assertEqual(self.review("show", REPO, "3")["generation"], 2)
        self.list_page.side_effect = self.page
        self.assertEqual(self.review("observe", REPO)["updated"], 0)  # older or identical
        self.list_page.side_effect = [([item(3, repo="other/repo")], False)]
        self.review("observe", REPO, fail="identity")
        self.review("observe", REPO, "--since", START, fail="initial")

    def test_counts_queue_closed_reopened_and_handoff(self):
        self.seed()
        self.assertEqual([i["number"] for i in self.review("queue", REPO)], [3, 5])
        a = self.review("checkout", REPO, "--reviewer", "Alice")
        self.assertEqual((a["reviewer"], a["review_count"]), ("Alice", 0))
        self.review("checkout", REPO, "3", fail="already checked out")
        self.review("checkout", REPO, "1", fail="closed")
        self.assertEqual([i["number"] for i in self.review("queue", REPO)], [5])
        self.review("renew", a["id"], "--minutes", "100")
        self.review("release", a["id"], "--note", "Hardware needed")
        self.review("finish", a["id"], fail="no longer active")
        for expected in (1, 2):
            s = self.review("checkout", REPO, "3")
            for _ in range(2):
                done = self.review("finish", s["id"], "--note", "Checked on Linux")
                self.assertEqual(
                    (done["review_count"], done["status"]), (expected, f"Reviewed ({expected})")
                )
        self.issues = [item(3, state="closed", stamp=NEW)]
        self.review("observe", REPO)
        self.assertEqual(self.review("show", REPO, "3")["status"], "Closed")
        self.issues = [item(3, stamp="2025-04-04T00:00:00Z")]
        self.review("observe", REPO)
        reopened = self.review("show", REPO, "3")
        self.assertEqual((reopened["status"], reopened["review_count"]), ("Queued", 2))
        self.assertEqual(
            [s["note"] for s in reopened["reviews"]],
            ["Hardware needed", "Checked on Linux", "Checked on Linux"],
        )

    def test_release_expiry_and_simultaneous_claims(self):
        self.seed()
        barrier = Barrier(2)

        def claim(who):
            with open_store(self.store) as s:
                barrier.wait(timeout=5)
                try:
                    return s.reviews.checkout(REPO, 3, who, 1)["id"]
                except ValueError as exc:
                    self.assertIn("already checked out", str(exc))

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(claim, ["Alice", "Bob"]))
        [old] = [r for r in results if r]
        with patch("reposition.reviews.time.time", return_value=3000000000):
            self.review("finish", old, fail="no longer active")
            new = self.review("checkout", REPO, "3")
            self.assertNotEqual(old, new["id"])
            self.assertEqual(self.review("show", REPO, "3")["reviews"][0]["state"], "expired")
            self.review("finish", new["id"])
            self.assertEqual(self.review("show", REPO, "3")["review_count"], 1)

    def test_managed_issue_reply_and_pr_change_request(self):
        self.seed()
        for n, action in (("3", "Response Sent"), ("5", "Changes Requested")):
            session = self.review("checkout", REPO, n)
            flags = ["--request-changes"] if n == "5" else []
            draft = self.review("draft", session["id"], "--body", "Please check", *flags)
            self.draft("edit", draft["id"], "--body", "Please add a test.")
            if n == "5":
                payload = self.draft("show", draft["id"], "--payload")["payload"]
                self.assertEqual((payload["commit_id"], payload["event"]), (SHA, "REQUEST_CHANGES"))
                self.review("finish", session["id"])
            sent = self.draft("publish", draft["id"])
            if n == "3":
                self.review("finish", session["id"])
            self.assertEqual(self.draft("publish", draft["id"])["receipt"], sent["receipt"])
            result = self.review("show", REPO, n)
            self.assertEqual(
                (result["status"], result["review_count"], result["queued"]), (action, 1, 0)
            )
            self.assertEqual(result["drafts"][0]["receipt"], sent["receipt"])
            self.assertEqual(result["reviews"][0]["last_action"], action)

    def test_new_generation_preserved_and_draft_can_be_updated_and_rebound(self):
        self.seed()
        s = self.review("checkout", REPO, "5")
        d = self.review("draft", s["id"], "--body", "old")
        self.pulls[0]["head"]["sha"] = "b" * 40  # same timestamp, different revision
        self.review("observe", REPO)
        self.draft("publish", d["id"], fail="changed since checkout")
        self.request.assert_not_called()
        self.review("finish", s["id"])
        item_state = self.review("show", REPO, "5")
        self.assertEqual(
            (item_state["queued"], item_state["status"], item_state["review_count"]),
            (1, "Queued", 1),
        )
        current = self.review("checkout", REPO, "5")
        self.review("attach", current["id"], d["id"], fail="verify the new PR head")
        self.draft("edit", d["id"], "--commit", "b" * 40, "--body", "updated")
        self.review("attach", current["id"], d["id"])
        self.assertEqual(self.draft("publish", d["id"])["state"], "published")
        self.review("finish", current["id"])
        self.assertEqual(self.review("show", REPO, "5")["review_count"], 2)

    def test_unconfirmed_publication_and_late_receipt_preserve_newer_work(self):
        self.seed()
        s = self.review("checkout", REPO, "3")
        d = self.review("draft", s["id"], "--body", "first")
        self.request.side_effect = [self.issues[0], TimeoutError()]
        self.draft("publish", d["id"], fail="unconfirmed")
        self.review("finish", s["id"])
        self.assertEqual(self.review("show", REPO, "3")["status"], "Reviewed (1)")
        self.issues[0].update(updated_at=NEW)
        self.review("observe", REPO)
        payload = self.draft("show", d["id"], "--payload")["payload"]
        receipt = self.remote("example", "POST", "/repos/some/tools/issues/3/comments", payload)
        self.request.side_effect = [receipt]
        self.draft("recover", d["id"], "--url", receipt["html_url"])
        result = self.review("show", REPO, "3")
        self.assertEqual((result["status"], result["queued"]), ("Queued", 1))
        self.assertEqual(result["reviews"][0]["last_action"], "Response Sent")

    def test_foreign_draft_and_unobserved_remote_change(self):
        self.seed()
        s = self.review("checkout", REPO, "3")
        other = self.draft("new", "https://github.com/some/other/issues/3", "--body", "Other")
        self.review("attach", s["id"], other["id"], fail="different item")
        local = self.draft("new", BASE + "/issues/3", "--body", "Mine")
        self.review("attach", s["id"], local["id"])
        self.request.side_effect = [dict(self.issues[0], state="closed")]
        self.draft("publish", local["id"], fail="changed since checkout")
        self.assertEqual(self.draft("show", local["id"])["state"], "draft")
        self.issues[0].update(state="closed", updated_at=NEW)
        self.review("observe", REPO)
        self.review("finish", s["id"], fail="no longer active")
        self.assertEqual(self.review("show", REPO, "3")["status"], "Closed")

    def test_competing_observer_and_repo_isolation(self):
        self.seed()
        with open_store(self.store) as store:
            previous = store.reviews.checkpoint(REPO)
            observe(store.reviews, REPO)
            with self.assertRaisesRegex(ValueError, "another observer"):
                store.reviews.apply(REPO, previous, START, NEW, [], 1)
        self.issues = [item(3, repo="other/repo")]
        self.pulls = []
        self.review("observe", "other/repo", "--since", START)
        self.review("checkout", REPO, "3")
        self.assertEqual(
            self.review("checkout", "other/repo")["target"],
            "https://github.com/other/repo/issues/3",
        )

    def test_repeat_mode_retries_read_failure_and_stops_cleanly(self):
        self.list_page.side_effect = [
            github.PollUnavailable("rate limit", 37),
            (self.issues, False),
            (self.pulls, False),
        ]
        with patch(
            "reposition.review_cli.time.sleep", side_effect=[None, KeyboardInterrupt]
        ) as sleep:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(
                    [
                        "review",
                        "--store",
                        str(self.store),
                        "observe",
                        REPO,
                        "--since",
                        START,
                        "--interval",
                        "5",
                    ]
                )
        self.assertEqual(code, 130)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [37, 5])
        self.assertIn("retrying", err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["added"], 3)
        self.assertEqual(len(self.review("queue", REPO)), 2)

    def test_pagination_transport_keeps_credentials_on_github_and_honors_rate_limit(self):
        # Use the real page reader in isolation from the fixture-backed observer.
        with patch.object(github, "HTTPSConnection", autospec=True) as conn:
            response = conn.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b"[]"
            response.getheader.side_effect = lambda k, default=None: {
                "Link": '<https://elsewhere.invalid/>; rel="next"'
            }.get(k, default)
            self.assertEqual(
                github._exchange(None, "GET", "/repos/some/tools/issues", None, 1024, poll=True)[0],
                [],
            )
            self.assertNotIn("Authorization", conn.return_value.request.call_args.args[-1])
            response.status = 403
            response.getheader.side_effect = lambda k, default=None: {"Retry-After": "61"}.get(
                k, default
            )
            with self.assertRaises(github.PollUnavailable) as error:
                github._exchange("test", "GET", "/repos/some/tools/issues", None, 1024, poll=True)
            self.assertEqual(error.exception.retry_after, 61)
            self.assertEqual(conn.call_args.args, ("api.github.com",))

    def test_same_generation_late_receipt_and_newer_review(self):
        self.seed()
        old = self.review("checkout", REPO, "3")
        draft = self.review("draft", old["id"], "--body", "First")
        self.request.side_effect = [self.issues[0], TimeoutError()]
        self.draft("publish", draft["id"], fail="unconfirmed")
        self.review("finish", old["id"])
        new = self.review("checkout", REPO, "3")
        self.review("finish", new["id"])
        payload = self.draft("show", draft["id"], "--payload")["payload"]
        receipt = self.remote("test", "POST", "/issues/3/comments", payload)
        self.request.side_effect = [receipt]
        self.draft("recover", draft["id"], "--url", receipt["html_url"])
        self.assertEqual(self.review("show", REPO, "3")["status"], "Reviewed (2)")

    def test_issue_change_request_and_ordinary_review_intent(self):
        self.seed()
        s = self.review("checkout", REPO, "3")
        d = self.review("draft", s["id"], "--body", "Please add logs.", "--request-changes")
        self.assertNotIn("event", self.draft("show", d["id"], "--payload")["payload"])
        self.draft("publish", d["id"])
        self.assertEqual(self.review("finish", s["id"])["status"], "Changes Requested")
        standalone = self.draft(
            "new", BASE + "/pull/5", "--body", "Check that", "--request-changes"
        )
        self.draft("edit", standalone["id"], "--comment-only")
        self.assertEqual(
            self.draft("show", standalone["id"], "--payload")["payload"]["event"], "COMMENT"
        )
        self.draft("new", BASE + "/issues/new", "--request-changes", fail="existing issue")

    def test_upgrade_keeps_drafts_and_prior_receipts(self):
        with sqlite3.connect(self.store) as db:
            db.execute(f"PRAGMA application_id={APPLICATION_ID}")
            db.execute("PRAGMA user_version=1")
            db.execute("""CREATE TABLE drafts(id TEXT PRIMARY KEY,target TEXT,title TEXT,body TEXT,
                        revision INTEGER,commit_sha TEXT,sent_sha TEXT,state TEXT,receipt TEXT,updated_at TEXT)""")
            db.execute(
                "INSERT INTO drafts VALUES('a',?,NULL,'hello',3,NULL,NULL,'published',?,'old')",
                (BASE + "/issues/3", BASE + "/issues/3#issuecomment-1"),
            )
        self.seed()
        old = self.draft("publish", "a")
        self.assertEqual(
            (old["revision"], old["state"], old["checkout_id"], old["request_changes"]),
            (3, "published", None, 0),
        )
        self.request.assert_not_called()
