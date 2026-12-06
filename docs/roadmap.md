# Next useful steps

The initial foundation is an offline CLI/Python library: isolated FTS5 snapshots,
explicit import adapters, bounded cited evidence, literal references and optional
cached TF-IDF comparison.

The immutable triage-o-mator adapter, deterministic component projections,
atomic FTS5 views, verified progressive readers and optional `bin/cache` bridge
are now implemented. Synthetic fixtures and the upstream's actual publisher
exercise their contracts; they do not qualify production-scale performance.

1. Trial the prepared integration against representative real caches and the
   existing triage TUI. Measure disk overhead, peak memory, selective/dense query
   latency, omissions and independent review effort before widening the defaults.
   The [first real-backlog trial](real-backlog-trial.md) covers one omacom/omarchy
   corpus on one machine; review effort and other repositories remain open.
2. Obtain independently reviewed relevance and hard-negative cases. Measure
   review decisions and effort as well as retrieval quality. That trial uses 55
   independently hand-checked duplicate groups; graded relevance, measured
   precision and review decisions are still missing.
3. Qualify optional lexical/semantic fusion and anchored evidence packing against
   the default with identical source pools and final consumer budgets.
4. Add source acquisition or incremental refresh only when the calling workflows
   need them, preserving coverage and explicit snapshot boundaries.

Optional retrieval backends and review-workflow integrations should be evaluated
against the default on these measured workflows. A broader repository pipeline
product should grow from demonstrated needs.

## GitHub evidence for a selected review

triage-o-mator owns backlog acquisition, item groups, checks, and approved
actions. Reposition's [standalone capture](usage.md#capture-a-public-pull-request)
now supports two questions outside that workflow's usual item cache: whether a
named release contains a specific PR merge commit, and what exact source lines
a reviewer is citing. Both produce evidence for offline inspection.

Options for the next iteration, in suggested order:

1. **Find the PR behind a commit.** Given a commit permalink from a changelog
   or a review, use GitHub's associated-pull-requests endpoint to return bounded
   candidates with source links. Preserve empty and multiple results. This
   starts from a commit even when the reviewer has no issue or PR number.
2. **Recheck a saved citation.** Compare an explicitly selected release's
   current notes digest and tag target with the saved observation. Report
   edits, a moved tag, or an unavailable source while preserving the original.
   This would let a maintainer decide whether an old review needs another look.
3. **Trace a backport across release branches.** When a merge SHA is absent,
   collect explicit backport PR references and compare the selected patches as
   leads. A reviewer could then inspect equivalent changes with different SHAs.
   This needs independently checked examples of both backports and similar
   patches that change different behavior.
