"""Private local GitHub drafts with explicit, individually receipted publication."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from . import _draft_github as github
from . import draft_actions as actions
from . import draft_audit as audit
from . import draft_checks as checks
from ._github import object_sha
from .reviews import ReviewManager, migrate

APPLICATION_ID = 0x52504452  # RPDR


def default_store() -> Path:
    if override := os.environ.get("REPOSITION_STORE"):
        return Path(override).expanduser()
    data = Path(os.environ.get("XDG_DATA_HOME", ""))
    return (
        data if data.is_absolute() else Path.home() / ".local/share"
    ) / "reposition/drafts.sqlite"


@contextmanager
def open_store(path: Path | None = None):
    path = (path or default_store()).absolute()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_RDONLY, 0o600))
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if db.execute("PRAGMA application_id").fetchone()[0] == 0:
            with db:
                db.execute("BEGIN IMMEDIATE")
                # Another process may have initialized this store while we waited.
                if db.execute("PRAGMA application_id").fetchone()[0] == 0:
                    if (
                        db.execute("PRAGMA user_version").fetchone()[0]
                        or db.execute("SELECT 1 FROM sqlite_master").fetchone()
                    ):
                        raise ValueError("unrecognized draft store or schema version")
                    db.execute("""CREATE TABLE drafts (
                    id TEXT PRIMARY KEY, target TEXT NOT NULL, title TEXT, body TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1, commit_sha TEXT, sent_sha TEXT,
                    state TEXT NOT NULL DEFAULT 'draft'
                        CHECK(state IN ('draft','unconfirmed','published')),
                    receipt TEXT, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )""")
                    db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                    db.execute("PRAGMA user_version=1")
        app = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if (app, version) == (APPLICATION_ID, 1):
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone()[0] == 1:
                    migrate(db)
            version = db.execute("PRAGMA user_version").fetchone()[0]
        if (app, version) == (APPLICATION_ID, 2):
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone()[0] == 2:
                    audit.migrate(db)
            version = db.execute("PRAGMA user_version").fetchone()[0]
        if (app, version) != (APPLICATION_ID, 3):
            raise ValueError("unrecognized draft store or schema version")
        yield DraftStore(db)


class DraftStore:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.reviews = ReviewManager(db)

    def get(self, draft_id: str, revision: int | None = None) -> dict:
        if not self.db.in_transaction:
            with self.db:
                self.db.execute("BEGIN")
                return self.get(draft_id, revision)
        row = self.db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if not row:
            raise ValueError(f"unknown draft {draft_id}")
        draft = dict(row)
        if revision is not None and revision != draft["revision"]:
            raise ValueError(f"draft has changed (current revision {draft['revision']})")
        if draft["receipt_evidence"]:
            draft["receipt_evidence"] = json.loads(draft["receipt_evidence"])
        draft["comments"] = audit.comments(self.db, draft_id)
        draft["request_changes"] = draft["review_event"] == "request_changes"
        draft["review_state"] = audit.workflow(self.db, draft, checks.rule_for(self.db, draft))
        return draft

    def list(self, target: str | None = None) -> list[dict]:
        url = github.Target.parse(target).url if target else None
        return [
            dict(row)
            for row in self.db.execute(
                """SELECT id, target, title, revision, state, receipt, checkout_id, commit_sha, review_event, updated_at FROM drafts
               WHERE (? IS NULL OR target=?) ORDER BY updated_at DESC, rowid DESC""",
                (url, url),
            )
        ]

    @staticmethod
    def _validate(target, title, commit):
        if title is not None and target.kind != "issue":
            raise ValueError("--title is for new issues")
        if commit is not None:
            if target.kind != "review":
                raise ValueError("--commit is for PR reviews")
            object_sha(commit)

    def create(
        self,
        url: str | None,
        title: str | None,
        body: str,
        commit: str | None,
        *,
        checkout=None,
        request_changes=False,
        review_event=None,
        author=None,
        note=None,
        marker="full",
        action=None,
    ) -> dict:
        draft_id = uuid4().hex
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if checkout:
                session = self.reviews.attachable(checkout)
                expected = session["target"]
                if commit and commit != session["head_sha"]:
                    raise ValueError("commit differs from the checked-out head")
                commit = session["head_sha"]
                if url is not None and github.Target.parse(url).url != expected:
                    raise ValueError("checkout belongs to a different item")
                url = expected
            if url is None:
                raise ValueError("supply a draft destination or a review checkout")
            target = github.Target.parse(url)
            self._validate(target, title, commit)
            event = review_event or ("request_changes" if request_changes else "comment")
            self._validate_event(target, event, action)
            if action is not None:
                actions.validate(target, action, commit)
            if marker not in ("full", "compact"):
                raise ValueError("unsupported recovery marker")
            self.db.execute(
                """INSERT INTO drafts(id,target,title,body,commit_sha,checkout_id,review_event,marker,action_spec)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    draft_id,
                    target.url,
                    title,
                    body,
                    commit,
                    checkout,
                    event,
                    marker,
                    audit.encode(action) if action is not None else None,
                ),
            )
            return self._snapshot(
                draft_id, author or (session["reviewer"] if checkout else None), note
            )

    def _snapshot(self, draft_id, author, note):
        draft = self.get(draft_id)
        audit.snapshot(self.db, draft, audit.author_name(author), note)
        return draft

    @staticmethod
    def _validate_event(target, event, action):
        if event not in ("comment", "request_changes", "approve"):
            raise ValueError("invalid review event")
        if event == "request_changes" and target.kind == "issue":
            raise ValueError("changes can only be requested on an existing issue or PR")
        if event == "approve" and target.kind != "review":
            raise ValueError("approval requires a PR")
        if action is not None and event != "comment":
            raise ValueError("structured actions cannot carry a review event")

    def _binding(self, draft, checkout, commit):
        if not checkout:
            return draft["checkout_id"], commit
        session = self.reviews.attachable(checkout)
        if session["target"] != draft["target"]:
            raise ValueError("draft belongs to a different item")
        if commit and commit != session["head_sha"]:
            raise ValueError(
                "verify the new PR head and update the draft with --commit before attaching"
            )
        return checkout, session["head_sha"]

    def attach(self, checkout, draft_id):
        return self.edit(draft_id, checkout=checkout)

    def edit(
        self,
        draft_id,
        revision=None,
        title=None,
        body=None,
        commit=None,
        *,
        request_changes=None,
        review_event=None,
        checkout=None,
        author=None,
        note=None,
        action=None,
    ):
        if all(
            v is None
            for v in (title, body, commit, request_changes, review_event, checkout, action)
        ):
            raise ValueError(
                "provide content, a review event, an action specification or a checkout to edit"
            )
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            draft = self.get(draft_id, revision)
            self._require(draft, "draft")
            target = github.Target.parse(draft["target"])
            self._validate(target, title, commit)
            binding, sha = self._binding(
                draft, checkout, commit if commit is not None else draft["commit_sha"]
            )
            event = review_event or draft["review_event"]
            if request_changes is not None:
                event = "request_changes" if request_changes else "comment"
            self._validate_event(target, event, draft["action_spec"])
            spec = json.loads(draft["action_spec"]) if draft["action_spec"] else None
            if action is not None:
                if not spec or spec["kind"] != action.get("kind"):
                    raise ValueError("an edit must keep the same action kind")
                actions.validate(target, action, sha)
                spec = action
            if spec and spec["kind"] != "issue_edit" and body is not None:
                raise ValueError(
                    "this structured action has no prose body; use a companion response"
                )
            if (
                checkout == draft["checkout_id"]
                and checkout
                and all(
                    v is None for v in (title, body, commit, request_changes, review_event, action)
                )
            ):
                return draft
            self.db.execute(
                """UPDATE drafts SET checkout_id=?,title=COALESCE(?,title),body=COALESCE(?,body),
                commit_sha=?,review_event=?,action_spec=?,revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (binding, title, body, sha, event, audit.encode(spec) if spec else None, draft_id),
            )
            saved = self._snapshot(
                draft_id,
                author or (self.reviews.session(checkout)["reviewer"] if checkout else None),
                note,
            )
            active = self.db.execute(
                """SELECT id FROM review_checkouts WHERE target=? AND state='active'
                AND expires_at>CAST(strftime('%s','now') AS INTEGER)""",
                (target.url,),
            ).fetchone()
            if active and active["id"] != binding:
                saved["warnings"] = [
                    f"edited outside the current checkout; use review attach {active['id']} {draft_id} before finishing"
                ]
            return saved

    def comment(
        self,
        draft_id,
        operation,
        comment_id=None,
        *,
        revision=None,
        author=None,
        note=None,
        **changes,
    ):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            draft = self.get(draft_id, revision)
            self._require(draft, "draft")
            if github.Target.parse(draft["target"]).kind != "review" or draft["action_spec"]:
                raise ValueError("inline comments require a PR review")
            existing = {c["id"]: c for c in draft["comments"]}
            if operation != "add" and comment_id not in existing:
                raise ValueError("unknown inline comment on this draft")
            if operation == "remove":
                self.db.execute("DELETE FROM draft_comments WHERE id=?", (comment_id,))
            else:
                data = dict(existing.get(comment_id, {}))
                data.update({k: v for k, v in changes.items() if v is not None})
                value = audit.encode(audit.validate_comment(data))
                if operation == "add":
                    self.db.execute(
                        "INSERT INTO draft_comments(draft_id,content) VALUES(?,?)",
                        (draft_id, value),
                    )
                else:
                    self.db.execute(
                        "UPDATE draft_comments SET content=? WHERE id=?", (value, comment_id)
                    )
            self.db.execute(
                "UPDATE drafts SET revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (draft_id,),
            )
            return self._snapshot(draft_id, author, note)

    def signoff(self, draft_id, revision, reviewer, verdict, note):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            draft = self.get(draft_id, revision)
            self._require(draft, "draft")
            if verdict not in ("approve", "concerns"):
                raise ValueError("invalid sign-off verdict")
            self.db.execute(
                """INSERT INTO draft_signoffs(draft_id,revision,commit_sha,reviewer,verdict,note)
                VALUES(?,?,?,?,?,?)""",
                (
                    draft_id,
                    revision,
                    draft["commit_sha"],
                    audit.author_name(reviewer),
                    verdict,
                    note,
                ),
            )
            return self.get(draft_id)

    def preview(self, draft):
        target = github.Target.parse(draft["target"])
        rule = checks.rule_for(self.db, draft)
        reasons = checks.gate(self.db, draft, rule)
        try:
            self._require(draft, "draft")
            self.reviews.publishable(draft["checkout_id"], draft["commit_sha"])
        except ValueError as exc:
            reasons.append(str(exc))
        method, path, payload = "POST", target.post_path, None
        try:
            method, path, payload = mutation(draft)
        except ValueError as exc:
            reasons.append(str(exc))
        return {
            "method": method,
            "path": path,
            "payload": payload,
            "publishable": not reasons,
            "blocking_reasons": reasons,
            "scope": "local preflight",
            "policy": rule,
        }

    @staticmethod
    def _require(draft, state):
        if draft["state"] != state:
            hint = (
                "; inspect GitHub and use draft recover" if draft["state"] == "unconfirmed" else ""
            )
            raise ValueError(f"draft is {draft['state']}{hint}")

    def discard(self, draft_id, revision=None) -> dict:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._require(self.get(draft_id, revision), "draft")
            self.db.execute("DELETE FROM drafts WHERE id=?", (draft_id,))
        return {"id": draft_id, "state": "discarded"}

    def _record(self, draft_id, state, sha=None, receipt=None):
        self.db.execute(
            """UPDATE drafts SET state=?, sent_sha=?, receipt=?,
            updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (state, sha, receipt, draft_id),
        )

        if state == "published":
            self.reviews.published(self.get(draft_id))

    def _receipt(self, draft_id, result, basis):
        stamp = result.get("submitted_at") or result.get("updated_at") or result.get("created_at")
        evidence = {"basis": basis, "id": result.get("id"), "github_time": stamp}
        if result.get("merged") is True:
            evidence["merge_sha"] = result.get("sha") or result.get("merge_commit_sha")
        self.db.execute(
            "UPDATE drafts SET receipt_at=?,receipt_evidence=? WHERE id=?",
            (stamp, audit.encode(evidence), draft_id),
        )

    def publish(self, draft_id, revision=None, *, override=None, root=None) -> dict:
        draft = self.get(draft_id, revision)
        if draft["state"] == "published":
            return draft
        self._require(draft, "draft")
        target = github.Target.parse(draft["target"])
        observed_at = self.reviews.publishable(draft["checkout_id"], draft["commit_sha"])
        method, path, payload = mutation(draft)
        rule = checks.rule_for(self.db, draft)

        def enforce():
            if checks.rule_for(self.db, draft) != rule:
                raise ValueError("publication policy changed; inspect the draft again")
            if override and not rule.get("allow_override"):
                raise ValueError("repository policy does not allow a human override")
            reasons = checks.gate(self.db, draft, rule, override_peers=bool(override))
            if reasons:
                raise ValueError("; ".join(reasons))

        enforce()
        token = github.credential()
        spec = json.loads(draft["action_spec"]) if draft["action_spec"] else None
        if spec:
            sha = actions.prepare(token, target, spec, draft, observed_at)
        else:
            sha = target.prepare(token, draft["commit_sha"], observed_at=observed_at)
        if rule.get("require_verify") or rule.get("require_ci") or rule.get("required_checks"):
            result = checks.verify(
                draft, rule, token=token, live=True, root=root, head_checked=True
            )
            if not result["ok"]:
                raise ValueError("; ".join(result["findings"]))
        if sha and not spec:
            payload["commit_id"] = sha
        # Commit intent before a POST can leave the process. A crash at any later
        # point makes another invocation stop for reconciliation.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._require(self.get(draft_id, draft["revision"]), "draft")
            if self.reviews.publishable(draft["checkout_id"], draft["commit_sha"]) != observed_at:
                raise ValueError("observation changed during preflight; inspect the item again")
            enforce()
            if override:
                self.db.execute(
                    "INSERT INTO policy_overrides(draft_id,revision,actor,reason) VALUES(?,?,?,?)",
                    (draft_id, draft["revision"], audit.author_name(None), override),
                )
            self._record(draft_id, "unconfirmed", sha)
        try:
            with self.db:
                # Serialize recovery with the one in-flight POST. A recovery in
                # the gap between transactions changes state or revision.
                self.db.execute("BEGIN IMMEDIATE")
                self._require(self.get(draft_id, draft["revision"]), "unconfirmed")
                try:
                    enforce()
                    if (
                        self.reviews.publishable(draft["checkout_id"], draft["commit_sha"])
                        != observed_at
                    ):
                        raise ValueError(
                            "observation changed before publication; inspect the item again"
                        )
                except ValueError as exc:
                    raise github.Rejected(str(exc)) from exc
                result = github.request(token, method, path, payload)
                try:
                    url = (
                        actions.receipt(target, spec, draft, result)
                        if spec
                        else target.verify_review(token, result, payload)
                    )
                except github.Rejected as exc:
                    raise ValueError(
                        "GitHub accepted the write but receipt verification failed"
                    ) from exc
                self._receipt(draft_id, result, "write_response")
                self._record(draft_id, "published", sha, url)
        except github.Rejected:
            # A definite refusal is safe to retry. Do not reset a newer attempt.
            with self.db:
                self.db.execute(
                    """UPDATE drafts SET state='draft', sent_sha=NULL
                    WHERE id=? AND revision=? AND state='unconfirmed'""",
                    (draft_id, draft["revision"]),
                )
            raise
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise ValueError(
                f"publication unconfirmed; inspect GitHub and use draft recover: {exc}"
            ) from exc
        return self.get(draft_id)

    def recover(self, draft_id, url=None, unpublished=False) -> dict:
        if bool(url) == bool(unpublished):
            raise ValueError("provide a receipt URL or confirm the draft was not published")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            draft = self.get(draft_id)
            self._require(draft, "unconfirmed")
            if unpublished:
                self.db.execute(
                    """UPDATE drafts SET state='draft', sent_sha=NULL,
                    revision=revision+1, updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (draft_id,),
                )
            else:
                target = github.Target.parse(draft["target"])
                token = github.credential()
                if draft["action_spec"]:
                    spec = json.loads(draft["action_spec"])
                    if url.lower() != target.url:
                        raise ValueError("expected the original item URL")
                    result = actions.current(token, target, spec)
                    receipt = actions.receipt(target, spec, draft, result, recover=True)
                else:
                    path = target.receipt_path(url)
                    result = github.request(token, "GET", path)
                    receipt = target.verify_review(token, result, publication(draft))
                self._receipt(draft_id, result, "read_back")
                if receipt.lower() != url.lower():
                    raise ValueError("GitHub returned a different receipt URL")
                self._record(draft_id, "published", draft["sent_sha"], receipt)
            if unpublished:
                return self._snapshot(draft_id, None, "Confirmed unpublished and reopened")
            return self.get(draft_id)


def mutation(draft):
    target = github.Target.parse(draft["target"])
    if draft["action_spec"]:
        return actions.mutation(target, json.loads(draft["action_spec"]), draft)
    return "POST", target.post_path, publication(draft)


def publication(draft: dict) -> dict:
    kind = github.Target.parse(draft["target"]).kind
    body = draft["body"]
    marker = f"<!-- reposition-draft:{draft['id']}:{draft['revision']} -->"
    if draft["marker"] == "compact":
        marker = f"<!--rp:{draft['id']}:{draft['revision']}-->"
    payload = {"body": f"{body}\n\n{marker}" if body else marker}
    if kind == "issue":
        if not (draft["title"] or "").strip():
            raise ValueError("a new issue needs a title before publication")
        payload["title"] = draft["title"]
    elif not body.strip() and not draft["comments"] and draft["review_event"] != "approve":
        raise ValueError("supply a review or comment body before publication")
    if kind == "review":
        payload["event"] = draft["review_event"].upper()
        if draft["comments"]:
            if not draft["commit_sha"]:
                raise ValueError("inline comments require a pinned PR head")
            payload["comments"] = [
                {k: v for k, v in c.items() if k != "id"} for c in draft["comments"]
            ]
            for comment in payload["comments"]:
                if "start_line" in comment:
                    comment["start_side"] = comment["side"]
        if sha := draft["sent_sha"] or draft["commit_sha"]:
            payload["commit_id"] = sha
    return payload
