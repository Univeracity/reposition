"""Evidence from a named public release and the Git graph observed for its tag."""

import re
from urllib.parse import quote, unquote

from . import _github
from .models import Record, canonical, sha256


def _tag_commit(repository: str, tag: str) -> tuple[str, str]:
    prefix = f"/repos/{repository}/git"
    ref = _github.get_object(f"{prefix}/ref/tags/{quote(tag, safe='/')}")
    if ref.get("ref") != f"refs/tags/{tag}":
        raise ValueError("GitHub returned a different tag ref")
    target = ref["object"]
    ref_sha = _github.object_sha(target["sha"])
    # Lightweight tags point to commits directly. Annotated tags point to
    # tag objects and can themselves refer to another tag.
    for depth in range(5):
        sha = _github.object_sha(target["sha"])
        if target.get("type") == "commit":
            return ref_sha, sha
        if target.get("type") != "tag" or depth == 4:
            break
        annotation = _github.get_object(f"{prefix}/tags/{sha}")
        if annotation.get("sha") != sha:
            raise ValueError("annotated tag SHA differs from the requested object")
        target = annotation["object"]
    raise ValueError("release tag must resolve to a commit within four annotated tags")


def _compare(repository, merge, tip):
    pair = f"{merge}...{tip}"
    link = f"https://github.com/{repository}/compare/{pair}"
    # Only ancestry metadata is needed. GitHub includes changed files on
    # the first page, which can dwarf the comparison itself.
    result = _github.get_object(f"/repos/{repository}/compare/{pair}?per_page=1&page=2")
    status = result.get("status")
    common = _github.object_sha(result["merge_base_commit"]["sha"])
    if (
        result.get("html_url") != link
        or result["base_commit"]["sha"] != merge
        or status not in {"identical", "ahead", "behind", "diverged"}
        or (status == "identical") != (merge == tip)
        or (status in {"identical", "ahead"}) != (common == merge)
        or (status in {"identical", "behind"}) != (common == tip)
    ):
        raise ValueError("GitHub comparison contradicts the requested commits or ancestry")
    return {
        "merge_commit": merge,
        "merge_base_commit": common,
        "compare_url": link,
        "compare_status": status,
        "contains_merge_commit": common == merge,
    }


def validate_tag(tag: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_./+-]{1,255}", tag) or any(
        part in {".", "..", ""} for part in tag.split("/")
    ):
        raise ValueError("expected a release tag using letters, digits, or _./+-")


def release_context(repository: str, pr: dict, tag: str) -> tuple[Record, dict]:
    release = _github.get_object(f"/repos/{repository}/releases/tags/{quote(tag, safe='')}")
    url = release.get("html_url")
    if (
        release.get("tag_name") != tag
        or release.get("draft") is not False
        or type(release.get("prerelease")) is not bool
        or not isinstance(url, str)
        or unquote(url) != f"https://github.com/{repository}/releases/tag/{tag}"
        or type(release.get("id")) is not int
        or release["id"] <= 0
    ):
        raise ValueError("GitHub response does not identify the selected published release")
    title = release["name"] or tag
    body = release["body"]
    if body is None:
        body = ""
    ref_sha, tip = _tag_commit(repository, tag)
    evidence = {
        "tag": tag,
        "tag_object": ref_sha,
        "tag_commit": tip,
        "release_id": release["id"],
        "prerelease": release["prerelease"],
        "release_url": url,
        "pr_number": pr["number"],
        "pr_api_version": _github.PR_MERGE_VERSION,
    }
    if pr.get("merged") is True:
        evidence.update(_compare(repository, _github.object_sha(pr.get("merge_commit_sha")), tip))
    elif pr.get("merged") is False:
        evidence.update(compare_status="pr_unmerged", contains_merge_commit=None)
    else:
        raise ValueError("GitHub did not report whether this PR was merged")

    item = f"release:{release['id']}"
    revision = "sha256:" + sha256(canonical([item, url, tag, title, body]))
    notes = Record(item, item, "release_notes", title, body, url, revision, partial=False)
    return notes, evidence
