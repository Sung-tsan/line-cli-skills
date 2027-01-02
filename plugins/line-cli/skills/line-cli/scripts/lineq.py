#!/usr/bin/env python3
"""lineq - thin, safe wrapper around the `line` CLI. JSON on stdout, diagnostics on stderr.

Subcommands
  resolve NAME            Turn a chat/contact name into a full ID (or a candidate list).
  run [opts] -- LINE_ARGS Run `line LINE_ARGS` and return {ok, exit_code, data, error}.

`run -- send ...` never sends: it is a dry run that prints a `preview` for the user and a single-use
`plan`. The same command with `run --yes --plan HASH` sends once, and only if nothing changed.
react, unsend, read, invites accept|reject and contacts block|unblock work the same way.

Exit codes
  0  success (resolve: both searches succeeded with exactly one exact or substring match;
     run: line succeeded or partial result)
  1  `line` failed or could not be run (see "error"), or no plan could be issued
  2  usage error
  3  needs a decision: resolve found several/inexact matches or its lookup was incomplete (a
     search failed, so nothing is picked), or run needs --yes; with a plan: the dry run is
     waiting for the user, or the plan does not match, is older than 24 hours or was already used
     (nothing sent or done)
  4  resolve: nothing matched
"""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any

if sys.version_info < (3, 11):  # noqa: UP036 - friendly message instead of an ImportError
    sys.exit("This script needs Python 3.11 or newer (found " + sys.version.split()[0] + ").")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from linecore import actionplan, attach, chatlist, runner, sendplan  # noqa: E402
from linecore.config import Config, load_config_safe  # noqa: E402

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_DECIDE, EXIT_NOT_FOUND = 0, 1, 2, 3, 4

FULL_ID = re.compile(r"^(?:[uUcCrR][A-Za-z0-9_-]{43}|[ucr][0-9a-f]{32})$")
KIND_BY_PREFIX = {"u": "direct", "c": "group", "r": "room"}
# One extra round for searches still busy after run_line's own retries (waits via runner._sleep).
RESOLVE_BUSY_WAIT = 5.0


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").casefold().strip()


def id_kind(chat_id: str) -> str:
    return KIND_BY_PREFIX.get(chat_id[:1].lower(), "unknown")


def _error_dict(err: runner.ErrorInfo | None) -> dict[str, Any] | None:
    return err.to_dict() if err else None


# ------------------------------------------------------------------ resolve


def _collect(result: runner.LineResult, source: str) -> list[dict[str, Any]]:
    rows = result.data if isinstance(result.data, list) else []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if source == "chats":
            cid, name = row.get("id"), row.get("name") or ""
            extra = {"unread_count": row.get("unread_count"), "updated_at": row.get("updated_at")}
        else:
            cid = row.get("mid")
            name = row.get("displayNameOverridden") or row.get("displayName") or ""
            extra = {}
        if not isinstance(cid, str) or not cid:
            continue
        out.append({"id": cid, "name": name, "source": source, **extra})
    return out


def _failure_kind(result: runner.LineResult) -> str | None:
    """Why this search cannot be trusted to have returned every match, or None when it can."""
    if not result.ok:
        return result.error.kind if result.error else "error"
    if not isinstance(result.data, list):
        return "bad_output"
    return "partial" if result.partial else None


def resolve_name(
    name: str, *, config=None, binary: str | None = None
) -> tuple[dict[str, Any], int]:
    """Resolve NAME to a chat/contact ID using `chats --search` and `contacts --search`.

    Plain `chats --json` has no names (legacy ID-only format), so we always search.
    """
    query = name.strip()
    if not query:
        return {
            "status": "error",
            "error": {"kind": "usage", "message": "NAME is empty"},
        }, EXIT_USAGE

    bare = query[3:] if query.startswith("id:") else query
    if FULL_ID.match(bare):
        return (
            {
                "status": "resolved",
                "query": name,
                "id": bare,
                "name": None,
                "type": id_kind(bare),
                "note": "input already looks like a full ID; not looked up",
                "candidates": [],
            },
            EXIT_OK,
        )

    searches = {
        "chats": ["chats", "--search", query, "--json"],
        "contacts": ["contacts", "--search", query, "--json"],
    }
    results = {
        source: runner.run_lookup(argv, config=config, binary=binary)
        for source, argv in searches.items()
    }
    # A briefly held session lock must not turn into an active-only search: wait once, retry.
    busy = [s for s, r in results.items() if not r.ok and _failure_kind(r) == "busy"]
    if busy:
        runner._sleep(RESOLVE_BUSY_WAIT)
        for source in busy:
            results[source] = runner.run_lookup(searches[source], config=config, binary=binary)
    # Noted before the fallback below replaces a failed chats result with an ok one.
    lost: dict[str, dict[str, Any]] = {
        source: {"source": source, "kind": kind}
        for source, result in results.items()
        if (kind := _failure_kind(result))
    }

    warnings: list[str] = []
    fallback_rows: list[dict[str, Any]] | None = None
    if not results["chats"].ok:
        # `chats --search` names ALL chats (incl. inactive) in batches; one bad batch fails it.
        listed, listing = chatlist.fetch_active_chats(config=config, binary=binary)
        if listing.ok:
            fallback_rows = chatlist.search_rows(listed, query)
            results["chats"] = runner.LineResult(
                ok=True,
                exit_code=0,
                data=[
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "unread_count": r["unread"],
                    }
                    for r in fallback_rows
                ],
                command=results["chats"].command,
            )
            warnings.append(chatlist.fallback_warning(lost["chats"]["kind"]))
            lost["chats"]["active_only"] = True
    failures = {s: r for s, r in results.items() if not r.ok}
    if len(failures) == len(results):
        first = next(iter(failures.values()))
        return (
            {
                "status": "error",
                "query": name,
                "error": _error_dict(first.error),
                "candidates": [],
            },
            EXIT_FAIL,
        )
    for source, res in failures.items():
        warnings.append(
            f"`{source} --search` failed ({res.error.kind if res.error else 'error'}); "
            "results may be incomplete"
        )
    for res in results.values():
        warnings.extend(res.warnings)

    merged: dict[str, dict[str, Any]] = {}
    for source, res in results.items():
        if not res.ok:
            continue
        for row in _collect(res, source):
            entry = merged.setdefault(
                row["id"],
                {"id": row["id"], "name": row["name"], "type": id_kind(row["id"]), "sources": []},
            )
            if not entry["name"] and row["name"]:
                entry["name"] = row["name"]
            if row["source"] not in entry["sources"]:
                entry["sources"].append(row["source"])
            for key in ("unread_count", "updated_at"):
                if row.get(key) is not None:
                    entry[key] = row[key]

    wanted = _norm(query)
    exact = [c for c in merged.values() if _norm(c["name"]) == wanted]
    candidates = sorted(
        merged.values(), key=lambda c: (_norm(c["name"]) != wanted, -(c.get("updated_at") or 0))
    )

    base: dict[str, Any] = {"query": name, "candidates": candidates}
    if warnings:
        base["warnings"] = warnings
    suffix = ""
    if lost:
        base["incomplete"] = True
        base["failed_searches"] = list(lost.values())
        suffix = " The search was incomplete, so this list may be missing chats."
    # With a search missing, a lone hit (or none) proves nothing: never pick it, never "not found".
    if lost and (len(exact) == 1 or (not exact and len(candidates) <= 1)):
        return {
            **base,
            "status": "incomplete",
            "retryable": any(f["kind"] in runner.TRANSIENT_KINDS for f in lost.values()),
            "message": "The lookup was incomplete (a search failed), so nothing was picked: other "
            "chats with this name may exist. If retryable is true, run resolve again shortly; "
            "otherwise show the candidates to the user and use the full chat ID they choose. "
            "Never pick one yourself.",
        }, EXIT_DECIDE
    if len(exact) == 1:
        only = exact[0]
        return {
            **base,
            "status": "resolved",
            "id": only["id"],
            "name": only["name"],
            "type": only["type"],
        }, EXIT_OK
    if not exact and len(candidates) == 1:
        # a single substring hit: nothing to choose from, so do not make the user pick
        only = candidates[0]
        return {
            **base,
            "status": "resolved",
            "matched_by": "substring",
            "id": only["id"],
            "name": only["name"],
            "type": only["type"],
        }, EXIT_OK
    if len(exact) > 1:
        return {
            **base,
            "status": "ambiguous",
            "message": f"{len(exact)} chats or contacts have exactly that name; ask the user "
            f"which one and use its full ID.{suffix}",
        }, EXIT_DECIDE
    if candidates:
        return {
            **base,
            "status": "candidates",
            "message": "No exact match, but these names contain the text. Ask the user to "
            f"pick one and use its full ID.{suffix}",
        }, EXIT_DECIDE
    return {
        **base,
        "status": "not_found",
        "message": "No chat or contact name contains that text.",
    }, EXIT_NOT_FOUND


# ------------------------------------------------------------------ run


def _wants_stdout_bytes(line_args: list[str]) -> bool:
    for i, arg in enumerate(line_args):
        if re.fullmatch(r"--?output=-", arg):
            return True
        if re.fullmatch(r"--?output", arg) and line_args[i + 1 : i + 2] == ["-"]:
            return True
    return False


def _guard(line_args: list[str], yes: bool) -> dict[str, Any] | None:
    """Return an error payload when the request must not run, else None."""
    if not line_args:
        return {
            "kind": "usage",
            "message": "no line arguments given after `--`",
            "retryable": False,
        }
    command_args = runner.split_global(line_args)[1]
    if not command_args:
        return {
            "kind": "usage",
            "message": "no line command given after the global options",
            "retryable": False,
        }
    command = command_args[0]
    if command == "login":
        return {
            "kind": "usage",
            "message": "login is interactive; use login.py (it opens a terminal for the user)",
            "retryable": False,
        }
    if command == "watch" and not any(
        re.fullmatch(r"--?(timeout|limit)(=.*)?", a) for a in command_args[1:]
    ):
        return {
            "kind": "usage",
            "message": "watch never ends on its own; pass --timeout DURATION and/or --limit N",
            "retryable": False,
        }
    if command == "download" and _wants_stdout_bytes(line_args):
        return {
            "kind": "usage",
            "message": "binary stdout (--output -) is not supported through lineq; use a file path",
            "retryable": False,
        }
    if runner.is_mutation(line_args) and not yes:
        return {
            "kind": "confirmation_required",
            "message": "this command changes state (logout/update/auth migrate or unknown); ask "
            "the user, then rerun with --yes",
            "retryable": False,
        }
    return None


def with_e2ee_policy(line_args: list[str], *, allow_non_e2ee: bool) -> list[str]:
    """Add ``--require-e2ee`` to ``send`` unless the user accepted a non-E2EE send.

    Since v0.5.0 `line send` silently falls back to HTTPS/TLS when LINE reports that a chat has
    no end-to-end encryption, and LINE can then read the content. The skill blocks that by default.
    """
    command_args = runner.split_global(line_args)[1]
    if not command_args or command_args[0] != "send" or allow_non_e2ee:
        return line_args
    if runner._flag_true(command_args[1:], "require-e2ee"):
        return line_args
    return [*line_args, "--require-e2ee"]  # line wants options after the chat


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lineq.py",
        description=(__doc__ or "").split("\n\n")[0],
        epilog="Exit codes: 0 ok, 1 failure, 2 usage, 3 needs decision/confirmation or the lookup "
        "was incomplete, 4 not found.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    res = sub.add_parser("resolve", help="resolve a chat/contact name to an ID")
    res.add_argument("name", metavar="NAME")

    run = sub.add_parser(
        "run",
        help="run `line` with the given arguments",
        description="Usage: lineq.py run [options] -- LINE_ARGS...",
    )
    run.add_argument(
        "--timeout", type=float, default=None, help="seconds (default depends on command)"
    )
    run.add_argument(
        "--stdin",
        action="store_true",
        help="forward this process's stdin to line (`send --stdin` does it by itself)",
    )
    run.add_argument(
        "--yes",
        action="store_true",
        help="the user has approved this state-changing command (all but logout, update and "
        "auth migrate also need --plan)",
    )
    run.add_argument(
        "--plan",
        metavar="HASH",
        help="`plan` value from the dry run (send, react, unsend, read, invites accept|reject, "
        "contacts block|unblock); REQUIRED with --yes, works once and for 24 hours, refused if "
        "anything changed",
    )
    run.add_argument(
        "--allow-non-e2ee",
        action="store_true",
        help="send: drop the default --require-e2ee (LINE can read non-E2EE content); "
        "only after the user explicitly accepted that",
    )
    run.add_argument(
        "--max-attempts",
        type=int,
        default=None,
        help="reads only: attempts on a busy session (default 3); mutations always 1",
    )
    run.add_argument("line_args", nargs=argparse.REMAINDER, metavar="-- LINE_ARGS")
    return parser


def _refuse(word: str, error: dict[str, Any], code: int, **extra: Any) -> int:
    """``word``: "sent" for send, "done" for the other writes; also the key that says it is not."""
    runner.emit(
        {
            "ok": False,
            "exit_code": None,
            "data": None,
            "error": {**error, "retryable": error.get("retryable", False)},
            word: False,
            **extra,
        }
    )
    return code


def _check_plan_flags(args: argparse.Namespace, word: str) -> int | None:
    """Exit code when --yes and --plan do not belong together, else None."""
    if args.yes and not args.plan:
        message = (
            "this command with --yes needs --plan HASH: run it without --yes first, show the user "
            "preview.display, and after an explicit yes pass its `plan`"
        )
    elif args.plan is not None and not args.yes:
        message = "--plan needs --yes; leave both out for a new dry run"
    else:
        return None
    return _refuse(word, {"kind": "usage", "message": message}, EXIT_USAGE)


def _finish_dry_run(
    word: str, request: sendplan.Plannable, preview: sendplan.Preview, warnings: list[str]
) -> int:
    if preview.data is None:
        return _refuse(
            word, preview.error or {"kind": "error"}, EXIT_FAIL, mode="dry_run", warnings=warnings
        )
    plan = sendplan.new_plan(request)
    return _refuse(
        word,
        {
            "kind": "confirmation_required",
            "message": f"Dry run: nothing was {word}. Show the user preview.display unchanged and "
            "any warnings. Only after an explicit yes to exactly that, run the same command "
            f"with `run --yes --plan {plan}`. The plan works for one attempt, within "
            f"{sendplan.PLAN_LIFETIME // 3600} hours.",
        },
        EXIT_DECIDE,
        mode="dry_run",
        preview=preview.data,
        plan=plan,
        warnings=warnings,
    )


def _check_plan(word: str, request: sendplan.Plannable, plan: str) -> int | None:
    """Exit code when the plan does not approve this request now, else None."""
    if not sendplan.plan_matches(request, plan):
        return _refuse(
            word,
            {
                "kind": "plan_mismatch",
                "message": "The chat, the content or an option differs from the approved dry run, "
                f"so nothing was {word}. Run a new dry run, show the user the new preview and ask "
                "again.",
            },
            EXIT_DECIDE,
            given_plan=plan,
        )
    expired = sendplan.plan_expired(plan)
    if expired and sendplan.plan_used(plan):  # its attempt matters more than its age
        return _refuse_used(word, plan)
    if expired:
        return _refuse(
            word,
            {
                "kind": "plan_expired",
                "message": f"{expired}, so its plan is no longer valid and nothing was {word}. Run "
                "the dry run again and show the user the new preview.",
            },
            EXIT_DECIDE,
            given_plan=plan,
        )
    return None


def _refuse_used(word: str, plan: str) -> int:
    earlier = "been delivered" if word == "sent" else "taken effect"
    return _refuse(
        word,
        {
            "kind": "plan_used",
            "message": f"This plan was already used for an attempt, so nothing was {word} this "
            f"time. The earlier attempt may have {earlier}: read the chat's latest messages "
            "first. Another attempt needs a new dry run and a new yes.",
        },
        EXIT_DECIDE,
        given_plan=plan,
    )


def _claim(word: str, plan: str) -> int | None:
    """Mark the plan as used. Exit code when it cannot be, else None: go ahead, once."""
    try:
        claimed = sendplan.claim_plan(plan)
    except OSError as exc:
        return _refuse(
            word,
            {
                "kind": "plan_not_recorded",
                "message": f"The plan could not be marked as used ({exc}), so nothing was {word}. "
                f"Check that {sendplan.used_plans_dir()} is writable, then start with a new dry "
                "run.",
            },
            EXIT_FAIL,
        )
    return None if claimed else _refuse_used(word, plan)


def run_send(
    args: argparse.Namespace, line_args: list[str], config: Config, config_error: str | None
) -> int:
    """The only way lineq sends: dry run (preview and plan), then one approved, matching attempt."""
    if (code := _check_plan_flags(args, "sent")) is not None:
        return code
    try:
        parsed = sendplan.parse_send_args(line_args)
        if args.stdin and parsed.source != "stdin":
            raise sendplan.SendUsageError("lineq's --stdin needs `--stdin` in the send arguments")
        if parsed.source in ("file", "image"):  # an ignored key may have been meant to restrict it
            for warning in config.warnings:
                runner.log(f"warning: {warning}")
        request = sendplan.load_request(
            parsed, config, config_error=config_error, allow_non_e2ee=args.allow_non_e2ee
        )
    except sendplan.SendUsageError as exc:
        return _refuse("sent", {"kind": "usage", "message": str(exc)}, EXIT_USAGE)
    except attach.AttachmentError as exc:
        return _refuse("sent", exc.to_dict(), EXIT_USAGE)

    if not args.yes:
        preview = sendplan.build_preview(request, config)
        warnings = ([config_error] if config_error else []) + preview.warnings
        return _finish_dry_run("sent", request, preview, warnings)

    if (code := _check_plan("sent", request, args.plan)) is not None:
        return code
    if request.attachment is None:
        return _send_once(args, request, None, config)
    try:
        with attach.staged(request.attachment) as copy:
            return _send_once(args, request, copy, config)
    except attach.AttachmentError as exc:  # the copy was not written: the plan is still unused
        return _refuse("sent", exc.to_dict(), EXIT_FAIL)


def _send_once(
    args: argparse.Namespace, request: sendplan.SendRequest, file: Path | None, config: Config
) -> int:
    if (code := _claim("sent", args.plan)) is not None:
        return code
    argv = with_e2ee_policy(
        sendplan.send_argv(request, file), allow_non_e2ee=not request.require_e2ee
    )
    result = runner.run_line(argv, stdin_text=request.text, timeout=args.timeout, config=config)
    payload = {**result.to_dict(), "plan": args.plan}
    if not result.ok:
        payload["may_have_been_delivered"] = runner.may_have_been_delivered(result.error)
        payload["message"] = (
            "The send failed and was not retried. This plan is used up: another attempt needs a "
            "new dry run and a new yes, after checking the chat's latest messages if "
            "may_have_been_delivered is true."
        )
    runner.emit(payload)
    return EXIT_OK if result.ok else EXIT_FAIL


def run_action(
    args: argparse.Namespace, line_args: list[str], config: Config, config_error: str | None
) -> int:
    """Dry run, then one approved attempt, for every write that reaches other people but send."""
    if (code := _check_plan_flags(args, "done")) is not None:
        return code
    try:
        if args.stdin:
            raise sendplan.SendUsageError("--stdin is only for send")
        action = actionplan.parse_action(line_args)
    except sendplan.SendUsageError as exc:
        return _refuse("done", {"kind": "usage", "message": str(exc)}, EXIT_USAGE)
    if not args.yes:
        preview = actionplan.build_preview(action, config)
        warnings = ([config_error] if config_error else []) + preview.warnings
        return _finish_dry_run("done", action, preview, warnings)
    if (code := _check_plan("done", action, args.plan)) is not None:
        return code
    if (code := _claim("done", args.plan)) is not None:
        return code
    result = runner.run_line(action.argv(), timeout=args.timeout, config=config)
    payload = {**result.to_dict(), "plan": args.plan}
    if not result.ok:
        payload["may_have_taken_effect"] = runner.may_have_been_delivered(result.error)
        payload["message"] = (
            "The action failed and was not retried. This plan is used up: another attempt needs a "
            "new dry run and a new yes, after checking LINE if may_have_taken_effect is true."
        )
    runner.emit(payload)
    return EXIT_OK if result.ok else EXIT_FAIL


def main(argv: list[str] | None = None) -> int:
    runner.configure_stdio()
    args = build_parser().parse_args(argv)
    config, config_error = load_config_safe()
    if config_error:
        runner.log(f"warning: {config_error}")

    if args.cmd == "resolve":
        payload, code = resolve_name(args.name, config=config)
        runner.emit(payload)
        return code

    line_args = list(args.line_args)
    if line_args and line_args[0] == "--":
        line_args = line_args[1:]
    if runner.split_global(line_args)[1][:1] == ["send"]:
        return run_send(args, line_args, config, config_error)
    if actionplan.is_action(line_args):
        return run_action(args, line_args, config, config_error)
    problem = _guard(line_args, args.yes)
    if args.plan is not None and not problem:
        problem = {"kind": "usage", "message": "this command takes no --plan", "retryable": False}
    if problem:
        runner.emit({"ok": False, "exit_code": None, "data": None, "error": problem})
        return EXIT_DECIDE if problem["kind"] == "confirmation_required" else EXIT_USAGE

    stdin_text = sys.stdin.buffer.read().decode("utf-8", errors="replace") if args.stdin else None
    result = runner.run_line(
        line_args,
        stdin_text=stdin_text,
        timeout=args.timeout,
        config=config,
        max_attempts=args.max_attempts,
    )
    runner.emit(result.to_dict())
    return EXIT_OK if result.ok else EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
