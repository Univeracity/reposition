"""Read only the selected lines of a commit-pinned, same-repository file into evidence."""

import base64
import hashlib
import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

from . import _github
from .models import Record


@dataclass(frozen=True)
class Permalink:
    commit: str
    path: str
    first: int
    last: int


def parse_permalink(url: str, repository: str) -> Permalink:
    target = urlsplit(url)
    parts = target.path.lstrip("/").split("/", 4)
    lines = re.fullmatch(r"L([1-9][0-9]{0,8})(?:-L([1-9][0-9]{0,8}))?", target.fragment)
    if (
        target.scheme != "https"
        or target.netloc.lower() != "github.com"
        or target.query
        or len(parts) != 5
        or "/".join(parts[:2]).lower() != repository.lower()
        or parts[2] != "blob"
        or not lines
    ):
        raise ValueError("--lines needs a same-repository GitHub blob permalink with #Lx or #Lx-Ly")
    commit = _github.object_sha(parts[3])
    path = unquote(parts[4], errors="strict")
    if (
        len(path) > 4096
        or any(p in {"", ".", ".."} for p in path.split("/"))
        or not path.isprintable()
        or "\\" in path
    ):
        raise ValueError("invalid file path in GitHub permalink")
    first, last = int(lines[1]), int(lines[2] or lines[1])
    if not first <= last < first + 200:
        raise ValueError("select an ascending range of at most 200 lines")
    return Permalink(commit, path, first, last)


def capture_lines(repository: str, number: str, selection: Permalink, *, fetch=None) -> Record:
    path = quote(selection.path, safe="/")
    url = f"https://github.com/{repository}/blob/{selection.commit}/{path}"
    file = (fetch or _github.get_object)(
        f"/repos/{repository}/contents/{path}?ref={selection.commit}"
    )
    returned_url = urlsplit(file["html_url"])
    source_path = unquote(returned_url.path).lstrip("/").split("/", 2)
    if (
        file.get("type") != "file"
        or file.get("encoding") != "base64"
        or file.get("path") != selection.path
        or returned_url.query
        or returned_url.fragment
        or returned_url.netloc != "github.com"
        or returned_url.scheme != "https"
        or len(source_path) != 3
        or "/".join(source_path[:2]).lower() != repository.lower()
        or source_path[2] != f"blob/{selection.commit}/{selection.path}"
        or not isinstance(file.get("content"), str)
        or file.get("submodule_git_url")
        or file.get("target")
        or type(file.get("size")) is not int
        or not 0 <= file["size"] <= 1024 * 1024
    ):
        raise ValueError("expected the selected file with inline content of at most 1 MiB")
    blob = _github.object_sha(file["sha"])
    content = base64.b64decode("".join(file["content"].split()), validate=True)
    digest = hashlib.sha1(b"blob %d\0" % len(content) + content, usedforsecurity=False).hexdigest()
    if digest != blob or len(content) != file["size"]:
        raise ValueError("Git blob hash or size differs from the returned bytes")
    if b"\0" in content:
        raise ValueError("source must be a UTF-8 text file")
    text = content.decode("utf-8")
    # Use LF file lines, preserving CRLF and the final newline exactly. str.splitlines()
    # also splits at Unicode separators which are not GitHub source line breaks.
    start = 0
    for _ in range(selection.first - 1):
        start = text.find("\n", start) + 1
        if not start:
            raise ValueError("selected range exceeds the file")
    end = start
    for _ in range(selection.last - selection.first + 1):
        if end >= len(text):
            raise ValueError("selected range exceeds the file")
        newline = text.find("\n", end)
        end = len(text) if newline == -1 else newline + 1
    excerpt = text[start:end]
    if len(excerpt.encode()) > 65536:
        raise ValueError("selected source exceeds 64 KiB")
    anchor = f"#L{selection.first}"
    if selection.last != selection.first:
        anchor += f"-L{selection.last}"
    return Record(
        f"{number}-source-lines",
        number,
        "source_lines",
        selection.path,
        excerpt,
        url + anchor,
        selection.commit,
        source_start=start,
        partial=start > 0 or end < len(text),
        coverage={"blob_sha": blob, "first_line": selection.first, "last_line": selection.last},
    )
