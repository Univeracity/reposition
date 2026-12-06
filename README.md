![Reposition — Put repository work in context.](docs/brand/reposition-readme-header.png)

Search repository history locally, then use the evidence to review incoming
GitHub issues and pull requests. Reposition can show which earlier PR touched
the same file, whether a tagged release contains its merge commit, and which
source lines support a reply. Reviewers can share a queue, revise a draft
together, and publish it to GitHub when it's ready.

The CLI and Python API use SQLite FTS5. Offline search and drafting work
without a model, server, GitHub credentials, or third-party Python packages.
[Project website](https://univeracity.com/reposition/) · [Try the offline demo](#try-it) · [Use the GitHub integration](#github-integration)

## Try it

Python 3.10+ with SQLite FTS5 support is required. From a checkout, one command
runs a complete synthetic example:

```sh
./reposition demo
```

It indexes the included sample in memory, shows cited search results and follows
a reference to a proposed fix. No installation, credentials or downloads are
needed, and no database is saved. To try another query:

```sh
./reposition demo 'advisory metadata'
```

For the immutable triage-cache workflow, `./reposition demo --cache` creates a
temporary fixture, indexes it, searches it and retrieves a larger verified source
fragment. It handles the snapshot, corpus and fragment IDs and removes its files
when finished.

Starting without a checkout? Clone it, enter it and run the demo:

```sh
git clone https://github.com/Univeracity/reposition.git
cd reposition
./reposition demo
```

On Windows, use `py reposition demo`; elsewhere, `python3 reposition demo` also
works. Installed packages provide the same demo as `reposition demo`.

## GitHub integration

**Capture evidence.** Read a public PR through the GitHub REST API, then search
its saved title and body offline. Try it on the PR that added CI failure logs:

```sh
./reposition capture https://github.com/Univeracity/reposition/pull/5
./reposition search 'CI failure logs'
```

Add `--release TAG` to include the release notes and check whether the tagged
history contains the PR's merge commit. Add `--lines PERMALINK` to capture
the exact lines from a commit-pinned GitHub file link. [Capture details](docs/usage.md#capture-a-public-pull-request)

**Manage incoming reviews.** Start with the past day of activity in a repository
you review. Repeat the first command to pick up changes since the last poll.

```sh
./reposition review observe OWNER/REPO
./reposition review queue OWNER/REPO
./reposition review checkout OWNER/REPO --reviewer alex
```

Each checkout gives one reviewer a claim on an item. `review context` brings
together the item, prior review notes, drafts and matching indexed evidence in
a cited briefing with a byte or token budget. Finishing a review increments
the item's review count. A peer handoff keeps it queued for the next reviewer.
Agents can follow new commits, replies and optional CI changes through the
`review events` JSONL feed. [Review queue and handoffs](docs/usage.md#manage-incoming-reviews)

**Draft and publish.** Use the checkout ID from the preceding command to prepare
an issue reply or PR review. The first command below returns the draft ID for
the preview. Both commands work offline.

```sh
./reposition review draft CHECKOUT_ID --body "I reproduced this on the reported version."
./reposition draft show DRAFT_ID --payload
```

| What you want to do on GitHub | What you can prepare locally |
| --- | --- |
| Open an issue or reply to one | Draft the title and body or a comment, inspect the outgoing request, and keep its publication receipt. |
| Review a pull request | Write a summary and line-anchored comments, request changes, or approve a specific commit. |
| Collaborate on a response | Inspect revision history and diffs, hand the draft to a peer, and record sign-off on the exact revision. |
| Maintain an issue or PR | Stage an issue body edit, label or milestone changes, a close or reopen, or a merge using a chosen method. |

`draft publish DRAFT_ID --revision N` sends the selected revision using your
GitHub credentials and records the verified result. PR approvals and merges
require a pinned head and passing CI. Merges also require a distinct peer's
sign-off. Repository policies can require additional reviewers or named checks.
Public repository intake works anonymously. For a private repository, use
`review observe OWNER/REPO --auth`. [Drafting and authentication](docs/usage.md#draft-for-github) ·
[Peer sign-off, policies and recovery](docs/peer-review.md)

## Evidence you can inspect

- Title-weighted FTS5 search over source text, with component filters and one
  highest-ranked component per distinct item.
- Stable snapshot digests derived from actual records and coverage metadata.
- Source URI, revision, exact excerpt offsets, and SHA-256 hashes for each citation.
- Visible candidate caps, omitted hits, excerpt truncation, and unknown coverage.
- Incoming and outgoing literal references, including missing or external targets.
  A phrase such as “fixes #40” is retained as a source claim with its surrounding
  wording; negated or uncertain wording remains a generic reference.

Leading `#40` anchors select that item's summary before lexical results. Quoted
phrases are preserved; ordinary terms use any-term matching. Results are ranked
evidence, not automated duplicate decisions or calibrated confidence scores.

## Immutable triage caches

The `cache-index`, `cache-query` and `cache-retrieve` commands work directly with
triage-o-mator's immutable evidence cache. They provide component-aware ranked
fragments, exact snapshot/corpus selection, source verification and progressive
reads across all nine snapshot components and separately saved CI failure-log
segments (`ci_logs`). CI captures keep their raw segment ranges and exact check,
run and attempt bindings. Coverage identifies which segments were captured.
The complete JSON response has an enforceable UTF-8 byte budget. Derived
indexes live beside the acquisition cache and have their own storage ceiling.

The optional triage-o-mator `bin/cache` bridge keeps acquisition and approvals
with the caller. In one Omarchy backlog trial, title searches returned 75 of 91
known duplicate partners across 55 hand-checked groups, with a median warm
query time of 318 ms. [Cache workflow and contracts](docs/cache-integration.md) ·
[Trial method and limits](docs/real-backlog-trial.md)

## Optional comparisons and token budgets

```sh
python -m pip install -e '.[tokens,tfidf]'
reposition search 'archive integrity' --tokens 1024 --encoding o200k_base
reposition search 'archive integrity' --method tfidf --json
```

The budget measures the **complete formatted evidence text**, including citations,
headers, coverage, and footer. With `--json`, the structured JSON wrapper and full
ranked records are additional output; pass `evidence.text` to a bounded consumer.
Choose the actual consuming tokenizer encoding. Character budgets never claim
to be token budgets.

TF-IDF is an experimental comparison arm, fitted once per loaded snapshot using
the same SQLite tokenizer and title/text fields. It does not replace FTS5.
The initial experiments found mixed tradeoffs; [experiment notes](docs/experiments.md)
explain the evidence and its limits. Semantic search and Vyral integration are
possible extensions, not current runtime requirements.

## Python integration

```python
from reposition import Index, load_snapshot, render

snapshot = load_snapshot(
    "examples/github-cache.json", format="github", repository="example/packages"
)
with Index("repo.sqlite") as index:
    index.import_snapshot(snapshot, replace=True)
    result = index.search("same filename older bytes", component="summary")
    evidence = render(result, budget=8000)
    print(evidence.text)
```

A TUI or agent can use `SearchResult` and `Evidence` directly. The Python
retrieval API works offline. [Input formats](docs/input-formats.md) ·
[Usage and filters](docs/usage.md)

## Develop

```sh
python -m pip install -e '.[dev,tokens,tfidf]'
python -m unittest discover -s tests -v
ruff check .
python -m build
python scripts/check_dist.py
python scripts/smoke_wheel.py dist/*.whl
python benchmarks/evaluate.py examples/github-cache.json examples/cases.json \
  --format github --repo example/packages --methods fts5 tfidf --tokens 1024
```

The benchmark reports retrieval recall and citation retention separately at the
chosen complete evidence budget (`--chars` or `--tokens`). Each case includes the
rendered text, source-bound excerpts, omitted hits, and rendering time. Citation
retention does not establish that an excerpt supports a correct review decision;
independent review is still needed. The report's JSON wrapper is outside that
evidence budget.

See [design](docs/design.md) and [next steps](docs/roadmap.md). Source code is MIT
licensed, with the adapted Vyral query policy under Apache-2.0 and the adapted
triage-o-mator evidence validator under MIT as described in
[NOTICE](NOTICE). This project is separate from the GitHub-to-Notion CLI also
called Reposition.

---

<p align="center">
  A <a href="https://univeracity.com">Univeracity</a> project ·
  <a href="https://univeracity.com/reposition/">univeracity.com/reposition</a>
</p>
