"""Bounded, unauthenticated reads from api.github.com. Paths are built by the caller."""

import json
import re
from http.client import HTTPException, HTTPSConnection

MAX_RESPONSE_BYTES = 2 * 1024 * 1024


API_VERSION = "2026-03-10"
# The newer PR response omits merge_commit_sha. Use the older schema only
# for the PR observation needed by a release comparison.
PR_MERGE_VERSION = "2022-11-28"


def object_sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{40}", value):
        raise ValueError("GitHub response needs a full Git object SHA")
    return value


def get_object(path: str, *, version: str = API_VERSION) -> dict:
    connection = HTTPSConnection("api.github.com", timeout=15)
    try:
        connection.request(
            "GET",
            path,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "Reposition",
                "X-GitHub-Api-Version": version,
            },
        )
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError(f"GitHub returned HTTP {response.status} for {path}")
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("GitHub API response exceeds 2 MiB")
            length = response.getheader("Content-Length")
            if length is not None and len(raw) != int(length):
                raise ValueError("incomplete GitHub API response")
    except HTTPException as exc:
        raise ValueError(f"could not read GitHub API response: {exc}") from exc
    finally:
        connection.close()

    result = json.loads(raw.decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("expected a GitHub JSON object")
    return result
