"""GitHub destinations and the authenticated transport used for draft publication."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection

from ._github import API_VERSION, MAX_RESPONSE_BYTES, object_sha


class Rejected(ValueError):
    """GitHub explicitly refused the request."""


def credential() -> str:
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        if token := os.environ.get(key):
            return token
    try:
        result = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        result = None
    if result and result.returncode == 0 and result.stdout.strip():
        return result.stdout.decode().strip()
    raise ValueError("sign in with gh auth login for github.com or set GH_TOKEN")


class PollUnavailable(ValueError):
    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


def _exchange(token, method, path, data, limit, *, poll=False):
    # All routes stay on the fixed host, including pagination.
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "Reposition",
        "Content-Type": "application/json",
    }
    if token is not None:
        if not token.isascii() or not token.isprintable() or any(ch.isspace() for ch in token):
            raise ValueError("GitHub credential contains invalid characters")
        headers["Authorization"] = f"Bearer {token}"
    conn = HTTPSConnection("api.github.com", timeout=15)
    try:
        conn.request(method, path, json.dumps(data).encode() if data is not None else None, headers)
        with conn.getresponse() as response:
            if poll and response.status >= 400:
                delay = response.getheader("Retry-After", "")
                exhausted = response.getheader("X-RateLimit-Remaining") == "0"
                if exhausted:
                    reset = response.getheader("X-RateLimit-Reset", "")
                    if reset.isdigit():
                        delay = str(max(1, int(reset) - int(time.time()) + 1))
                if (
                    response.status in (408, 429)
                    or response.status >= 500
                    or (response.status == 403 and (delay or exhausted))
                ):
                    raise PollUnavailable(
                        f"GitHub observation returned HTTP {response.status}",
                        int(delay) if delay.isdigit() else 60,
                    )
            if response.status in (
                301,
                302,
                307,
                308,
                400,
                401,
                403,
                404,
                405,
                409,
                410,
                412,
                422,
                429,
            ):
                raise Rejected(f"GitHub refused {method} {path} (HTTP {response.status})")
            # GitHub returns 200 for a created PR review and 201 for a new
            # issue or issue comment. The caller also verifies the receipt.
            if response.status not in ((200, 201) if method == "POST" else (200,)):
                raise ValueError(f"unexpected GitHub HTTP {response.status} for {method} {path}")
            raw = response.read(limit + 1)
            links = response.getheader("Link", "")
    except HTTPException as exc:
        if poll:
            raise PollUnavailable(f"incomplete GitHub response for {path}") from exc
        raise ValueError(f"incomplete GitHub response for {path}") from exc
    finally:
        conn.close()
    if len(raw) > limit:
        raise ValueError("GitHub response exceeds the byte limit")
    return json.loads(raw.decode("utf-8")), links


def list_page(path: str, token: str | None) -> tuple[list, bool]:
    items, links = _exchange(token, "GET", path, None, 8 * 1024 * 1024, poll=True)
    if not isinstance(items, list):
        raise ValueError("expected a GitHub item list")
    return items, 'rel="next"' in links


def request(token: str, method: str, path: str, data: dict | None = None) -> dict:
    result, _ = _exchange(token, method, path, data, MAX_RESPONSE_BYTES)
    if not isinstance(result, dict):
        raise ValueError("expected a GitHub JSON object")
    return result


@dataclass(frozen=True)
class Target:
    repo: str
    route: str

    @classmethod
    def parse(cls, url: str) -> Target:
        match = re.fullmatch(
            r"https://github\.com/([a-zA-Z0-9-]+)/([a-zA-Z0-9_.-]+)/"
            r"(issues/new|(?:issues|pull)/[1-9][0-9]*)/?",
            url,
        )
        if not match or match[2] in {".", ".."}:
            raise ValueError("expected https://github.com/OWNER/REPO/{issues/new,issues/N,pull/N}")
        return cls(f"{match[1]}/{match[2]}".lower(), match[3])

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/{self.route}"

    @property
    def kind(self) -> str:
        if self.route == "issues/new":
            return "issue"
        return "review" if self.route.startswith("pull/") else "comment"

    @property
    def base(self) -> str:
        return f"/repos/{self.repo}"

    @property
    def item_path(self) -> str:
        if self.kind == "issue":
            return self.base
        return f"{self.base}/{self.route.replace('pull/', 'pulls/')}"

    @property
    def post_path(self) -> str:
        if self.kind == "issue":
            return self.base + "/issues"
        return self.item_path + ("/reviews" if self.kind == "review" else "/comments")

    def prepare(
        self, token: str, pinned: str | None, *, observed_at: str | None = None
    ) -> str | None:
        item = request(token, "GET", self.item_path)
        expected = f"https://github.com/{self.repo}" if self.kind == "issue" else self.url
        if str(item.get("html_url")).lower() != expected:
            raise ValueError("GitHub returned a different destination or item type")
        if observed_at and (item.get("state") != "open" or item.get("updated_at") != observed_at):
            raise ValueError("GitHub item changed since checkout; observe the repository again")
        if self.kind == "review":
            head_info = item.get("head")
            head = object_sha(head_info.get("sha") if isinstance(head_info, dict) else None)
            if pinned and pinned != head:
                raise ValueError(
                    "PR head changed; review the current changes before editing the draft"
                )
            return head
        return None

    def receipt_path(self, url: str) -> str:
        if self.kind == "issue":
            prefix = f"https://github.com/{self.repo}/issues/"
        else:
            prefix = self.url + (
                "#pullrequestreview-" if self.kind == "review" else "#issuecomment-"
            )
        match = re.fullmatch(re.escape(prefix) + "([1-9][0-9]*)", url.lower())
        if not match:
            raise ValueError(
                "receipt URL must identify the published entry on the draft's destination"
            )
        if self.kind == "comment":
            return f"{self.base}/issues/comments/{match[1]}"
        return f"{self.post_path}/{match[1]}"

    def verify(self, result: dict, payload: dict) -> str:
        url = result.get("html_url")
        if not isinstance(url, str) or result.get("body") != payload["body"]:
            raise ValueError("GitHub receipt does not match the draft body")
        path = self.receipt_path(url)
        number = result.get("number" if self.kind == "issue" else "id")
        if type(number) is not int or not path.endswith(f"/{number}"):
            raise ValueError("GitHub receipt ID does not match its URL")
        if self.kind == "issue" and (
            result.get("title") != payload["title"] or "pull_request" in result
        ):
            raise ValueError("GitHub receipt does not match the new issue")
        if self.kind == "review" and (
            result.get("state")
            != {
                "COMMENT": "COMMENTED",
                "REQUEST_CHANGES": "CHANGES_REQUESTED",
                "APPROVE": "APPROVED",
            }[payload["event"]]
            or result.get("commit_id") != payload["commit_id"]
        ):
            raise ValueError("GitHub receipt does not match the submitted review and revision")
        return url

    def verify_review(self, token, result, payload):
        url = self.verify(result, payload)
        expected = payload.get("comments", [])
        if not expected:
            return url
        from collections import Counter

        def anchor(c, *, original=False):
            line = c.get("original_line") if original else None
            start = c.get("original_start_line") if original else None
            if line is None:
                line, start = c.get("line"), c.get("start_line")
            return (
                c["path"],
                line,
                c["side"],
                start,
                c.get("start_side") if start is not None else None,
                c["body"],
            )

        actual = []
        page = 1
        while True:
            rows, more = list_page(
                f"{self.receipt_path(url)}/comments?per_page=100&page={page}", token
            )
            for row in rows:
                if (
                    row.get("pull_request_review_id") != result["id"]
                    or row.get("original_commit_id", row.get("commit_id")) != payload["commit_id"]
                ):
                    raise ValueError("inline receipt belongs to another review or revision")
                actual.append(anchor(row, original=True))
            if not more:
                break
            if not rows or len(actual) >= len(expected):
                raise ValueError("inconsistent inline receipt pagination")
            page += 1
        if Counter(actual) != Counter(map(anchor, expected)):
            raise ValueError("GitHub inline comments differ from the submitted review")
        return url
