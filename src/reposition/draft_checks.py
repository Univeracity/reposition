"""Deterministic checks and local, per-repository publication policy."""

import json
import re
import subprocess
from pathlib import Path

from . import _draft_github as github
from . import draft_audit as audit
from ._github import object_sha
from ._source_lines import Permalink, capture_lines

KINDS = (
    "issue",
    "comment",
    "request_changes",
    "review",
    "approve",
    "issue_edit",
    "metadata",
    "merge",
)
FLAGS = {"require_verify", "require_ci", "require_head", "allow_override"}


def save_policy(db, repo, rules):
    if not isinstance(rules, dict) or set(rules) - set(KINDS) - {
        "new_issue",
        "issue_comment",
        "issue_comment.request_changes",
        "pr_review",
        "pr_review.request_changes",
        "pr_review.approve",
    }:
        raise ValueError("policy must map known action kinds to rules")
    for rule in rules.values():
        if not isinstance(rule, dict) or set(rule) - FLAGS - {
            "min_signoffs",
            "required_checks",
            "reviewers",
        }:
            raise ValueError("unknown publication policy setting")
        for key in FLAGS & rule.keys():
            if type(rule[key]) is not bool:
                raise ValueError(f"{key} requires a boolean")
        minimum = rule.get("min_signoffs", 0)
        if type(minimum) is not int or minimum < 0:
            raise ValueError("min_signoffs requires a nonnegative integer")
        for key in ("required_checks", "reviewers"):
            values = rule.get(key, [])
            if not isinstance(values, list) or any(
                not isinstance(x, str) or not x.strip() for x in values
            ):
                raise ValueError(f"{key} requires a list of names")
    with db:
        db.execute(
            "INSERT OR REPLACE INTO review_policies VALUES(?,?)", (repo, audit.encode(rules))
        )
    return rules


def policy(db, repo):
    row = db.execute("SELECT rules FROM review_policies WHERE repo=?", (repo,)).fetchone()
    return json.loads(row[0]) if row else {}


def rule_for(db, draft):
    target = github.Target.parse(draft["target"])
    kind = target.kind if draft["review_event"] == "comment" else draft["review_event"]
    if draft["action_spec"]:
        kind = json.loads(draft["action_spec"])["kind"]
    rules = policy(db, target.repo)
    specific = {"issue": "new_issue", "comment": "issue_comment", "review": "pr_review"}[
        target.kind
    ]
    if draft["review_event"] != "comment":
        specific += "." + draft["review_event"]
    rule = {"min_signoffs": 0}
    if not draft["action_spec"]:
        rule.update(rules.get(target.kind, {}))
        rule.update(rules.get(specific.split(".")[0], {}))
    rule.update(rules.get(kind, {}))
    if not draft["action_spec"]:
        rule.update(rules.get(specific, {}))
    if kind in ("merge", "approve"):
        rule.update(require_ci=True, require_head=True)
    if kind == "request_changes" and target.kind == "review":
        rule["require_head"] = True
    if kind == "merge":
        rule["min_signoffs"] = max(1, rule["min_signoffs"])
        rule["allow_override"] = False
    return rule


def gate(db, draft, rule, *, override_peers=False):
    reasons = (
        [] if override_peers else audit.peer_findings(db, draft, audit.signoffs(db, draft), rule)
    )
    if (
        rule.get("require_head") or rule.get("require_ci") or rule.get("required_checks")
    ) and not draft["commit_sha"]:
        reasons.append("requires a pinned PR head")
    return reasons


def ci(target, sha, token):
    object_sha(sha)
    path = f"{target.base}/commits/{sha}"
    combined = github.request(token, "GET", path + "/status")
    if (
        combined.get("sha") != sha
        or type(combined.get("total_count")) is not int
        or combined["total_count"] < 0
    ):
        raise ValueError("invalid combined commit status")
    statuses = {}
    current = combined
    page = 1
    while True:
        batch = current.get("statuses")
        if (
            current.get("sha") != sha
            or current.get("total_count") != combined["total_count"]
            or current.get("state") != combined.get("state")
            or not isinstance(batch, list)
        ):
            raise ValueError("inconsistent combined commit status")
        for row in batch:
            if row["context"] in statuses:
                raise ValueError("duplicate context in combined status")
            statuses[row["context"]] = row["state"]
        if len(statuses) == combined["total_count"]:
            break
        if not batch or len(statuses) > combined["total_count"]:
            raise ValueError("incomplete combined commit status")
        page += 1
        current = github.request(token, "GET", f"{path}/status?page={page}")
    checks = {}
    run_states = {}
    page = 1
    seen = set()
    while True:
        data = github.request(
            token, "GET", f"{path}/check-runs?filter=latest&per_page=100&page={page}"
        )
        rows = data.get("check_runs")
        if not isinstance(rows, list) or type(data.get("total_count")) is not int:
            raise ValueError("invalid check runs response")
        for row in rows:
            if row["head_sha"] != sha or row["id"] in seen:
                raise ValueError("inconsistent check run pagination or SHA")
            seen.add(row["id"])
            run_states[str(row["id"])] = [row["name"], row["status"], row.get("conclusion")]
            passed = row["status"] == "completed" and row.get("conclusion") == "success"
            checks[row["name"]] = checks.get(row["name"], True) and passed
        if len(seen) == data["total_count"]:
            break
        if not rows or len(seen) > data["total_count"]:
            raise ValueError("incomplete check runs")
        page += 1
    names = sorted(set(checks) | {name for name, state in statuses.items() if state == "success"})
    green = (
        bool(checks or combined["total_count"])
        and all(checks.values())
        and all(state == "success" for state in statuses.values())
        and (combined["total_count"] == 0 or combined["state"] == "success")
    )
    return {
        "sha": sha,
        "green": green,
        "passing_contexts": names if green else [],
        "checks": checks,
        "run_states": run_states,
        "status": combined.get("state"),
        "contexts": statuses,
    }


ANCHOR = re.compile(r"(?<![\w/:.-])([\w.-]+(?:/[\w.-]+)*\.[\w-]+):L?(\d+)(?:-L?(\d+))?\b")
PATTERNS = {
    "local filesystem path": re.compile(
        r"(?:^|[\s(`])(?:/(?:home|Users|scratch|projects|tmp|root)/|[A-Za-z]:[\\/](?:Users|Temp)[\\/]|~/)",
        re.M | re.I,
    ),
    "possible credential": re.compile(
        r"(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[\w]{16,}|sk-[A-Za-z0-9_-]{16,}|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----|(?:token|password|api[_-]?key)\s*[:=]\s*['\"]?[^\s'\"<>]{8,})",
        re.I,
    ),
}


def local_anchor(root, sha, path, last):
    def git(*args):
        p = subprocess.run(
            ["git", "--literal-pathspecs", "-C", str(root), *args],
            capture_output=True,
            timeout=15,
            check=False,
        )
        if p.returncode:
            raise ValueError("source object is unavailable in the checkout")
        return p.stdout

    if sha:
        object_sha(sha)
        entry = git("ls-tree", "-z", sha, "--", path).partition(b"\t")
        mode = entry[0].split()
        if (
            len(mode) != 3
            or mode[0] not in (b"100644", b"100755")
            or entry[2] != path.encode() + b"\0"
        ):
            raise ValueError("expected an ordinary file in the pinned tree")
        blob = object_sha(mode[2].decode())
        if int(git("cat-file", "-s", blob)) > 1048576:
            raise ValueError("source file exceeds 1 MiB")
        raw = git("cat-file", "blob", blob)
    else:
        root = Path(root).resolve()
        file = (root / path).resolve()
        if not file.is_relative_to(root) or not file.is_file() or file.stat().st_size > 1048576:
            raise ValueError("source file unavailable")
        raw = file.read_bytes()
    if b"\0" in raw or last > raw.count(b"\n") + int(bool(raw) and not raw.endswith(b"\n")):
        raise ValueError("source line out of bounds or binary")


def left_sources(target, head, paths, token):
    pr = github.request(token, "GET", target.item_path)
    if pr["head"]["sha"] != head or str(pr.get("html_url")).lower() != target.url:
        raise ValueError("PR identity or head differs from the pin")
    base = object_sha(pr["base"]["sha"])
    comparison = github.request(token, "GET", f"{target.base}/compare/{base}...{head}?per_page=1")
    ancestor = object_sha(comparison["merge_base_commit"]["sha"])
    names = {}

    # The immutable comparison contains at most 300 files on its first page.
    def include(files):
        for f in files:
            if f["filename"] in paths and f["status"] != "added":
                names[f["filename"]] = f.get("previous_filename", f["filename"])

    files = comparison["files"]
    include(files)
    if len(files) >= 300 and paths - names.keys():
        for page in range(1, 31):
            rows, more = github.list_page(
                target.item_path + f"/files?per_page=100&page={page}", token
            )
            include(rows)
            if not more or not paths - names.keys():
                break
        current = github.request(token, "GET", target.item_path)
        if current["head"]["sha"] != head or current["base"]["sha"] != base:
            raise ValueError("PR changed while reading its file list")
    return ancestor, names


def verify(draft, rule, *, token=None, live=False, root=None, head_checked=False):
    target = github.Target.parse(draft["target"])
    texts = [draft["title"] or "", draft["body"], *(c["body"] for c in draft["comments"])]
    problems = [name for name, pattern in PATTERNS.items() if any(pattern.search(t) for t in texts)]
    if rule.get("require_head") and not draft["commit_sha"]:
        problems.append("requires a pinned PR head")
    if live and target.kind == "review" and draft["commit_sha"] and not head_checked:
        try:
            target.prepare(token, draft["commit_sha"])
        except (ValueError, OSError) as exc:
            problems.append(str(exc))
    anchors = {
        (m[1], int(m[2]), int(m[3] or m[2]), "RIGHT") for t in texts for m in ANCHOR.finditer(t)
    }
    anchors.update(
        (c["path"], c.get("start_line", c["line"]), c["line"], c["side"]) for c in draft["comments"]
    )
    left = {path for path, _, _, side in anchors if side == "LEFT"}
    origin = {}
    if left:
        try:
            if not live:
                raise ValueError("base-side anchor needs a live PR observation")
            base_sha, origin = left_sources(target, draft["commit_sha"], left, token)
        except (ValueError, KeyError, OSError) as exc:
            problems.append(f"base-side anchors: {exc}")
    for path, first, last, side in sorted(anchors):
        try:
            if not 0 < first <= last or any(s in (".", "..", "") for s in path.split("/")):
                raise ValueError("invalid anchor")
            sha = draft["commit_sha"]
            if side == "LEFT":
                if path not in origin:
                    raise ValueError("base-side file unavailable in the comparison")
                path = origin[path]
                sha = base_sha
            if root is not None:
                local_anchor(root, sha, path, last)
            elif live and sha:
                capture_lines(
                    target.repo,
                    target.route.split("/")[-1],
                    Permalink(sha, path, first, last),
                    fetch=lambda p: github.request(token, "GET", p),
                )
            else:
                raise ValueError("supply --repo-dir or a pinned commit and --live")
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            problems.append(f"{path}:{first}-{last}: {exc}")
    checks = None
    if rule.get("require_ci") or rule.get("required_checks"):
        if live and draft["commit_sha"]:
            checks = ci(target, draft["commit_sha"], token)
            if not checks["green"] or set(rule.get("required_checks", [])) - set(
                checks["passing_contexts"]
            ):
                problems.append("CI has missing, pending or unsuccessful checks")
        else:
            problems.append("live CI evidence is required on the pinned commit")
    return {"ok": not problems, "findings": problems, "ci": checks}
