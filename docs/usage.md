# Using Reposition

From a checkout, `./reposition` runs directly with Python 3.10+ and SQLite FTS5.
The default needs no installation or third-party Python packages. On Windows,
use `py reposition` in place of `./reposition`.

## Start with the demo

```sh
./reposition demo
```

This searches synthetic issues and pull requests and follows a literal reference.
Pass your own search text as a single argument, for example
`./reposition demo 'advisory metadata'`. Each run uses a fresh in-memory database.

For synthetic immutable triage-o-mator evidence:

```sh
./reposition demo --cache
```

This builds a disposable index across all nine components, shows ranked,
source-verified fragments and reads the first result with a larger source window.
It selects the synthetic frozen corpus explicitly and carries the query's exact
checkpoint into retrieval. All files live in a temporary directory and are
removed when the demo finishes. You can also pass search text, such as
`./reposition demo --cache 'src/terminal.py'`.

## Manage incoming reviews

Start with the last day of activity, then check out the oldest available item.
Use `show` to read an item's local history, notes and draft links. Each
checkout returns its own `id`, the GitHub URL and the revision under review.

```sh
./reposition review observe OWNER/REPO
./reposition review queue OWNER/REPO
./reposition review checkout OWNER/REPO --reviewer Jeremy
./reposition review draft CHECKOUT_ID --body-file reply.md
./reposition review finish CHECKOUT_ID --note "Reproduced on a clean installation."
./reposition draft show DRAFT_ID --payload
./reposition draft publish DRAFT_ID
```

The first completed checkout gives the item **Reviewed (1)**. To review it
again, use `review checkout OWNER/REPO NUMBER`. Finishing that checkout gives
**Reviewed (2)**. Each completed pass retains its reviewer, note, observed
revision and review number. A repeated finish returns the original completion.

| Event | Effect |
| --- | --- |
| GitHub reports actionable activity on an open item | It enters the queue. An update during checkout leaves the newer revision queued even if the reviewer finishes the older pass. |
| A reviewer checks out the item | One reviewer holds it for an hour by default. `review renew CHECKOUT_ID --minutes 120` extends the lease. Release or expiry makes the work available again without incrementing its count. |
| A linked draft gets a verified publication receipt | The item shows **Response Sent**, or **Changes Requested** for an explicit change request. Publishing and finishing can happen in either order. |
| GitHub reports a closure or reopening | Closure ends an active checkout and shows **Closed**. Reopening queues the item again with its history and count intact. |

Use `review queue OWNER/REPO --all` to include claimed, handled and closed
items, or `review show OWNER/REPO NUMBER` for one item's complete history.
`review release CHECKOUT_ID --note "Needs a hardware retest"` records a handoff.
Reviewers coordinate through the same SQLite file on one machine. Independent
installations have independent queues. Set `REPOSITION_STORE` to select a
shared location, or use `--store PATH` after either command group.

**Draft handoffs.** Use `review attach CHECKOUT_ID DRAFT_ID` to bring an
existing editable draft for that item into a review. Use `draft edit` to revise
its text. Add `--request-changes` when drafting or editing to send a formal
GitHub change request on a PR, or a regular comment tracked locally as a
change request on an issue. Managed PR drafts inherit the checked-out head
SHA. If the head moves, inspect the new changes and run
`draft edit DRAFT_ID --checkout CHECKOUT_ID --commit NEW_SHA`.
Uncertain publication stays in the existing draft recovery workflow.
For a peer pass, `review finish CHECKOUT_ID --handoff` leaves the item queued
and preserves its review count. [Peer review and publication](peer-review.md)

**Ongoing intake.** Repeat `review observe OWNER/REPO` on demand or add
`--interval 300` to poll in the foreground every five minutes. Public
observations work anonymously. Add `--auth` for private repositories or your
authenticated rate limit. On the first poll, `--since 2026-10-01T00:00:00Z`
selects a different starting window. Each successful poll saves a per-repository
checkpoint after reading both feeds. Repeated observations are deduplicated.
In interval mode, transient network errors and rate limits trigger a retry.

The queue reflects the latest issue and PR state visible at each poll.
GitHub can report several intervening edits as one update, including
activity from the reviewer's own published response. A verified echo of a
local receipt or a metadata-only change preserves queue state. Ambiguous
activity on an open item goes back into the queue.
Queue order follows arrival of work. Backlog ranking and duplicate selection
remain separate triage decisions.
[GitHub issue feed](https://docs.github.com/en/rest/issues/issues#list-repository-issues) ·
[GitHub pull request feed](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests)

## Draft for GitHub

Use the same queue to write a new issue, reply to an issue, or leave a
top-level review on a pull request. Start with the destination as it appears
on github.com. These commands work offline, including in a checkout without
a Git remote.

```sh
./reposition draft new https://github.com/OWNER/REPO/issues/new --title "Search misses a renamed file"
./reposition draft new https://github.com/OWNER/REPO/issues/42 --body-file reply.md
./reposition draft new https://github.com/OWNER/REPO/pull/17 --body-file review.md
./reposition draft list
```

Each command to create a draft returns an ID. Use that ID to inspect, edit,
discard or publish just that entry. `--body-file -` reads Markdown from stdin.
On a PR, `--commit FULL_SHA` pins the revision you inspected. Publication
checks that it is still the head. With no pin, the review attaches to the
head observed at publication.

```sh
./reposition draft edit ID --body-file revised.md
./reposition draft show ID
./reposition draft publish ID --revision 2
```

`--revision` is optional and requires the specified local edit revision.
`draft show ID --payload` previews the GitHub endpoint and outgoing Markdown
offline, including its hidden identifier. An unpinned PR's head is filled in
when you publish.
Publication uses your github.com account via `GH_TOKEN`, `GITHUB_TOKEN`, or
`gh auth login`, in that order. The credential needs write access for issues
or pull requests as appropriate. A published draft retains its GitHub link.
Running publish again returns the saved receipt.

The queue stays local through editing. For PRs, publishing creates a new
review in one request with any attached inline comments. A comment is the
default. Use `--request-changes` for a formal change request or `--approve` for
a pinned, CI-checked approval. For issues, publishing creates the issue or posts the
reply. A hidden Markdown comment carries the draft ID and revision so an
interrupted publication can be matched to the exact draft.
[GitHub issue comments](https://docs.github.com/en/rest/issues/comments#create-an-issue-comment) ·
[GitHub PR reviews](https://docs.github.com/en/rest/pulls/reviews#create-a-review-for-a-pull-request)

If a publish attempt is marked `unconfirmed`, check the destination on GitHub.
Use `reposition draft recover ID --url URL` with the issue's URL or the direct
link to the comment or review. Recovery reads and verifies the destination,
marked text and, for reviews, commit. If you independently establish that
nothing was posted, `reposition draft recover ID --confirmed-unpublished`
returns the draft to editing. A mistaken reset could produce a duplicate.

Drafts are stored as plaintext in `$XDG_DATA_HOME/reposition/drafts.sqlite`
(default `~/.local/share/reposition/drafts.sqlite`), independently of
snapshots, cache indexes, and checkouts. New stores use owner-only file
permissions on POSIX. To use another location, set `REPOSITION_STORE` or put
`--store PATH` immediately after `draft`. `draft discard ID` removes an editable draft.

## Capture a public pull request

```sh
./reposition capture https://github.com/Univeracity/reposition/pull/5
./reposition search 'frozen capture'
```

By default, `capture` makes one unauthenticated GitHub REST request and indexes the PR's
title and body in `.reposition/index.sqlite`. It reports the snapshot digest,
item count and coverage. Subsequent searches use that database offline.
Comments, changed files, reviews and checks fall outside this snapshot. Citations
link to the PR and identify the retained summary by its content hash.

Use `--db PATH` on both commands to keep a capture alongside another index.
Capturing into an existing snapshot requires `--replace`, which replaces the
**entire snapshot** for that repository. A database belonging to another
repository requires a different path. GitHub's public API rate limits apply.
Use the [triage-o-mator workflow](cache-integration.md) for bulk acquisition.

### Check whether a release contains a PR's merge commit

```sh
./reposition capture https://github.com/pallets/click/pull/3805 --release 8.5.1 --db click.sqlite
./reposition search deepcopy --component release_notes --db click.sqlite
```

`coverage.release` in the capture result (also available offline from `info`)
identifies the published release, whether it is a prerelease, the observed tag
object, and its resolved commit. For a merged PR, the comparison includes the
PR's merge commit, the common ancestor, a GitHub comparison link, and
`contains_merge_commit`. True means the named tag points to that merge commit
or a descendant. False means that exact commit is absent from the tag's
history. A cherry-pick can deliver the same change under another SHA, and a
later revert can remove its effect. Deployment and package contents require
separate evidence. For an unmerged PR the value is null. An unavailable or
inconsistent comparison fails the capture.

Release notes are searchable as a separate item. A mention of the PR in the
notes is independent of the ancestry check. Tags and notes can change on GitHub;
the snapshot records observations from this capture.

### Cite source lines at an exact commit

```sh
./reposition capture https://github.com/pallets/click/pull/3805 \
  --lines 'https://github.com/pallets/click/blob/cf19179e8e2fd54c601378cec9e0d21bb12b6fb1/CHANGES.md#L1-L16' \
  --db click-lines.sqlite
./reposition search deepcopy --component source_lines --db click-lines.sqlite
```

Pass a same-repository GitHub file permalink with a full commit SHA and a line
anchor. Reposition checks the returned path, size and Git blob hash, then stores
the selected UTF-8 text with its original line endings, file-relative character
offset, and citation URL. The file is context chosen by the reviewer and can be
from a different commit than the PR head. Use one file of at most 1 MiB and
select up to 200 lines and 64 KiB of text.

Both options can be used in one capture. Even with a release, four nested
annotated tags and a file, the command makes at most nine REST requests, each
bounded to 2 MiB. All requested evidence must validate before replacing a
snapshot. The triage-o-mator bridge continues to read its own cache offline.

## Search your saved data

From this checkout, with a saved GitHub JSON cache:

```sh
./reposition index my-cache.json --format github --repo owner/repository
./reposition search 'migration runs an older helper'
```

The default database is `.reposition/index.sqlite` in your current directory.
Use one database per repository. If you work with multiple repositories in the
same directory, give each index and subsequent command its own `--db` path.
The repository name stays explicit to prevent mixing evidence across repositories.

`github` input accepts a JSON array from `gh issue list --json
number,title,body,url,updatedAt,comments` or `gh pr list` with corresponding
fields. REST lists can also be used. PR changed-file patches must be included
in the cache to search them. Lists are bounded snapshots, not proof of complete
repository coverage. See [input formats](input-formats.md) for the native record
format and component-cache adapter. Immutable triage-o-mator caches have their
own [workflow](cache-integration.md).

Once indexed, explore the same database:

```sh
./reposition search 'archive digest' --component comments
./reposition related 40
./reposition info
```

Use `--json` on search to get structured rankings and evidence. Use `--chars`
to set the complete evidence-text budget. These options are optional; the default
is FTS5 search with an 8,000-character evidence budget.

Replacing a snapshot requires an explicit flag:

```sh
./reposition index refreshed-cache.json --format github --repo owner/repository --replace
./reposition export > normalized-cache.json
```

## Install the command or Python API

Installation is useful when calling Reposition from other directories, importing
its Python API or using the optional comparison methods. From this checkout:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
source .venv/bin/activate
```

Then use `reposition` in place of `./reposition`. On Windows, create the environment
with `py -m venv .venv`, install with `.venv\Scripts\python -m pip install -e .`,
and activate with `.venv\Scripts\Activate.ps1` in PowerShell.

Install from this checkout or a supplied wheel. The unrelated package with the
same PyPI name is not this project.

Optional dependencies are described in the [README](../README.md#optional-comparisons-and-token-budgets).
Use `./reposition --help` and command-specific help for the full set of options.
