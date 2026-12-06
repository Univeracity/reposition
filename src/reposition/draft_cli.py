"""Commands for the private GitHub draft store."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def add_commands(commands):
    group = commands.add_parser(
        "draft", help="prepare GitHub issues, replies and PR reviews offline"
    )
    group.add_argument("--store", type=Path, help="private draft database (separate from indexes)")
    actions = group.add_subparsers(dest="action", required=True)
    new = actions.add_parser("new", help="start a local draft")
    new.add_argument("target", help="GitHub URL ending in /issues/new, /issues/N or /pull/N")
    listing = actions.add_parser("list", help="list local drafts and publication receipts")
    listing.add_argument("--target", help="limit to one GitHub destination")
    show = actions.add_parser("show", help="inspect the destination, text and state")
    show.add_argument("id")
    show.add_argument("--payload", action="store_true", help="preview the GitHub request offline")
    edit = actions.add_parser("edit", help="revise a local draft")
    discard = actions.add_parser("discard", help="delete an unpublished local draft")
    publish = actions.add_parser(
        "publish", help="publish this draft to GitHub and save its receipt"
    )
    for command in (edit, discard, publish):
        command.add_argument("id")
        command.add_argument("--revision", type=int, help="require this local revision")
    for command in (new, edit):
        command.add_argument("--title", help="title for a new issue")
        add_feedback_options(command)
    edit.add_argument("--checkout", help="reattach and edit as one local revision")
    edit.add_argument("--spec", type=Path, help="revise a structured action of the same kind")
    new.add_argument("--marker", choices=("full", "compact"), default="full")
    for cmd in (new, edit):
        cmd.add_argument("--author")
        cmd.add_argument("--note")
    action = actions.add_parser("action", help="prepare a structured maintainer mutation")
    action.add_argument("target")
    action.add_argument("--spec", type=Path, required=True, help="local JSON action specification")
    action.add_argument("--checkout")
    action.add_argument("--author")
    action.add_argument("--note")
    add_feedback_options(action)
    publish.add_argument(
        "--override-reason", help="interactively override an explicitly overridable sign-off gate"
    )
    publish.add_argument(
        "--repo-dir", type=Path, help="source checkout for policy-required anchor checks"
    )
    history = actions.add_parser("history", help="show attributed draft revisions and sign-offs")
    history.add_argument("id")
    diff = actions.add_parser("diff", help="show unified changes between draft revisions")
    diff.add_argument("id")
    diff.add_argument("start", nargs="?", type=int)
    diff.add_argument("end", nargs="?", type=int)
    sign = actions.add_parser("signoff", help="record a verdict on one local revision")
    sign.add_argument("id")
    sign.add_argument("--revision", type=int, required=True)
    sign.add_argument("--reviewer", required=True)
    sign.add_argument("--verdict", choices=("approve", "concerns"), default="approve")
    sign.add_argument("--note")
    verify = actions.add_parser("verify", help="check outgoing text, source anchors and policy")
    verify.add_argument("id")
    verify.add_argument("--repo-dir", type=Path)
    verify.add_argument("--live", action="store_true")
    verify.add_argument("--auth", action="store_true")
    comments = actions.add_parser(
        "comment", help="manage inline PR review comments"
    ).add_subparsers(dest="operation", required=True)
    for op in ("add", "list", "edit", "remove"):
        cmd = comments.add_parser(op)
        cmd.add_argument("id")
        if op in ("edit", "remove"):
            cmd.add_argument("comment_id", type=int)
        if op in ("add", "edit"):
            cmd.add_argument("--path", required=op == "add")
            cmd.add_argument("--line", type=int, required=op == "add")
            cmd.add_argument("--start-line", type=int)
            cmd.add_argument(
                "--side", choices=("LEFT", "RIGHT"), default="RIGHT" if op == "add" else None
            )
            body = cmd.add_mutually_exclusive_group(required=op == "add")
            body.add_argument("--body")
            body.add_argument("--body-file")
        if op != "list":
            cmd.add_argument("--revision", type=int)
            cmd.add_argument("--author")
            cmd.add_argument("--note")
    recover = actions.add_parser("recover", help="resolve a publication with an unknown outcome")
    recover.add_argument("id")
    evidence = recover.add_mutually_exclusive_group(required=True)
    evidence.add_argument("--url", help="verify the resulting GitHub issue, comment or review URL")
    evidence.add_argument(
        "--confirmed-unpublished",
        action="store_true",
        help="return to editing after independently confirming no post was created",
    )


def add_feedback_options(command):
    body = command.add_mutually_exclusive_group()
    body.add_argument("--body", help="Markdown text")
    body.add_argument("--body-file", help="UTF-8 Markdown file, or - for stdin")
    command.add_argument("--commit", help="require this full PR head SHA at publication")
    intent = command.add_mutually_exclusive_group()
    for flag, event in (
        ("--approve", "approve"),
        ("--comment-only", "comment"),
        ("--request-changes", "request_changes"),
    ):
        intent.add_argument(flag, action="store_const", const=event, dest="review_event")


def read_body(args):
    if source := getattr(args, "body_file", None):
        return sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    return getattr(args, "body", None)


def run(args):
    from . import _draft_github as github
    from . import draft_audit as audit
    from . import draft_checks as checks
    from .drafts import open_store

    body = read_body(args)
    with open_store(args.store) as store:
        if args.action in ("new", "action"):
            spec = (
                json.loads(args.spec.read_text(encoding="utf-8"))
                if args.action == "action"
                else None
            )
            if args.action == "action" and not isinstance(spec, dict):
                raise ValueError("expected an action specification")
            if spec and spec.get("kind") == "issue_edit" and body is None:
                raise ValueError("explicitly supply the replacement issue body")
            if spec and spec.get("kind") != "issue_edit" and body is not None:
                raise ValueError(
                    "this structured action has no prose body; use a companion response"
                )
            return store.create(
                args.target,
                getattr(args, "title", None),
                body or "",
                args.commit,
                review_event=args.review_event,
                checkout=getattr(args, "checkout", None),
                author=args.author,
                note=args.note,
                marker=getattr(args, "marker", "full"),
                action=spec,
            )
        if args.action == "edit":
            spec = None
            if args.spec:
                spec = json.loads(args.spec.read_text(encoding="utf-8"))
                if not isinstance(spec, dict):
                    raise ValueError("expected an action specification")
            return store.edit(
                args.id,
                args.revision,
                args.title,
                body,
                args.commit,
                review_event=args.review_event,
                checkout=args.checkout,
                author=args.author,
                note=args.note,
                action=spec,
            )
        if args.action == "signoff":
            return store.signoff(args.id, args.revision, args.reviewer, args.verdict, args.note)
        if args.action in ("history", "diff", "verify", "comment"):
            draft = store.get(args.id)
            if args.action == "history":
                return {
                    "revisions": audit.history(store.db, args.id),
                    "signoffs": [
                        dict(r)
                        for r in store.db.execute(
                            "SELECT * FROM draft_signoffs WHERE draft_id=? ORDER BY seq", (args.id,)
                        )
                    ],
                    "overrides": [
                        dict(r)
                        for r in store.db.execute(
                            "SELECT * FROM policy_overrides WHERE draft_id=?", (args.id,)
                        )
                    ],
                }
            if args.action == "diff":
                return audit.diff(store.db, draft, args.start, args.end)
            if args.action == "verify":
                return checks.verify(
                    draft,
                    checks.rule_for(store.db, draft),
                    root=args.repo_dir,
                    live=args.live,
                    token=github.credential() if args.live and args.auth else None,
                )
            if args.operation == "list":
                return draft["comments"]
            return store.comment(
                args.id,
                args.operation,
                getattr(args, "comment_id", None),
                revision=args.revision,
                author=args.author,
                note=args.note,
                body=body,
                **{k: getattr(args, k, None) for k in ("path", "line", "start_line", "side")},
            )
        if args.action == "list":
            return store.list(args.target)
        if args.action == "show":
            draft = store.get(args.id)
            if args.payload:
                return store.preview(draft)
            return draft
        if args.action == "discard":
            return store.discard(args.id, args.revision)
        if args.action == "publish":
            if args.override_reason is not None:
                if (
                    not args.override_reason.strip()
                    or not sys.stdin.isatty()
                    or args.revision is None
                ):
                    raise ValueError("override requires a terminal, --revision and a reason")
                print(
                    f"Type the draft ID to override peer sign-off for revision {args.revision}:",
                    file=sys.stderr,
                )
                if input() != args.id:
                    raise ValueError("override cancelled")
            return store.publish(
                args.id, args.revision, override=args.override_reason, root=args.repo_dir
            )
        return store.recover(args.id, args.url, args.confirmed_unpublished)
