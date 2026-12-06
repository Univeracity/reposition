"""Repository intake and local reviewer handoff commands."""

from __future__ import annotations

import getpass
import json
import sys
import time
from pathlib import Path

from .draft_cli import add_feedback_options, read_body


def add_commands(commands):
    group = commands.add_parser(
        "review", help="observe incoming GitHub activity and coordinate reviews"
    )
    group.add_argument("--store", type=Path, help="use the same private store as draft --store")
    actions = group.add_subparsers(dest="action", required=True)
    observe = actions.add_parser("observe", help="poll GitHub for new and updated issues and PRs")
    observe.add_argument("repo", metavar="OWNER/REPO")
    observe.add_argument(
        "--since", help="initial UTC start, e.g. 2026-10-01T00:00:00Z (default: past day)"
    )
    observe.add_argument(
        "--auth", action="store_true", help="use your GitHub credentials for reads"
    )
    observe.add_argument(
        "--interval", type=int, metavar="SECONDS", help="repeat successful polls at this interval"
    )
    observe.add_argument(
        "--ci", action="store_true", help="also observe CI on tracked open PR heads"
    )
    events = actions.add_parser("events", help="read the durable classified event stream as JSONL")
    events.add_argument("repo")
    events.add_argument("--since-seq", type=int, default=0)
    events.add_argument("--limit", type=int, default=100)
    events.add_argument("--actionable", action="store_true")
    policy = actions.add_parser("policy", help="inspect or import local JSON publication rules")
    policy.add_argument("repo")
    policy.add_argument("--file", type=Path)
    link = actions.add_parser("link", help="track a related GitHub issue or PR across repositories")
    link.add_argument("repo")
    link.add_argument("number", type=int)
    link.add_argument("url")
    link.add_argument("--note")
    context = actions.add_parser("context", help="assemble a bounded cited review packet")
    context.add_argument("repo")
    context.add_argument("number", type=int)
    context.add_argument("--index", type=Path)
    context.add_argument("--cache", type=Path)
    scope = context.add_mutually_exclusive_group()
    scope.add_argument("--snapshot")
    scope.add_argument("--corpus")
    context.add_argument("--query")
    context.add_argument("--refresh", action="store_true")
    context.add_argument("--auth", action="store_true")
    budget = context.add_mutually_exclusive_group()
    budget.add_argument("--bytes", type=int, default=12000)
    budget.add_argument("--tokens", type=int)
    context.add_argument("--encoding", default="o200k_base")
    queue = actions.add_parser("queue", help="list items available for checkout")
    queue.add_argument("repo", metavar="OWNER/REPO")
    queue.add_argument(
        "--all", action="store_true", help="include claimed, handled and closed items"
    )
    show = actions.add_parser("show", help="inspect an item's history, reviewer and drafts")
    show.add_argument("repo", metavar="OWNER/REPO")
    show.add_argument("number", type=int)
    take = actions.add_parser("checkout", help="claim the next available item or a specific number")
    take.add_argument("repo", metavar="OWNER/REPO")
    take.add_argument("number", nargs="?", type=int)
    take.add_argument("--reviewer", help="reviewer name (default: local username)")
    take.add_argument(
        "--minutes", type=int, default=60, help="checkout lease in minutes (default: 60)"
    )
    for name, help_text in (
        ("finish", "record one completed review"),
        ("release", "give up a checkout"),
        ("renew", "extend the lease"),
        ("draft", "draft a response for this review"),
        ("attach", "link an existing editable draft to this review"),
    ):
        command = actions.add_parser(name, help=help_text)
        command.add_argument("checkout", metavar="CHECKOUT_ID")
        if name == "finish":
            command.add_argument(
                "--handoff",
                action="store_true",
                help="finish a peer pass and leave the item queued",
            )
        if name in ("finish", "release"):
            command.add_argument("--note", help="local handoff note")
        elif name == "renew":
            command.add_argument("--minutes", type=int, default=60)
        elif name == "draft":
            add_feedback_options(command)
            command.add_argument("--author")
            command.add_argument("--note")
        else:
            command.add_argument("draft_id", metavar="DRAFT_ID")


def run(args):
    from . import draft_checks, review_context, review_events
    from ._draft_github import PollUnavailable
    from .drafts import open_store
    from .review_feed import observe, repository

    with open_store(args.store) as store:
        manager = store.reviews
        if args.action == "link":
            from ._draft_github import Target

            related = Target.parse(args.url)
            item = manager.show(args.repo, args.number)
            if related.kind == "issue" or related.url == item["target"]:
                raise ValueError("link another existing issue or PR")
            with store.db:
                store.db.execute(
                    "INSERT OR REPLACE INTO review_links VALUES(?,?,?)",
                    (item["target"], related.url, args.note),
                )
            return manager.show(args.repo, args.number)["links"]
        if args.action == "policy":
            repo = repository(args.repo)
            return (
                draft_checks.save_policy(
                    store.db, repo, json.loads(args.file.read_text(encoding="utf-8"))
                )
                if args.file
                else draft_checks.policy(store.db, repo)
            )
        if args.action == "events":
            return review_events.read(
                store.db, repository(args.repo), args.since_seq, args.limit, args.actionable
            )
        if args.action == "context":
            return review_context.packet(store, args)
        if args.action == "observe":
            if args.interval is not None and args.interval < 1:
                raise ValueError("--interval must be a positive number of seconds")
            since = args.since
            backoff = 1
            while True:
                try:
                    result = observe(
                        manager, args.repo, since=since, authenticated=args.auth, include_ci=args.ci
                    )
                except (PollUnavailable, OSError) as exc:
                    if args.interval is None:
                        raise
                    delay = max(args.interval, backoff, getattr(exc, "retry_after", 0))
                    print(
                        f"reposition: {exc}; retrying observation in {delay}s",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(delay)
                    backoff = min(900, max(backoff, args.interval) * 2)
                    continue
                backoff = 1
                if args.interval is None:
                    return result
                print(json.dumps(result), flush=True)
                time.sleep(args.interval)
                since = None
        if args.action == "queue":
            return manager.queue(args.repo, args.all)
        if args.action == "show":
            return manager.show(args.repo, args.number)
        if args.action == "checkout":
            return manager.checkout(
                args.repo, args.number, args.reviewer or getpass.getuser(), args.minutes
            )
        if args.action == "renew":
            return manager.renew(args.checkout, args.minutes)
        if args.action == "draft":
            return store.create(
                None,
                None,
                read_body(args) or "",
                args.commit,
                checkout=args.checkout,
                review_event=args.review_event,
                author=args.author,
                note=args.note,
            )
        if args.action == "attach":
            return store.attach(args.checkout, args.draft_id)
        return manager.end(
            args.checkout,
            complete=args.action == "finish",
            note=args.note,
            handoff=getattr(args, "handoff", False),
        )
