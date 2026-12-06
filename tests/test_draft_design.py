"""Sirius handoffs and boundaries between local policy, remote writes and read-back."""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from reposition import _draft_github as gh
from reposition import draft_actions
from reposition.cli import main
from reposition.drafts import APPLICATION_ID
from reposition.models import SCHEMA, canonical
from reposition.reviews import migrate

BASE = "https://github.com/example/sirius"
ISSUE = BASE + "/issues/8"
PR = BASE + "/pull/5"
REPO = "example/sirius"
SHA = "a" * 40
T = "2026-10-01T12:00:00Z"
T2 = "2026-10-01T12:00:12Z"


class DesignTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(tmp.name)
        self.path = Path(tmp.name) / "drafts.sqlite"
        env = patch.dict(os.environ, {"REPOSITION_STORE": str(self.path)})
        env.start()
        self.addCleanup(env.stop)
        self.issue = dict(
            id=8,
            number=8,
            title="Fix cache lookup",
            body="Before",
            state="open",
            comments=0,
            html_url=ISSUE,
            updated_at=T,
        )
        self.pr = dict(
            id=15,
            number=5,
            title="Fix lookup",
            body="Changes",
            state="open",
            draft=False,
            comments=0,
            html_url=PR,
            updated_at=T,
            head={"sha": SHA},
        )
        self.timeline = []
        self.remote_inline = []
        self.run_state = "success"
        self.writes = []
        for name in ("request", "list_page", "credential"):
            p = patch.object(gh, name, autospec=True)
            m = p.start()
            self.addCleanup(p.stop)
            setattr(self, name, m)
        self.credential.return_value = "synthetic"
        self.request.side_effect = self.remote
        self.list_page.side_effect = self.pages

    def pages(self, path, token):
        if "/timeline?" in path:
            return self.timeline, False
        if "/reviews/" in path:
            return self.remote_inline, False
        if "/comments?" in path:
            return [], False
        if "/files?" in path:
            return [], False
        if "/issues?" in path:
            return [self.issue], False
        if "/pulls?" in path:
            return [self.pr], False
        self.fail(path)

    def remote(self, token, method, path, data=None):
        if method == "GET":
            if path.endswith("/status"):
                return {"sha": SHA, "total_count": 0, "state": "pending", "statuses": []}
            if "/check-runs?" in path:
                return {
                    "total_count": 1,
                    "check_runs": [
                        {
                            "id": 1,
                            "name": "tests",
                            "head_sha": SHA,
                            "status": "completed",
                            "conclusion": self.run_state,
                        }
                    ],
                }
            return self.pr if "/pulls/" in path else self.issue
        self.writes.append((method, path, data))
        if method == "PUT":
            return dict(merged=True, sha="b" * 40)
        if method == "PATCH":
            return dict(self.issue, **data)
        if path.endswith("/reviews"):
            return dict(
                id=91,
                html_url=PR + "#pullrequestreview-91",
                body=data["body"],
                commit_id=data["commit_id"],
                submitted_at=T2,
                state={
                    "COMMENT": "COMMENTED",
                    "APPROVE": "APPROVED",
                    "REQUEST_CHANGES": "CHANGES_REQUESTED",
                }[data["event"]],
            )
        return dict(id=90, html_url=ISSUE + "#issuecomment-90", body=data["body"], created_at=T2)

    def cli(self, *args, err=None, raw=False):
        out, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(errors):
            status = main(list(args))
        if err:
            self.assertNotEqual(status, 0)
            self.assertIn(err, errors.getvalue() + out.getvalue())
            return
        self.assertEqual(status, 0, errors.getvalue())
        return out.getvalue() if raw else json.loads(out.getvalue())

    def seed(self):
        self.cli("review", "observe", REPO, "--since", "2026-10-01T00:00:00Z")

    def checkout(self, n, who):
        return self.cli("review", "checkout", REPO, n, "--reviewer", who)["id"]

    def policy(self, rules):
        path = self.path.with_suffix(".json")
        path.write_text(json.dumps(rules))
        self.cli("review", "policy", REPO, "--file", str(path))

    def test_two_peer_handoff_one_revision_and_audit(self):
        self.seed()
        c1 = self.checkout("8", "one")
        d = self.cli("review", "draft", c1, "--body", "Initial")["id"]
        self.cli("review", "finish", c1, "--handoff", "--note", "Peer check")
        self.assertEqual(self.cli("draft", "show", d)["review_state"], "in_review")
        self.assertEqual(self.cli("review", "show", REPO, "8")["review_count"], 0)
        c2 = self.checkout("8", "two")
        edit = self.cli(
            "draft",
            "edit",
            d,
            "--checkout",
            c2,
            "--body",
            "Refined",
            "--revision",
            "1",
            "--note",
            "Checked the reproduction",
        )
        self.assertEqual(
            (edit["checkout_id"], edit["revision"], edit["review_state"]), (c2, 2, "editing")
        )
        self.cli("draft", "edit", d, "--revision", "1", "--body", "Lost", err="changed")
        self.assertEqual(self.cli("review", "finish", c2)["unattached_drafts"], [])
        self.assertTrue(self.cli("draft", "show", d, "--payload")["publishable"])
        delta = self.cli("draft", "diff", d, raw=True)
        self.assertIn("-Initial\n", delta)
        self.assertIn("+Refined\n", delta)
        history = self.cli("draft", "history", d)["revisions"]
        self.assertEqual([r["author"] for r in history], ["one", "two"])
        self.assertEqual(history[1]["content"]["checkout_id"], c2)

    def test_unattached_edit_and_finish_warn_before_publish(self):
        self.seed()
        c1 = self.checkout("8", "one")
        draft = self.cli("review", "draft", c1, "--body", "Initial")["id"]
        self.cli("review", "finish", c1)
        c2 = self.checkout("8", "two")
        self.assertIn("warnings", self.cli("draft", "edit", draft, "--body", "Second"))
        info = self.cli("draft", "show", draft, "--payload")
        self.assertFalse(info["publishable"])
        self.assertIn("newer", str(info["blocking_reasons"]))
        self.assertEqual(self.cli("review", "finish", c2)["unattached_drafts"], [draft])
        self.request.assert_not_called()

    def test_signoff_policy_invalidated_by_any_edit_and_concerns(self):
        self.policy({"issue_comment": {"min_signoffs": 1, "reviewers": ["sam"]}})
        d = self.cli("draft", "new", ISSUE, "--author", "one", "--body", "Initial")["id"]
        self.cli("draft", "signoff", d, "--revision", "1", "--reviewer", "one")
        self.assertEqual(self.cli("draft", "show", d)["review_state"], "in_review")
        self.cli("draft", "publish", d, err="distinct")
        self.cli(
            "draft", "signoff", d, "--revision", "1", "--reviewer", "sam", "--verdict", "concerns"
        )
        self.cli("draft", "publish", d, err="concerns")
        self.cli("draft", "edit", d, "--revision", "1", "--body", "Refined", "--author", "two")
        self.cli("draft", "publish", d, err="distinct")
        self.cli("draft", "signoff", d, "--revision", "1", "--reviewer", "sam", err="changed")
        self.cli("draft", "signoff", d, "--revision", "2", "--reviewer", "Sam")
        self.assertEqual(self.cli("draft", "publish", d)["state"], "published")
        self.assertEqual(len(self.writes), 1)

    def test_inline_api_payload_receipt_and_edit_history(self):
        d = self.cli("draft", "new", PR, "--commit", SHA, "--body", "Findings")["id"]
        self.cli(
            "draft",
            "comment",
            "add",
            d,
            "--path",
            "src/code.py",
            "--line",
            "4",
            "--start-line",
            "2",
            "--side",
            "RIGHT",
            "--body",
            "First",
        )
        c = self.cli("draft", "comment", "list", d)[0]
        self.cli("draft", "comment", "edit", d, str(c["id"]), "--body", "Second", "--revision", "2")
        self.cli(
            "draft",
            "comment",
            "add",
            d,
            "--path",
            "../escape",
            "--line",
            "1",
            "--body",
            "bad",
            err="relative",
        )
        payload = self.cli("draft", "show", d, "--payload")["payload"]
        self.assertEqual(
            payload["comments"],
            [
                dict(
                    path="src/code.py",
                    line=4,
                    side="RIGHT",
                    start_line=2,
                    start_side="RIGHT",
                    body="Second",
                )
            ],
        )
        self.remote_inline = [
            dict(payload["comments"][0], original_commit_id=SHA, pull_request_review_id=91)
        ]
        self.assertEqual(self.cli("draft", "publish", d)["state"], "published")
        self.assertIn("Second", self.cli("draft", "diff", d, "2", "3", raw=True))
        other = self.cli("draft", "new", PR, "--commit", SHA, "--body", "Test")["id"]
        self.cli(
            "draft", "comment", "add", other, "--path", "f", "--line", "1", "--body", "different"
        )
        self.cli("draft", "publish", other, err="unconfirmed")
        self.cli("draft", "publish", other, err="unconfirmed")
        self.assertEqual(len(self.writes), 2)

    def test_approve_checks_and_verify(self):
        self.cli("draft", "new", ISSUE, "--approve", err="requires a PR")
        d = self.cli("draft", "new", PR, "--approve", "--commit", SHA)["id"]
        self.run_state = "failure"
        self.cli("draft", "publish", d, err="CI")
        self.assertFalse(self.writes)
        self.run_state = "success"
        self.assertEqual(self.cli("draft", "publish", d)["state"], "published")
        self.assertEqual(self.writes[0][2]["event"], "APPROVE")
        path = self.path.parent / "file.py"
        path.write_text("line\n")
        d = self.cli("draft", "new", ISSUE, "--body", "file.py:L1-L2 and /scratch/private")["id"]
        self.cli("draft", "verify", d, "--repo-dir", str(path.parent), err="out of bounds")
        self.cli("draft", "edit", d, "--body", "file.py:1")
        self.assertTrue(self.cli("draft", "verify", d, "--repo-dir", str(path.parent))["ok"])

    def test_events_and_self_echo_are_evidence_bound(self):
        self.seed()
        c = self.checkout("8", "one")
        d = self.cli("review", "draft", c, "--body", "Reviewed")["id"]
        self.cli("draft", "publish", d)
        self.cli("review", "finish", c)
        self.issue.update(comments=1, updated_at=T2)
        self.timeline = [
            dict(event="commented", html_url=ISSUE + "#issuecomment-90", updated_at=T2)
        ]
        self.cli("review", "observe", REPO)
        item = self.cli("review", "show", REPO, "8")
        self.assertEqual(
            (item["status"], item["generation"], item["queued"]), ("Response Sent", 1, False)
        )
        events = [
            json.loads(line) for line in self.cli("review", "events", REPO, raw=True).splitlines()
        ]
        self.assertEqual(events[-1]["kind"], "self_receipt")
        self.assertFalse(events[-1]["actionable"])
        self.issue.update(comments=2, updated_at="2026-10-01T12:00:13Z")
        self.cli("review", "observe", REPO)
        event = self.cli(
            "review", "events", REPO, "--since-seq", str(events[-1]["seq"]), "--actionable"
        )
        self.assertEqual(event["kind"], "new_external_comment")
        self.cli("review", "observe", REPO, "--ci")
        self.run_state = "failure"
        self.cli("review", "observe", REPO, "--ci")
        self.assertIn("ci_status_changed", self.cli("review", "events", REPO, raw=True))

    def test_context_joins_index_and_is_bounded(self):
        self.seed()
        db = self.path.with_suffix(".index")
        records = self.path.with_suffix(".json")
        records.write_text(
            json.dumps(
                {
                    "schema": SCHEMA,
                    "repository": REPO,
                    "records": [
                        {
                            "id": "other",
                            "item": "9",
                            "component": "summary",
                            "title": "Fix cache lookup",
                            "text": "cache lookup regression",
                            "uri": BASE + "/issues/9",
                            "source_revision": "fixture",
                        }
                    ],
                }
            )
        )
        self.cli("index", str(records), "--db", str(db))
        args = ("review", "context", REPO, "8", "--index", str(db), "--bytes", "4000")
        out = self.cli(*args, raw=True)
        self.assertLessEqual(len(out.encode()), 4000)
        self.assertIn(BASE + "/issues/9", out)
        self.assertIn("Before", out)
        self.assertEqual(out, canonical(json.loads(out)) + "\n")
        self.cli("review", "context", REPO, "8", "--bytes", "8", err="too small")
        records.write_text(records.read_text().replace(REPO, "example/other"))
        foreign = self.path.with_suffix(".other")
        self.cli("index", str(records), "--db", str(foreign))
        self.cli(
            "review", "context", REPO, "8", "--index", str(foreign), err="different repository"
        )
        self.assertEqual(
            self.cli("review", "link", REPO, "8", "https://github.com/other/repo/issues/3")[0][
                "related"
            ],
            "https://github.com/other/repo/issues/3",
        )

    def test_structured_writes_and_merge_gate(self):
        path = self.path.with_suffix(".json")

        def action(target, spec, *args):
            path.write_text(json.dumps(spec))
            return self.cli("draft", "action", target, "--spec", str(path), *args)["id"]

        d = action(
            ISSUE,
            {"kind": "issue_edit", "expected_body_sha256": draft_actions.body_hash("Before")},
            "--body",
            "After",
        )
        self.issue["body"] = "revised"
        self.cli("draft", "publish", d, err="expected base")
        self.issue["body"] = "Before"
        self.assertEqual(self.cli("draft", "publish", d)["receipt"], ISSUE)
        d = action(
            ISSUE, {"kind": "metadata", "expected": {"state": "open"}, "set": {"state": "closed"}}
        )
        self.assertEqual(self.cli("draft", "show", d, "--payload")["method"], "PATCH")
        self.cli("draft", "publish", d)
        d = action(PR, {"kind": "merge", "method": "squash"}, "--commit", SHA, "--author", "one")
        self.cli("draft", "publish", d, err="distinct")
        self.cli("draft", "signoff", d, "--revision", "1", "--reviewer", "two")
        self.run_state = "failure"
        self.cli("draft", "publish", d, err="CI")
        self.run_state = "success"
        receipt = self.cli("draft", "publish", d)["receipt_evidence"]
        self.assertEqual(receipt["merge_sha"], "b" * 40)
        self.assertEqual(
            self.writes[-1],
            ("PUT", "/repos/example/sirius/pulls/5/merge", {"sha": SHA, "merge_method": "squash"}),
        )

    def test_existing_v2_store_imports_only_known_revision(self):
        with sqlite3.connect(self.path) as db:
            db.execute(f"PRAGMA application_id={APPLICATION_ID}")
            db.execute("""CREATE TABLE drafts(id TEXT PRIMARY KEY,target TEXT,title TEXT,body TEXT,
                revision INTEGER,commit_sha TEXT,sent_sha TEXT,state TEXT,receipt TEXT,updated_at TEXT)""")
            migrate(db)
            db.execute(
                "INSERT INTO drafts VALUES('legacy',?,NULL,'text',7,?,NULL,'draft',NULL,'old',NULL,1)",
                (PR, SHA),
            )
        d = self.cli("draft", "show", "legacy")
        self.assertEqual((d["revision"], d["review_event"]), (7, "request_changes"))
        hist = self.cli("draft", "history", "legacy")["revisions"]
        self.assertEqual(len(hist), 1)
        self.assertIsNone(hist[0]["author"])

    def test_left_side_rename_uses_merge_base_and_original_path(self):
        from reposition import draft_checks

        old_path, new_path = "old/rules.py", "new/rules.py"
        old_tip, ancestor = "b" * 40, "c" * 40
        self.pr["base"] = {"sha": old_tip}
        d = self.cli("draft", "new", PR, "--commit", SHA, "--body", "Review")["id"]
        self.cli(
            "draft",
            "comment",
            "add",
            d,
            "--path",
            new_path,
            "--side",
            "LEFT",
            "--line",
            "3",
            "--body",
            "See removed line",
        )

        def remote(token, method, path, data=None):
            if "/compare/" in path:
                self.assertIn(old_tip + "..." + SHA, path)
                return {
                    "merge_base_commit": {"sha": ancestor},
                    "files": [
                        {"filename": new_path, "previous_filename": old_path, "status": "renamed"}
                    ],
                }
            return self.remote(token, method, path, data)

        self.request.side_effect = remote
        with patch.object(draft_checks, "capture_lines") as read:
            self.assertTrue(self.cli("draft", "verify", d, "--live")["ok"])
            selection = read.call_args.args[2]
            self.assertEqual(
                (selection.commit, selection.path, selection.first), (ancestor, old_path, 3)
            )
        self.assertFalse(self.writes)

    def test_metadata_only_and_ambiguous_change_have_different_queue_effects(self):
        self.seed()
        c = self.checkout("8", "one")
        self.cli("review", "finish", c)
        self.issue.update(labels=[{"name": "reviewed"}], updated_at=T2)
        self.timeline = [{"event": "labeled", "created_at": T2}]
        self.cli("review", "observe", REPO)
        self.assertFalse(self.cli("review", "show", REPO, "8")["queued"])
        later = "2026-10-01T12:00:20Z"
        self.issue.update(labels=[], updated_at=later)

        def pages(path, token):
            if "/timeline?" in path:
                raise gh.Rejected("access denied")
            return self.pages(path, token)

        self.list_page.side_effect = pages
        self.cli("review", "observe", REPO)
        self.assertTrue(self.cli("review", "show", REPO, "8")["queued"])

    def test_changed_policy_during_preflight_cancels_write(self):
        d = self.cli("draft", "new", ISSUE, "--body", "Reviewed")["id"]
        self.assertTrue(self.cli("draft", "show", d, "--payload")["publishable"])

        def remote(token, method, path, data=None):
            if method == "GET":
                self.policy({"issue_comment": {"min_signoffs": 2}})
            return self.remote(token, method, path, data)

        self.request.side_effect = remote
        self.cli("draft", "publish", d, err="policy changed")
        self.assertFalse(self.writes)
        self.assertEqual(self.cli("draft", "show", d)["state"], "draft")

    def test_readback_failure_preserves_unconfirmed_and_recovers(self):
        d = self.cli("draft", "new", PR, "--commit", SHA, "--body", "Review")["id"]
        self.cli(
            "draft", "comment", "add", d, "--path", "code.py", "--line", "4", "--body", "Retest"
        )
        payload = self.cli("draft", "show", d, "--payload")["payload"]
        self.list_page.side_effect = gh.Rejected("receipt read denied")
        self.cli("draft", "publish", d, err="unconfirmed")
        self.cli("draft", "publish", d, err="unconfirmed")
        self.assertEqual(len(self.writes), 1)
        self.list_page.side_effect = self.pages
        self.remote_inline = [
            dict(
                payload["comments"][0],
                line=None,
                original_line=4,
                start_side="RIGHT",
                pull_request_review_id=91,
                original_commit_id=SHA,
            )
        ]
        receipt = dict(
            id=91,
            html_url=PR + "#pullrequestreview-91",
            body=payload["body"],
            commit_id=SHA,
            state="COMMENTED",
            submitted_at=T2,
        )
        self.request.side_effect = [receipt]
        recovered = self.cli("draft", "recover", d, "--url", receipt["html_url"])
        self.assertEqual(recovered["receipt_evidence"]["basis"], "read_back")
        self.assertEqual(recovered["state"], "published")

    def test_same_kind_action_edits_and_inherited_review_policy(self):
        spec_file = self.path.with_suffix(".json")
        spec_file.write_text(
            json.dumps(
                {"kind": "metadata", "set": {"labels": ["reviewed"]}, "expected": {"labels": []}}
            )
        )
        d = self.cli("draft", "action", ISSUE, "--spec", str(spec_file))["id"]
        spec_file.write_text(
            json.dumps(
                {"kind": "metadata", "set": {"milestone": 2}, "expected": {"milestone": None}}
            )
        )
        self.cli("draft", "edit", d, "--spec", str(spec_file), "--revision", "1")
        self.assertEqual(self.cli("draft", "show", d, "--payload")["payload"], {"milestone": 2})
        self.cli("draft", "edit", d, "--body", "ignored", err="no prose body")
        self.policy(
            {"pr_review": {"min_signoffs": 1}, "pr_review.approve": {"required_checks": ["tests"]}}
        )
        review = self.cli("draft", "new", PR, "--approve", "--commit", SHA)["id"]
        self.cli("draft", "publish", review, err="distinct")
        self.assertFalse(self.writes)

    def test_context_resolves_immutable_cache_in_its_own_repository(self):
        from reposition._demo_cache import make_cache

        root = self.path.parent / "cache"
        manifest, _ = make_cache(root)
        snap = manifest["snapshot_id"]
        self.cli("cache-index", "--cache", str(root), "--snapshot", snap)
        self.seed()
        self.cli(
            "review",
            "context",
            REPO,
            "8",
            "--cache",
            str(root),
            "--snapshot",
            snap,
            err="different repository",
        )
        fixture_repo = "example/triage"
        self.issue.update(
            html_url="https://github.com/example/triage/issues/8", title="terminal suspend"
        )
        self.pr.update(html_url="https://github.com/example/triage/pull/5")
        self.cli("review", "observe", fixture_repo, "--since", "2026-10-01T00:00:00Z")
        result = self.cli(
            "review", "context", fixture_repo, "8", "--cache", str(root), "--snapshot", snap
        )
        self.assertEqual(result["coverage"]["cache"]["scope"]["snapshot_id"], snap)
        fragments = [f for f in result["evidence"] if f.get("unit_id")]
        self.assertTrue(fragments)
        self.assertTrue(all(f["snapshot"] == snap and f["sha256"] for f in fragments))

    def test_finished_handoff_supersedes_older_completion(self):
        self.seed()
        first = self.checkout("8", "one")
        d = self.cli("review", "draft", first, "--body", "Response")["id"]
        self.cli("review", "finish", first)
        later = self.checkout("8", "two")
        self.cli("review", "finish", later, "--handoff")
        item = self.cli("review", "show", REPO, "8")
        self.assertEqual((item["queued"], item["review_count"]), (True, 1))
        self.assertFalse(self.cli("draft", "show", d, "--payload")["publishable"])
