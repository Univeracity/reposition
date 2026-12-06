"""Local review coordination. Each checkout covers one observed item generation."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict
from uuid import uuid4

from . import review_events
from .review_feed import repository


def migrate(db):
    """Version 1 already contains user-authored drafts. Upgrade in the caller's transaction."""
    db.execute("""CREATE TABLE review_feeds (
        repo TEXT PRIMARY KEY, floor TEXT NOT NULL, cursor TEXT NOT NULL, sequence INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE review_items (
        repo TEXT NOT NULL, number INTEGER NOT NULL, target TEXT NOT NULL UNIQUE,
        github_id INTEGER NOT NULL, title TEXT NOT NULL, remote_state TEXT NOT NULL,
        updated_at TEXT NOT NULL, fingerprint TEXT NOT NULL, head_sha TEXT, generation INTEGER NOT NULL DEFAULT 1,
        review_count INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, queued INTEGER NOT NULL,
        queued_since TEXT NOT NULL, PRIMARY KEY(repo,number))""")
    db.execute("""CREATE TABLE review_checkouts (
        id TEXT PRIMARY KEY, target TEXT NOT NULL REFERENCES review_items(target),
        generation INTEGER NOT NULL, observed_at TEXT NOT NULL, fingerprint TEXT NOT NULL, head_sha TEXT, reviewer TEXT NOT NULL, started_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'active',
        ended_at INTEGER, note TEXT, review_number INTEGER, last_action TEXT)""")
    db.execute("""CREATE UNIQUE INDEX review_one_checkout ON review_checkouts(target)
                  WHERE state='active'""")
    db.execute("CREATE INDEX review_history ON review_checkouts(target)")
    db.execute("CREATE INDEX review_queue ON review_items(repo,queued,queued_since,number)")
    db.execute("ALTER TABLE drafts ADD COLUMN checkout_id TEXT REFERENCES review_checkouts(id)")
    db.execute("ALTER TABLE drafts ADD COLUMN request_changes INTEGER NOT NULL DEFAULT 0")
    db.execute("CREATE INDEX draft_targets ON drafts(target)")
    db.execute("PRAGMA user_version=2")


class ReviewManager:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def checkpoint(self, repo):
        row = self.db.execute(
            "SELECT floor,cursor,sequence FROM review_feeds WHERE repo=?", (repo,)
        ).fetchone()
        return dict(row) if row else None

    def apply(
        self,
        repo,
        prior,
        floor,
        high,
        items,
        pages,
        *,
        echoes=(),
        metadata_only=(),
        ci_results=None,
    ):
        added = changed = 0
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.checkpoint(repo) != prior:
                raise ValueError("another observer advanced this repository; run observe again")
            for item in items:
                old = self.db.execute(
                    "SELECT * FROM review_items WHERE repo=? AND number=?", (repo, item.number)
                ).fetchone()
                closed = item.remote_state == "closed"
                fields = dict(
                    asdict(item), queued=int(not closed), status="Closed" if closed else "Queued"
                )
                fields["detail"] = json.dumps(item.detail)
                if not old:
                    self.db.execute(
                        """INSERT INTO review_items(repo,number,target,github_id,title,
                        remote_state,updated_at,fingerprint,head_sha,queued,status,queued_since,detail)
                        VALUES(:repo,:number,:target,:github_id,:title,:remote_state,:updated_at,
                               :fingerprint,:head_sha,:queued,:status,:updated_at,:detail)""",
                        fields,
                    )
                    review_events.emit(
                        self.db,
                        repo,
                        item.target,
                        1,
                        review_events.kinds(None, item)[0],
                        not closed,
                        {"updated_at": item.updated_at},
                    )
                    added += 1
                    continue
                if old["github_id"] != item.github_id or old["target"] != item.target:
                    raise ValueError("observed item conflicts with stored GitHub identity")
                if old["detail"] is None and old["fingerprint"] == item.fingerprint:
                    self.db.execute(
                        "UPDATE review_items SET detail=? WHERE target=?",
                        (fields["detail"], item.target),
                    )
                if old["updated_at"] > item.updated_at or old["fingerprint"] == item.fingerprint:
                    continue
                kinds = (
                    ["self_receipt"] if item.target in echoes else review_events.kinds(old, item)
                )
                if kinds == ["metadata_only"] and item.target not in metadata_only:
                    kinds = ["activity_updated"]
                quiet = kinds in (["self_receipt"], ["metadata_only"])
                fields["step"] = int(not quiet)
                if quiet:
                    fields.update(queued=old["queued"], status=old["status"])
                for kind in kinds:
                    review_events.emit(
                        self.db,
                        repo,
                        item.target,
                        old["generation"] + fields["step"],
                        kind,
                        not quiet and not closed,
                        {"updated_at": item.updated_at},
                    )
                self.db.execute(
                    """UPDATE review_items SET detail=:detail,title=:title, remote_state=:remote_state,
                    updated_at=:updated_at, fingerprint=:fingerprint, head_sha=:head_sha, generation=generation+:step,
                    queued_since=CASE WHEN queued THEN queued_since ELSE :updated_at END,
                    queued=:queued, status=:status WHERE target=:target""",
                    fields,
                )
                if closed:
                    self.db.execute(
                        """UPDATE review_checkouts SET state='closed', ended_at=?
                        WHERE target=? AND state='active'""",
                        (int(time.time()), item.target),
                    )
                changed += 1
            for target, report in (ci_results or {}).items():
                row = self.db.execute(
                    "SELECT * FROM review_items WHERE target=?", (target,)
                ).fetchone()
                if not row or row["head_sha"] != report["sha"] or row["remote_state"] != "open":
                    continue
                signature = json.dumps(report, sort_keys=True)
                if row["ci_signature"] and signature != row["ci_signature"]:
                    self.db.execute(
                        "UPDATE review_items SET queued=1,status='Queued',generation=generation+1 WHERE target=?",
                        (target,),
                    )
                    review_events.emit(
                        self.db,
                        repo,
                        target,
                        row["generation"] + 1,
                        "ci_status_changed",
                        True,
                        report,
                    )
                self.db.execute(
                    "UPDATE review_items SET ci_signature=? WHERE target=?", (signature, target)
                )
            self.db.execute(
                """INSERT INTO review_feeds VALUES(?,?,?,1) ON CONFLICT(repo) DO UPDATE
                SET cursor=excluded.cursor, sequence=sequence+1""",
                (repo, floor, high),
            )
        return {
            "repository": repo,
            "added": added,
            "updated": changed,
            "pages": pages,
            "cursor": high,
        }

    def _items(self, repo, *, all_items=False, number=None, first=False):
        now = int(time.time())
        conditions = ["i.repo=?"]
        params = [now, repository(repo)]
        if number is not None:
            conditions.append("i.number=?")
            params.append(number)
        elif not all_items:
            conditions.extend(["i.queued=1", "c.id IS NULL"])
        rows = self.db.execute(
            """SELECT i.repo,i.number,i.target,i.title,i.remote_state,i.updated_at,
            i.generation,i.head_sha,i.fingerprint,i.status,i.review_count,i.queued,c.reviewer AS checked_out_by,
            c.expires_at AS checkout_expires_at FROM review_items i LEFT JOIN review_checkouts c
            ON c.target=i.target AND c.state='active' AND c.expires_at>? WHERE """
            + " AND ".join(conditions)
            + " ORDER BY i.queued_since,i.number"
            + (" LIMIT 1" if first else ""),
            params,
        )
        return [dict(row, queued=bool(row["queued"])) for row in rows]

    def queue(self, repo, all_items=False):
        return self._items(repo, all_items=all_items)

    def show(self, repo, number):
        if not self.db.in_transaction:
            with self.db:
                self.db.execute("BEGIN")
                return self.show(repo, number)
        items = self._items(repo, number=number)
        if not items:
            raise ValueError("item has not been observed in this repository")
        item = items[0]
        history = self.db.execute(
            """SELECT * FROM review_checkouts WHERE target=? ORDER BY rowid""",
            (item["target"],),
        )
        item["reviews"] = [dict(row) for row in history]
        for review in item["reviews"]:
            if review["state"] == "active" and review["expires_at"] <= int(time.time()):
                review["state"] = "expired"
                review["ended_at"] = review["expires_at"]
        drafts = self.db.execute(
            """SELECT id,revision,state,checkout_id,review_event,commit_sha,updated_at,substr(body,1,160) AS preview,receipt
            FROM drafts WHERE target=? ORDER BY rowid""",
            (item["target"],),
        )
        item["drafts"] = [dict(row) for row in drafts]
        item["links"] = [
            dict(r)
            for r in self.db.execute(
                "SELECT related,note FROM review_links WHERE target=? ORDER BY related",
                (item["target"],),
            )
        ]
        return item

    def session(self, checkout):
        row = self.db.execute(
            """SELECT c.*, i.generation AS current_generation, i.remote_state, i.title, i.review_count, i.status, i.updated_at AS current_updated_at
            FROM review_checkouts c JOIN review_items i ON i.target=c.target WHERE c.id=?""",
            (checkout,),
        ).fetchone()
        if not row:
            raise ValueError("unknown checkout")
        return dict(row)

    def _active(self, checkout):
        session = self.session(checkout)
        if session["state"] != "active" or session["expires_at"] <= int(time.time()):
            raise ValueError("checkout is no longer active")
        return session

    @staticmethod
    def _current(session):
        if (
            session["remote_state"] == "closed"
            or session["generation"] != session["current_generation"]
        ):
            raise ValueError("item changed since checkout; check out the new generation")

    def attachable(self, checkout):
        session = self._active(checkout)
        self._current(session)
        return session

    def publishable(self, checkout, commit):
        if not checkout:
            return
        session = self.session(checkout)
        self._current(session)
        if commit != session["head_sha"]:
            raise ValueError("draft commit differs from the checked-out head")
        if session["state"] == "active":
            self._active(checkout)
        elif session["state"] != "completed":
            raise ValueError("reattach the draft to a current checkout before publishing")
        if self._superseded(session):
            raise ValueError("a newer review exists; reattach the draft to a current checkout")
        return session["current_updated_at"]

    def _superseded(self, session):
        return (
            self.db.execute(
                """SELECT 1 FROM review_checkouts WHERE target=? AND
            rowid > (SELECT rowid FROM review_checkouts WHERE id=?) AND
            (state IN ('completed','handoff') OR (state='active' AND expires_at>?))""",
                (session["target"], session["id"], int(time.time())),
            ).fetchone()
            is not None
        )

    def published(self, draft):
        if not draft["checkout_id"]:
            return
        session = self.session(draft["checkout_id"])
        action = {
            "approve": "Approved",
            "request_changes": "Changes Requested",
            "comment": "Response Sent",
        }[draft["review_event"]]
        if draft["action_spec"]:
            action = {
                "merge": "Merged",
                "issue_edit": "Issue Edited",
                "metadata": "Metadata Updated",
            }[json.loads(draft["action_spec"])["kind"]]
        self.db.execute(
            "UPDATE review_checkouts SET last_action=? WHERE id=?", (action, session["id"])
        )
        # A late receipt belongs to its original checkout. Never clear newer incoming work.
        if (
            session["generation"] == session["current_generation"]
            and session["remote_state"] == "open"
            and not self._superseded(session)
        ):
            self.db.execute(
                "UPDATE review_items SET status=? WHERE target=?", (action, session["target"])
            )

    @staticmethod
    def _expiry(minutes):
        if not 1 <= minutes <= 10080:
            raise ValueError("lease duration must be between 1 minute and 7 days")
        return int(time.time()) + 60 * minutes

    def checkout(self, repo, number, reviewer, minutes=60):
        if not reviewer.strip():
            raise ValueError("provide a reviewer name")
        expires = self._expiry(minutes)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            items = self._items(repo, number=number, first=True)
            if not items:
                raise ValueError("no available review item" if number is None else "unknown item")
            item = items[0]
            if item["checked_out_by"]:
                raise ValueError(f"already checked out by {item['checked_out_by']}")
            if item["remote_state"] == "closed":
                raise ValueError("item is closed on GitHub")
            now = int(time.time())
            self.db.execute(
                """UPDATE review_checkouts SET state='expired', ended_at=expires_at
                WHERE target=? AND state='active' AND expires_at<=?""",
                (item["target"], now),
            )
            self.db.execute(
                """UPDATE review_items SET queued=1,
                queued_since=CASE WHEN queued THEN queued_since ELSE strftime('%Y-%m-%dT%H:%M:%SZ','now') END
                WHERE target=?""",
                (item["target"],),
            )
            checkout = uuid4().hex
            self.db.execute(
                """INSERT INTO review_checkouts(id,target,generation,observed_at,fingerprint,head_sha,reviewer,started_at,expires_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    checkout,
                    item["target"],
                    item["generation"],
                    item["updated_at"],
                    item["fingerprint"],
                    item["head_sha"],
                    reviewer,
                    now,
                    expires,
                ),
            )
            return self.session(checkout)

    def renew(self, checkout, minutes):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._current(self._active(checkout))
            self.db.execute(
                "UPDATE review_checkouts SET expires_at=? WHERE id=?",
                (self._expiry(minutes), checkout),
            )
            return self.session(checkout)

    def end(self, checkout, *, complete, note=None, handoff=False):
        state = "handoff" if handoff else ("completed" if complete else "released")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            session = self.session(checkout)
            unattached = [
                row[0]
                for row in self.db.execute(
                    "SELECT id FROM drafts WHERE target=? AND state='draft' AND checkout_id IS NOT ? ORDER BY rowid",
                    (session["target"], checkout),
                )
            ]
            if session["state"] == state:
                return dict(session, unattached_drafts=unattached)
            self._active(checkout)
            number = None
            if handoff:
                self.db.execute(
                    """UPDATE review_items SET queued=1 WHERE target=? AND remote_state='open'""",
                    (session["target"],),
                )
                self.db.execute(
                    """INSERT OR IGNORE INTO draft_submissions SELECT id,revision FROM drafts
                    WHERE checkout_id=? AND state='draft'""",
                    (checkout,),
                )
            elif complete:
                current = session["generation"] == session["current_generation"]
                self.db.execute(
                    "UPDATE review_items SET review_count=review_count+1 WHERE target=?",
                    (session["target"],),
                )
                number = self.db.execute(
                    "SELECT review_count FROM review_items WHERE target=?", (session["target"],)
                ).fetchone()[0]
                if current:
                    self.db.execute(
                        "UPDATE review_items SET queued=0,status=? WHERE target=?",
                        (session["last_action"] or f"Reviewed ({number})", session["target"]),
                    )
            self.db.execute(
                """UPDATE review_checkouts SET state=?, ended_at=?, note=?, review_number=?
                WHERE id=?""",
                (state, int(time.time()), note, number, checkout),
            )
            return dict(self.session(checkout), unattached_drafts=unattached)
