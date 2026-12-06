"""Incremental GitHub repository issue/PR observations for the local review queue."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from . import _draft_github as github
from . import review_events
from ._github import object_sha


def repository(value: str) -> str:
    return github.Target.parse(f"https://github.com/{value}/issues/new").repo


def timestamp(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError) as exc:
        raise ValueError("expected a UTC timestamp in YYYY-MM-DDTHH:MM:SSZ form") from exc


def utc_text(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Observation:
    repo: str
    number: int
    target: str
    github_id: int
    title: str
    remote_state: str
    updated_at: str
    fingerprint: str
    head_sha: str | None
    detail: dict


def project(repo, item, *, pr) -> Observation:
    if not isinstance(item, dict):
        raise ValueError("invalid GitHub issue list entry")
    number = item.get("number")
    identity = item.get("id")
    target = f"https://github.com/{repo}/{'pull' if pr else 'issues'}/{number}"
    if (
        type(number) is not int
        or number < 1
        or type(identity) is not int
        or identity < 1
        or str(item.get("html_url")).lower() != target
        or item.get("state") not in ("open", "closed")
        or not isinstance(item.get("title"), str)
    ):
        raise ValueError("GitHub item has inconsistent identity, type or state")
    stamp = utc_text(timestamp(item.get("updated_at")))
    head = item.get("head")
    sha = object_sha(head.get("sha") if isinstance(head, dict) else None) if pr else None
    fields = (
        item["state"],
        item["title"],
        item.get("body"),
        item.get("comments"),
        item.get("draft"),
        item.get("state_reason"),
        sorted(label["name"] for label in item.get("labels", [])),
        sorted(user["id"] for user in item.get("assignees", [])),
        (item.get("milestone") or {}).get("number"),
        (item.get("base") or {}).get("ref"),
        stamp,
        sha,
    )
    fingerprint = hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()
    detail = {
        "body": item.get("body") or "",
        "title": item["title"],
        "head_sha": sha,
        "state": item["state"],
        "comments": item.get("comments"),
        "draft": item.get("draft"),
        "metadata": list(fields[5:9]),
        "base": fields[9],
    }
    return Observation(
        repo,
        number,
        target,
        identity,
        item["title"],
        item["state"],
        stamp,
        fingerprint,
        sha,
        detail,
    )


def observe(manager, name: str, *, since=None, authenticated=False, include_ci=False):
    repo = repository(name)
    prior = manager.checkpoint(repo)
    if since and prior:
        raise ValueError("--since selects the initial observation window only")
    started = datetime.now(timezone.utc)
    if prior:
        floor = prior["floor"]
        lower = max(floor, utc_text(timestamp(prior["cursor"]) - timedelta(minutes=1)))
    else:
        start = timestamp(since) if since else started - timedelta(days=1)
        if start > started:
            raise ValueError("--since is in the future")
        lower = floor = utc_text(start)
    token = github.credential() if authenticated else None
    high = prior["cursor"] if prior else lower
    items = {}
    pr_counts = {}
    pages = 0
    for resource in ("issues", "pulls"):
        page = 1
        while True:
            params = dict(state="all", sort="updated", direction="desc", per_page=20, page=page)
            if resource == "issues":
                # The issues endpoint's since parameter is exclusive. The pulls
                # endpoint has no since parameter and is read newest-first.
                params["since"] = utc_text(timestamp(lower) - timedelta(seconds=1))
            batch, more = github.list_page(f"/repos/{repo}/{resource}?{urlencode(params)}", token)
            pages += 1
            reached_floor = False
            for item in batch:
                if not isinstance(item, dict):
                    raise ValueError("invalid GitHub list entry")
                stamp = utc_text(timestamp(item.get("updated_at")))
                if stamp < lower:
                    reached_floor = True
                    continue
                if resource == "issues" and "pull_request" in item:
                    pr_counts[item["number"]] = item.get("comments")
                    continue  # The pulls endpoint supplies the actual PR ID and head.
                if resource == "pulls" and pr_counts.get(item.get("number")) is not None:
                    item = dict(item, comments=pr_counts[item["number"]])
                row = project(repo, item, pr=resource == "pulls")
                previous = items.get(row.number)
                if previous:
                    if (previous.target, previous.github_id) != (row.target, row.github_id):
                        raise ValueError("conflicting GitHub identities in the same poll")
                    if previous.updated_at > stamp:
                        continue
                items[row.number] = row
                high = max(high, min(stamp, utc_text(started)))
            if not more or reached_floor:
                break
            if not batch:
                raise ValueError("empty GitHub page with a continuation")
            page += 1
    echoes = set()
    metadata_only = set()
    for row in items.values():
        previous = manager.db.execute(
            "SELECT * FROM review_items WHERE target=?", (row.target,)
        ).fetchone()
        if review_events.own_echo(manager.db, previous, row, token):
            echoes.add(row.target)
        elif (
            previous
            and previous["fingerprint"] != row.fingerprint
            and review_events.kinds(previous, row) == ["metadata_only"]
            and review_events.only_metadata(previous, row, token)
        ):
            metadata_only.add(row.target)
    ci_results = {}
    if include_ci:
        from .draft_checks import ci

        heads = {
            r["target"]: r["head_sha"]
            for r in manager.db.execute(
                "SELECT target,head_sha FROM review_items WHERE repo=? AND remote_state='open' AND head_sha IS NOT NULL",
                (repo,),
            )
        }
        for row in items.values():
            if row.head_sha:
                if row.remote_state == "open":
                    heads[row.target] = row.head_sha
                else:
                    heads.pop(row.target, None)
        for url, sha in heads.items():
            ci_results[url] = ci(github.Target.parse(url), sha, token)
    return manager.apply(
        repo,
        prior,
        floor,
        high,
        items.values(),
        pages,
        echoes=echoes,
        metadata_only=metadata_only,
        ci_results=ci_results,
    )
