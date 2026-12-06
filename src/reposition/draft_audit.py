"""Versioned draft content, attributed edits, inline anchors and local sign-offs."""

import difflib
import getpass
import json
import sqlite3
from pathlib import PurePosixPath


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def migrate(db):
    db.execute(
        "ALTER TABLE drafts ADD COLUMN review_event TEXT NOT NULL DEFAULT 'comment' CHECK(review_event IN ('comment','request_changes','approve'))"
    )
    db.execute("UPDATE drafts SET review_event='request_changes' WHERE request_changes=1")
    if sqlite3.sqlite_version_info >= (3, 35):
        db.execute("ALTER TABLE drafts DROP COLUMN request_changes")
    db.execute("ALTER TABLE drafts ADD COLUMN action_spec TEXT")
    db.execute("ALTER TABLE drafts ADD COLUMN receipt_at TEXT")
    db.execute("ALTER TABLE drafts ADD COLUMN receipt_evidence TEXT")
    db.execute("""CREATE TABLE review_links(target TEXT NOT NULL REFERENCES review_items(target),
        related TEXT NOT NULL, note TEXT, PRIMARY KEY(target,related))""")
    db.execute("ALTER TABLE drafts ADD COLUMN marker TEXT NOT NULL DEFAULT 'full'")
    db.execute("""CREATE TABLE draft_comments(id INTEGER PRIMARY KEY, draft_id TEXT NOT NULL
        REFERENCES drafts(id) ON DELETE CASCADE, content TEXT NOT NULL)""")
    db.execute("""CREATE TABLE draft_revisions(draft_id TEXT NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL, author TEXT, note TEXT, content TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(draft_id,revision))""")
    db.execute("""CREATE TABLE draft_signoffs(seq INTEGER PRIMARY KEY,draft_id TEXT NOT NULL,
        revision INTEGER NOT NULL, commit_sha TEXT, reviewer TEXT NOT NULL, verdict TEXT NOT NULL,
        note TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(draft_id,revision) REFERENCES draft_revisions(draft_id,revision) ON DELETE CASCADE)""")
    db.execute("""CREATE TABLE draft_submissions(draft_id TEXT NOT NULL,revision INTEGER NOT NULL,
        PRIMARY KEY(draft_id,revision), FOREIGN KEY(draft_id,revision) REFERENCES
        draft_revisions(draft_id,revision) ON DELETE CASCADE)""")
    db.execute("CREATE TABLE review_policies(repo TEXT PRIMARY KEY, rules TEXT NOT NULL)")
    db.execute("""CREATE TABLE review_events(seq INTEGER PRIMARY KEY,repo TEXT NOT NULL,target TEXT NOT NULL,
        generation INTEGER NOT NULL,kind TEXT NOT NULL,actionable INTEGER NOT NULL,details TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("CREATE INDEX review_event_cursor ON review_events(repo,seq)")
    db.execute("ALTER TABLE review_items ADD COLUMN detail TEXT")
    db.execute("ALTER TABLE review_items ADD COLUMN ci_signature TEXT")
    db.execute("""CREATE TABLE review_context_sources(target TEXT PRIMARY KEY,
        generation INTEGER NOT NULL, fragments TEXT NOT NULL, coverage TEXT NOT NULL)""")
    db.execute("""CREATE TABLE policy_overrides(draft_id TEXT NOT NULL,revision INTEGER NOT NULL,
        actor TEXT NOT NULL,reason TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    for row in db.execute("SELECT * FROM drafts"):
        snapshot(db, dict(row), None, "Imported current revision from the previous store schema")
    db.execute("PRAGMA user_version=3")


def comments(db, draft_id):
    return [
        dict(id=row["id"], **json.loads(row["content"]))
        for row in db.execute(
            "SELECT id,content FROM draft_comments WHERE draft_id=? ORDER BY id", (draft_id,)
        )
    ]


def snapshot(db, draft, author, note):
    content = {
        key: draft[key]
        for key in (
            "target",
            "title",
            "body",
            "commit_sha",
            "checkout_id",
            "review_event",
            "marker",
        )
    }
    content["comments"] = comments(db, draft["id"])
    content["action"] = json.loads(draft["action_spec"]) if draft["action_spec"] else None
    db.execute(
        """INSERT INTO draft_revisions(draft_id,revision,author,note,content)
        VALUES(?,?,?,?,?)""",
        (draft["id"], draft["revision"], author, note, encode(content)),
    )


def author_name(author):
    name = getpass.getuser() if author is None else author
    if not name.strip():
        raise ValueError("supply a nonempty author or reviewer name")
    return name.strip()


def history(db, draft_id):
    return [
        dict(dict(row), content=json.loads(row["content"]))
        for row in db.execute(
            "SELECT * FROM draft_revisions WHERE draft_id=? ORDER BY revision", (draft_id,)
        )
    ]


def diff(db, draft, start, end):
    end = draft["revision"] if end is None else end
    start = end - 1 if start is None else start

    def lines(rev):
        if rev == 0:
            return []
        row = db.execute(
            "SELECT content FROM draft_revisions WHERE draft_id=? AND revision=?",
            (draft["id"], rev),
        ).fetchone()
        if not row:
            raise ValueError(f"revision {rev} is unavailable")
        content = json.loads(row[0])
        body = content.pop("body")
        metadata = json.dumps(content, indent=2, sort_keys=True, ensure_ascii=False)
        return (metadata + "\n--- body ---\n").splitlines(True) + body.splitlines(True)

    if not 0 <= start < end:
        raise ValueError("require 0 <= FROM < TO")
    delta = difflib.unified_diff(lines(start), lines(end), f"revision-{start}", f"revision-{end}")
    return "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in delta
    )


def signoffs(db, draft):
    rows = db.execute(
        """SELECT reviewer,verdict,note,created_at FROM draft_signoffs
        WHERE draft_id=? AND revision=? AND commit_sha IS ? ORDER BY seq""",
        (draft["id"], draft["revision"], draft["commit_sha"]),
    )
    return {r["reviewer"].casefold(): dict(r) for r in rows}


def peer_findings(db, draft, votes, rule):
    author = db.execute(
        "SELECT author FROM draft_revisions WHERE draft_id=? AND revision=?",
        (draft["id"], draft["revision"]),
    ).fetchone()[0]
    eligible = {x.casefold() for x in rule.get("reviewers", [])}
    approvals = {
        name
        for name, v in votes.items()
        if v["verdict"] == "approve"
        and name != (author or "").casefold()
        and (not eligible or name in eligible)
    }
    reasons = []
    if rule["min_signoffs"] and author is None:
        reasons.append(
            "draft revision has no recorded author; make an attributed edit for peer review"
        )
    if any(v["verdict"] == "concerns" for v in votes.values()):
        reasons.append("unresolved concerns on this revision")
    if len(approvals) < rule["min_signoffs"]:
        reasons.append(f"requires {rule['min_signoffs']} distinct peer sign-offs")
    return reasons


def workflow(db, draft, rule):
    if draft["state"] != "draft":
        return draft["state"]
    votes = signoffs(db, draft)
    if votes:
        peers = dict(rule, min_signoffs=max(1, rule["min_signoffs"]))
        return "in_review" if peer_findings(db, draft, votes, peers) else "approved"
    submitted = db.execute(
        "SELECT 1 FROM draft_submissions WHERE draft_id=? AND revision=?",
        (draft["id"], draft["revision"]),
    ).fetchone()
    return "in_review" if submitted else "editing"


def validate_comment(data):
    path = data["path"]
    if (
        not isinstance(path, str)
        or not path
        or not path.isprintable()
        or "\\" in path
        or PurePosixPath(path).is_absolute()
        or any(p in ("", ".", "..") for p in path.split("/"))
    ):
        raise ValueError("inline anchor needs a repository-relative path")
    if type(data["line"]) is not int or data["line"] < 1 or data["side"] not in ("LEFT", "RIGHT"):
        raise ValueError("invalid inline line or side")
    start = data.get("start_line")
    if start is not None and (type(start) is not int or not 0 < start < data["line"]):
        raise ValueError("start line must precede the end line")
    if not isinstance(data["body"], str) or not data["body"].strip():
        raise ValueError("inline comment needs a body")
    return {
        k: v
        for k, v in data.items()
        if v is not None and k in ("path", "line", "side", "start_line", "body")
    }
