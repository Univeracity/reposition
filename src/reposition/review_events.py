"""Classify observed changes and recognize positively matched publication echoes."""

import json

from . import _draft_github as github


def kinds(previous, item):
    if previous is None:
        return ["closed" if item.remote_state == "closed" else "opened"]
    old = json.loads(previous["detail"] or "{}")
    new = item.detail
    changes = []
    if previous["remote_state"] != item.remote_state:
        changes.append("closed" if item.remote_state == "closed" else "reopened")
    if previous["head_sha"] != item.head_sha:
        changes.append("pr_head_pushed")
    if old.get("draft") is True and new["draft"] is False:
        changes.append("pr_ready_for_review")
    if (
        old.get("comments") is not None
        and new["comments"] is not None
        and new["comments"] > old["comments"]
    ):
        changes.append("new_external_comment")
    if (
        old
        and any(old.get(k) != new[k] for k in ("body", "title", "base", "draft"))
        and not changes
    ):
        changes.append("content_updated")
    if (
        old
        and not changes
        and new["comments"] is not None
        and old.get("comments") == new["comments"]
        and old.get("metadata") != new["metadata"]
    ):
        changes.append("metadata_only")
    return changes or ["activity_updated"]


def own_echo(db, old, item, token):
    if not old or not old["detail"] or old["updated_at"] >= item.updated_at:
        return False
    prev = json.loads(old["detail"])
    if prev.get("head_sha") != item.head_sha or any(
        prev.get(k) != v for k, v in item.detail.items() if k != "comments"
    ):
        return False
    rows = db.execute(
        """SELECT receipt,receipt_at FROM drafts WHERE target=? AND state='published'
        AND action_spec IS NULL AND receipt_at>? AND receipt_at<=?""",
        (item.target, old["updated_at"], item.updated_at),
    )
    receipts = {r["receipt"].lower(): r["receipt_at"] for r in rows}
    if item.updated_at not in receipts.values():
        return False
    added_comments = sum("#issuecomment-" in url for url in receipts)
    if (
        item.detail["comments"] is None
        or prev.get("comments") is None
        or item.detail["comments"] - prev["comments"] != added_comments
    ):
        return False
    events = timeline_window(old, item, token)
    if not events:
        return False
    seen = set()
    for stamp, event in events:
        link = str(event.get("html_url", "")).lower()
        if event.get("event") not in ("reviewed", "commented") or receipts.get(link) != stamp:
            return False
        seen.add(link)
    return seen == set(receipts)


def timeline_window(old, item, token):
    events = []
    for page in range(1, 6):
        try:
            batch, more = github.list_page(
                f"/repos/{item.repo}/issues/{item.number}/timeline?per_page=100&page={page}", token
            )
        except (OSError, ValueError):
            return None
        for event in batch:
            if not isinstance(event, dict):
                return None
            stamp = event.get("updated_at") or event.get("submitted_at") or event.get("created_at")
            if not isinstance(stamp, str) or stamp > item.updated_at:
                return None
            if stamp > old["updated_at"]:
                events.append((stamp, event))
        if not more:
            return events
    return None


def only_metadata(old, item, token):
    events = timeline_window(old, item, token)
    return (
        bool(events)
        and max(stamp for stamp, _ in events) == item.updated_at
        and all(
            event.get("event")
            in ("labeled", "unlabeled", "assigned", "unassigned", "milestoned", "demilestoned")
            for _, event in events
        )
    )


def emit(db, repo, target, generation, kind, actionable, details):
    db.execute(
        """INSERT INTO review_events(repo,target,generation,kind,actionable,details)
        VALUES(?,?,?,?,?,?)""",
        (repo, target, generation, kind, int(actionable), json.dumps(details)),
    )


def read(db, repo, after, limit, actionable):
    if after < 0 or not 1 <= limit <= 1000:
        raise ValueError("invalid sequence or event limit")
    rows = db.execute(
        """SELECT * FROM review_events WHERE repo=? AND seq>? AND
        (NOT ? OR actionable=1) ORDER BY seq LIMIT ?""",
        (repo, after, actionable, limit),
    )
    return [
        dict(dict(r), details=json.loads(r["details"]), actionable=bool(r["actionable"]))
        for r in rows
    ]
