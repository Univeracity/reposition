"""Allowlisted maintainer mutations. Each draft describes one explicit GitHub write."""

import hashlib
import re

from . import _draft_github as github
from ._github import object_sha


def body_hash(body):
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


def validate(target, spec, sha):
    if not isinstance(spec, dict) or target.kind == "issue":
        raise ValueError("an action requires an existing GitHub item and an object specification")
    kind = spec.get("kind")
    if kind == "issue_edit":
        if (
            target.kind != "comment"
            or set(spec) != {"kind", "expected_body_sha256"}
            or not re.fullmatch("[a-f0-9]{64}", str(spec.get("expected_body_sha256")))
        ):
            raise ValueError("issue_edit requires an issue and an expected_body_sha256")
    elif kind == "merge":
        object_sha(sha)
        if (
            set(spec) != {"kind", "method"}
            or spec["method"] not in ("merge", "squash", "rebase")
            or target.kind != "review"
        ):
            raise ValueError("merge needs a PR, a pinned head and a merge method")
    elif kind == "metadata":
        expected, desired = spec.get("expected"), spec.get("set")
        if (
            set(spec) != {"kind", "expected", "set"}
            or not isinstance(expected, dict)
            or not isinstance(desired, dict)
            or not desired
            or expected.keys() != desired.keys()
            or set(desired) - {"labels", "state", "milestone"}
        ):
            raise ValueError("metadata requires matching expected and set fields")
        for values in (expected, desired):
            for key, value in values.items():
                if key == "state" and value not in ("closed", "open"):
                    raise ValueError("invalid issue state")
                if (
                    key == "milestone"
                    and value is not None
                    and (type(value) is not int or value < 1)
                ):
                    raise ValueError("invalid milestone number")
                if key == "labels" and (
                    not isinstance(value, list)
                    or not all(isinstance(x, str) and x.strip() for x in value)
                    or len(set(value)) != len(value)
                ):
                    raise ValueError("labels must be distinct names")
    else:
        raise ValueError("unknown maintainer action")


def mutation(target, spec, draft):
    path = target.base + "/issues/" + target.route.split("/")[-1]
    if spec["kind"] == "merge":
        return (
            "PUT",
            target.item_path + "/merge",
            {"sha": draft["commit_sha"], "merge_method": spec["method"]},
        )
    if spec["kind"] == "issue_edit":
        return "PATCH", path, {"body": draft["body"]}
    return "PATCH", path, spec["set"]


def fields_match(item, values):
    for key, wanted in values.items():
        if key not in item:
            return False
        value = item[key]
        if key == "labels":
            value = sorted(label["name"] for label in value)
            wanted = sorted(wanted)
        elif key == "milestone" and value is not None:
            value = value["number"]
        if value != wanted:
            return False
    return True


def current(token, target, spec):
    path = (
        target.item_path
        if spec["kind"] == "merge"
        else target.base + "/issues/" + target.route.split("/")[-1]
    )
    item = github.request(token, "GET", path)
    if str(item.get("html_url")).lower() != target.url:
        raise ValueError("action target differs from GitHub response")
    return item


def prepare(token, target, spec, draft, observed_at):
    item = current(token, target, spec)
    if observed_at and item.get("updated_at") != observed_at:
        raise ValueError("action base changed since checkout")
    if spec["kind"] == "issue_edit" and (
        "body" not in item or body_hash(item["body"]) != spec["expected_body_sha256"]
    ):
        raise ValueError("issue body differs from the expected base")
    if spec["kind"] == "metadata" and not fields_match(item, spec["expected"]):
        raise ValueError("metadata differs from the expected base")
    if spec["kind"] == "metadata" and target.kind == "review" and draft["commit_sha"]:
        target.prepare(token, draft["commit_sha"])
    if spec["kind"] == "merge" and (
        item.get("state") != "open"
        or item.get("draft") is not False
        or item["head"]["sha"] != draft["commit_sha"]
    ):
        raise ValueError("merge requires an open, ready PR at the pinned head")
    return draft["commit_sha"]


def receipt(target, spec, draft, result, *, recover=False):
    if spec["kind"] == "merge":
        if result.get("merged") is not True:
            raise ValueError("merge is unconfirmed")
        if recover:
            if (
                result["head"]["sha"] != draft["commit_sha"]
                or str(result.get("html_url")).lower() != target.url
            ):
                raise ValueError("merged PR does not match the draft")
            object_sha(result.get("merge_commit_sha"))
        else:
            object_sha(result.get("sha"))
    else:
        desired = mutation(target, spec, draft)[2]
        if str(result.get("html_url")).lower() != target.url or not fields_match(result, desired):
            raise ValueError("GitHub response differs from the drafted result")
    return target.url
