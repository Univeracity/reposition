"""Capture a single public pull request through the GitHub REST API."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from . import _github
from ._release import release_context, validate_tag
from ._source_lines import capture_lines, parse_permalink
from .importers import github
from .models import Snapshot


def capture_pr(url: str, *, release: str | None = None, lines: str | None = None) -> Snapshot:
    target = urlsplit(url)
    match = re.fullmatch(r"/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?", target.path)
    if (
        target.scheme != "https"
        or target.netloc.lower() != "github.com"
        or not match
        or match[2] in {".", ".."}
    ):
        raise ValueError("expected a GitHub pull request URL: https://github.com/OWNER/REPO/pull/N")
    owner, name, number = match.groups()
    repository = f"{owner}/{name}"
    permalink = parse_permalink(lines, repository) if lines is not None else None
    if release is not None:
        validate_tag(release)
    version = _github.PR_MERGE_VERSION if release is not None else _github.API_VERSION
    pr = _github.get_object(f"/repos/{repository}/pulls/{number}", version=version)
    base = pr.get("base")
    repo = base.get("repo") if isinstance(base, dict) else None
    full_name = repo.get("full_name") if isinstance(repo, dict) else None
    if (
        not isinstance(full_name, str)
        or full_name.lower() != repository.lower()
        or type(pr.get("number")) is not int
        or str(pr["number"]) != number
        or pr.get("html_url") != f"https://github.com/{full_name}/pull/{number}"
    ):
        raise ValueError("GitHub response does not identify the requested repository and PR")
    if "body" not in pr:
        raise ValueError("GitHub pull request response is missing its body field")

    # Hash only the retained summary fields. Counts and other mutable metadata
    # from the API are outside this observation.
    summary = {key: pr[key] for key in ("number", "html_url", "title", "body")}
    coverage = {
        "items": f"only PR #{number}"
        if release is None
        else f"PR #{number} and one selected release",
        "components": "title and body only",
        "comments": "not acquired",
        "files": "not acquired",
        "reviews": "not acquired",
        "checks": "not acquired",
    }
    snapshot = github({"items": [summary], "coverage": coverage}, full_name)
    records = list(snapshot.records)
    if release is not None:
        notes, ancestry = release_context(full_name, pr, release)
        records.append(notes)
        coverage["release"] = ancestry
    if permalink is not None:
        records.append(capture_lines(full_name, number, permalink))
        coverage["source_lines"] = "one user-selected commit permalink"
    if release is not None or permalink is not None:
        coverage["components"] = sorted({record.component for record in records})
    return Snapshot(full_name, tuple(records), coverage)
