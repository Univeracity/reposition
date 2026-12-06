"""Bounded, cited review briefings assembled from explicit sources."""

import json
from itertools import zip_longest
from pathlib import Path

from . import _draft_github as github
from .cache_index import CacheIndex
from .cache_source import TriageCache
from .index import Index
from .models import canonical, sha256
from .render import _match_span, _window


def fragment(uri, revision, text, component, start=0, query=None):
    offset, excerpt = _window(text, 600, _match_span(text, query) if query else None)
    start += offset
    return dict(
        uri=uri,
        revision=revision,
        component=component,
        text=excerpt,
        offset_unit="codepoints",
        start=start,
        end=start + len(excerpt),
        sha256=sha256(excerpt),
        truncated=len(excerpt) < len(text),
    )


def refresh(db, item, token):
    target = github.Target.parse(item["target"])

    def confirm():
        row = github.request(token, "GET", target.item_path)
        if (
            str(row.get("html_url")).lower() != target.url
            or row.get("updated_at") != item["updated_at"]
            or (target.kind == "review" and row["head"]["sha"] != item["head_sha"])
        ):
            raise ValueError("item changed; observe again before refreshing context")

        return row

    base = confirm()
    count = base.get("comments")
    if type(count) is not int or count < 0:
        raise ValueError("GitHub did not supply the conversation comment count")
    # This endpoint is ordered by ascending ID. Fetch at most two tail pages
    # so the sample contains the most recent ten, even on a partial last page.
    comments = []
    for page in range(max(1, (count - 10) // 10 + 1), (count + 9) // 10 + 1):
        batch, _ = github.list_page(
            f"{target.base}/issues/{item['number']}/comments?per_page=10&page={page}", token
        )
        comments.extend(batch)
    comments = list(reversed(comments[-10:]))
    bits = []
    coverage = {
        "recent_comments": {
            "captured": len(comments),
            "total": count,
            "more": count > len(comments),
        }
    }
    for c in comments:
        url = c["html_url"]
        if target.url + "#issuecomment-" + str(c["id"]) != url.lower():
            raise ValueError("comment on a different item")
        bits.append(fragment(url, c["updated_at"], c["body"], "comment"))
    if target.kind == "review":
        files, more = github.list_page(target.item_path + "/files?per_page=20", token)
        coverage["changed_files"] = {"captured": len(files), "more": more}
        for f in files:
            summary = f"{f['filename']} ({f['status']}, +{f['additions']} -{f['deletions']})"
            bits.append(
                fragment(
                    target.url + "/files",
                    item["head_sha"],
                    summary + "\n" + (f.get("patch") or ""),
                    "changed-file summary",
                )
            )
    confirm()
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT generation,updated_at FROM review_items WHERE target=?", (target.url,)
        ).fetchone()
        if tuple(row) != (item["generation"], item["updated_at"]):
            raise ValueError("local observation changed during context refresh")
        db.execute(
            "INSERT OR REPLACE INTO review_context_sources VALUES(?,?,?,?)",
            (
                target.url,
                item["generation"],
                canonical(bits),
                canonical(dict(coverage, updated_at=item["updated_at"])),
            ),
        )


def packet(store, args):
    if args.refresh:
        item = store.reviews.show(args.repo, args.number)
        refresh(store.db, item, github.credential() if args.auth else None)
    with store.db:
        store.db.execute("BEGIN")
        item = store.reviews.show(args.repo, args.number)
        url = item["target"]
        stored = store.db.execute("SELECT * FROM review_items WHERE target=?", (url,)).fetchone()
        detail = json.loads(stored["detail"] or "{}")
        observed = (
            [fragment(url, item["updated_at"], detail["body"], "body")] if "body" in detail else []
        )
        local = [
            fragment(
                "reposition:checkout/" + r["id"],
                str(r["generation"]),
                canonical({k: r[k] for k in ("reviewer", "state", "review_number", "note")}),
                "checkout",
            )
            for r in reversed(item["reviews"])
        ]
        for link in item["links"]:
            local.append(
                fragment("reposition:links/" + url, None, canonical(link), "tracked relationship")
            )
        for row in store.db.execute(
            "SELECT * FROM drafts WHERE target=? ORDER BY updated_at DESC,rowid DESC", (url,)
        ):
            local.append(
                fragment(
                    row["receipt"] or "reposition:draft/" + row["id"],
                    str(row["revision"]),
                    row["body"],
                    "draft " + row["state"],
                )
            )
        row = store.db.execute(
            "SELECT * FROM review_context_sources WHERE target=? AND generation=?",
            (url, item["generation"]),
        ).fetchone()
        coverage = json.loads(row["coverage"]) if row else {}
        remote = (
            json.loads(row["fragments"])
            if row and coverage.get("updated_at") == item["updated_at"]
            else []
        )
        if not row or coverage.get("updated_at") != item["updated_at"]:
            coverage = {"discussion_and_files": "not refreshed for this observation"}
    related = []
    query = args.query or item["title"] or f"#{args.number}"
    index_path = args.index or Path(".reposition/index.sqlite")
    if args.index or index_path.is_file():
        with Index(index_path, readonly=True) as index:
            results = index.search(query, limit=8)
            if results.repository.lower() != item["repo"]:
                raise ValueError("FTS index belongs to a different repository")
            coverage["index"] = {"snapshot": results.snapshot_digest, "coverage": results.coverage}
            for hit in results.hits:
                r = hit.record
                related.append(
                    dict(
                        fragment(
                            r.uri, r.source_revision, r.text, r.component, r.source_start, query
                        ),
                        record_id=r.id,
                        partial=r.partial,
                        coverage=r.coverage,
                    )
                )
    if args.cache:
        source = TriageCache(args.cache)
        if (
            source.repository["host"] != "github.com"
            or source.repository["full_name"].lower() != item["repo"]
        ):
            raise ValueError("cache belongs to a different repository")
        with CacheIndex(source.index_path(snapshot=args.snapshot, corpus=args.corpus)) as index:
            result = index.query(
                source, query, snapshot=args.snapshot, corpus=args.corpus, limit=5, max_bytes=32000
            )
            coverage["cache"] = {
                "scope": result["scope"],
                "checkpoint": result["checkpoint"],
                "coverage": result["coverage"],
                "candidates_truncated": result["diagnostics"]["candidates_truncated"],
            }
            for member in result["items"]:
                for f in member["fragments"]:
                    related.append(
                        dict(
                            f["excerpt"],
                            uri=f["uri"],
                            revision=f["component_revision"],
                            component=f["component"],
                            unit_id=f["unit_id"],
                            snapshot=f["snapshot_id"],
                            coverage=f["coverage"],
                            problems=f["problems"],
                        )
                    )
    elif args.snapshot or args.corpus:
        raise ValueError("a cache scope requires --cache")
    unit = "tokens" if args.tokens is not None else "bytes"
    budget = args.tokens if args.tokens is not None else args.bytes
    if budget < 1:
        raise ValueError("positive context budget required")
    measure = lambda s: len(s.encode("utf-8"))  # noqa: E731
    if unit == "tokens":
        try:
            import tiktoken
        except ImportError as exc:
            raise ValueError("token budgets require reposition[tokens]") from exc
        encoder = tiktoken.get_encoding(args.encoding)
        measure = lambda s: len(encoder.encode(s, disallowed_special=()))  # noqa: E731
    total = len(observed) + len(local) + len(remote) + len(related)
    result = dict(
        target=url,
        title=item["title"],
        status=item["status"],
        generation=item["generation"],
        observed_at=item["updated_at"],
        head_sha=item["head_sha"],
        coverage=coverage,
        unit=unit,
        budget=budget,
        omitted=total,
        evidence=[],
    )
    if measure(canonical(result) + "\n") > budget:
        raise ValueError("context budget too small for item identity and coverage")
    for group in zip_longest(observed, local, related, remote):
        for bit in group:
            if bit is None:
                continue
            result["evidence"].append(bit)
            result["omitted"] -= 1
            if measure(canonical(result) + "\n") > budget:
                result["omitted"] += 1
                result["evidence"].pop()
    return result
