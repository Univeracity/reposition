# Peer review and publication

Reviewers on one machine can share a private SQLite store. Both command groups use
`REPOSITION_STORE`. An explicit `--store` on either group takes precedence.
All examples below operate locally except `observe`, `--refresh`, `verify --live`,
and explicit publication or remote receipt recovery.

## Hand a draft to another reviewer

For an open issue in the observed queue, use its number in place of `8` and
substitute the checkout and draft IDs returned by the commands below.

```sh
reposition review observe OWNER/REPO
reposition review checkout OWNER/REPO 8 --reviewer alex
reposition review draft FIRST_CHECKOUT --body-file reply.md --note "First pass"
reposition review finish FIRST_CHECKOUT --handoff --note "Please check the reproduction"

reposition review checkout OWNER/REPO 8 --reviewer sam
reposition draft edit DRAFT --revision 1 --checkout SECOND_CHECKOUT --body-file revised.md
reposition draft diff DRAFT 1 2
reposition draft signoff DRAFT --revision 2 --reviewer alex --verdict approve
reposition review finish SECOND_CHECKOUT
reposition draft show DRAFT --payload
```

A handoff leaves the item queued and preserves its review count. The second
reviewer's edit and attachment consume one draft revision together. A regular
finish counts one completed item review and lists any editable drafts still
outside that checkout. Publication can follow from the completed checkout.
If the PR head changes, inspect the new diff and use `--commit NEW_SHA` with
`--checkout` on the same edit.

`draft history DRAFT` lists attributed revisions, sign-offs and overrides.
`draft diff DRAFT` defaults to the last two revisions. Revisions include review
intent, inline comments, checkout and action parameters. Each edit starts a fresh
round of sign-offs. A reviewer can record `--verdict concerns --note "..."` and
later update their verdict on that revision. Older stores retain their last known
draft content and revision with unknown authorship. Discarding an editable draft
also removes its local revisions and sign-offs.

## Prepare and check a GitHub review

```sh
reposition review draft CHECKOUT --approve --body "Verified the reported fix."
reposition draft comment add DRAFT --path src/example.py --line 18 --body "Covered by the new test."
reposition draft comment list DRAFT
reposition draft verify DRAFT --live
reposition draft show DRAFT --payload
reposition draft publish DRAFT --revision 2
```

Use `--comment-only`, `--request-changes` or `--approve` to choose the GitHub PR
review event. Local `draft signoff` records a peer's verdict on the outgoing
draft. The GitHub review and its inline comments publish together. Anchors take
`--side LEFT|RIGHT` and an optional `--start-line`. Inline edits and removals use
the comment ID from `list`. Read-back checks the review ID, pinned commit, text,
path, side and lines. Remote API acceptance determines whether a line belongs
to the reviewable diff.

The payload preview reports local blocking reasons. Publication checks live
conditions again. `draft verify` scans outgoing prose for credential-shaped
strings and local paths, and checks source references such as `src/example.py:L3-L5`.
Use `--repo-dir PATH` for source checks against a local Git tree or worktree.
`--live` checks pinned files via GitHub and uses the comparison's merge base for
left-side anchors. Use `--auth` with live verification or context refresh for
private repositories. For policy-required checks of issue citations, pass the same
`--repo-dir` to `draft publish`. These checks cover recognizable patterns and cited lines.

## Configure publication policy

`reposition review policy OWNER/REPO --file policy.json` replaces that repository's
rules in the local store. Omit the file to inspect the current configuration.
For example, these rules require one peer for replies and an additional named
CI check for PR approvals.

```json
{
  "issue_comment": {"min_signoffs": 1, "reviewers": ["alex", "sam"]},
  "pr_review": {"min_signoffs": 1},
  "pr_review.approve": {"required_checks": ["tests"], "require_verify": true},
  "merge": {"min_signoffs": 2, "required_checks": ["tests"]}
}
```

Rules also accept `new_issue`, `issue_comment.request_changes`,
`pr_review.request_changes`, `issue_edit`, and `metadata`. A specific event
inherits its base rule. `reviewers` limits whose approvals count. Sign-offs
bind to the exact local revision and pinned commit. The revision author's own
approval contributes zero peers. Reviewer names are supplied by people or agents
with access to the store. Use a shared store only among trusted operators.

Formal PR change requests require a pinned head. PR approvals and merges also
require green CI. Reposition
checks the combined commit status and latest check runs on that SHA, requires
some CI evidence, and checks any names listed in `required_checks`. GitHub also
enforces the target repository's permissions and branch rules. Merges always
require at least one distinct peer. A rule can allow a human to override a peer
gate with `allow_override`, a reason, a pinned local revision and typed terminal
confirmation. The store records the operator and reason. Merge rules always
enforce their peer requirement.

## Read a briefing or follow intake

```sh
reposition review context OWNER/REPO 5 --refresh --bytes 12000
reposition review context OWNER/REPO 5 --index .reposition/index.sqlite --bytes 6000
reposition review observe OWNER/REPO --ci
reposition review events OWNER/REPO --since-seq 27 --actionable
reposition review link OWNER/REPO 5 https://github.com/OTHER/REPO/issues/9 --note "Downstream report"
```

A briefing combines the observed item body, checkout history, drafts, tracked
links and hits from a matching FTS5 index. Refresh captures up to ten recent
issue-conversation comments and the first twenty PR file summaries with available
patch excerpts. The packet reports source coverage, revisions, excerpt hashes and
omissions. The byte budget includes the full serialized packet and newline.
Use `--tokens N` with the tokens extra to budget by the selected encoding.
For indexed immutable evidence, including captured CI failure segments, add
`--cache PATH` and exactly one of `--snapshot ID` or `--corpus ID`. Each index
must match the selected repository. Cross-repository links remain explicit.

`review events` emits JSON lines. Consumers can save the last processed `seq`
and resume there. Intake records head pushes, new conversation comments,
ready-for-review transitions, closure, reopening, metadata changes and other
observed activity. Optional `observe --ci` also polls the tracked open PR heads.
A confirmed receipt echo or a metadata-only change preserves the existing queue
state. Echo recognition requires matching receipt links, GitHub timestamps,
comment counts and a complete bounded timeline. Ambiguous changes on open items
remain actionable. Polling can coalesce intervening events.

## Stage a maintainer action

`reposition draft action URL --spec action.json` creates one structured draft.
Use `--checkout ID` to link it with a companion reply and `draft edit ID --spec
revised.json --revision N` to revise an action of the same kind. Each draft has
its own explicit publication and receipt.

| Action | Example JSON | Additional input |
| --- | --- | --- |
| Replace an issue body or checklist | `{"kind":"issue_edit","expected_body_sha256":"<64 lowercase hex digits>"}` | `--body-file replacement.md`. Hash the exact UTF-8 bytes of the old body, including any trailing newline. |
| Change state, labels or milestone | `{"kind":"metadata","expected":{"labels":["bug"],"milestone":null},"set":{"labels":["bug","verified"],"milestone":2}}` | Expected and desired field names must match. Labels are the complete set. Use `"state":"closed"` or `"state":"open"` for state changes. |
| Merge a reviewed PR | `{"kind":"merge","method":"squash"}` | Supply `--commit HEAD_SHA` or use the checked-out PR's pinned head. Methods are `merge`, `squash` and `rebase`. |

Issue edits and metadata writes check the expected base immediately before
publication. A competing writer can still change the item between GitHub's GET
and PATCH. The merge endpoint receives the SHA as a server-side condition.
For uncertain structured writes, recover against the original item URL.
Read-back verifies the desired current state and records its evidence basis.
That state alone cannot identify which actor made a change.

New issues, replies and PR reviews include a hidden recovery marker in their
public Markdown. `draft new --marker compact` shortens it while retaining the
draft ID and revision. Issue body replacements use the exact supplied text.
