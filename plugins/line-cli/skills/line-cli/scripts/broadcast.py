#!/usr/bin/env python3
"""broadcast - send one message to many LINE chats, safely (dry run by default).

Usage
  broadcast.py --recipients FILE (--text TEXT | --stdin) [--file PATH] [--allow-non-e2ee]  # dry run
  broadcast.py --recipients FILE (--text TEXT | --stdin) [--file PATH] --yes --plan HASH
  (--plan is the `plan` value of the dry run and is required with --yes)

FILE has one chat name or full chat ID per line; blank lines and lines starting with `#` are
ignored. The message is TEXT (or stdin), optionally followed by a file attachment: LINE's `send`
takes either text or a file, so with both the text goes first and the file second.

--file is checked by linecore/attach.py (secrets, the archive, links and, if configured,
`[attachments] allowed_dirs`), and what is sent is a private copy of the bytes that were hashed
for the plan.

Without --yes nothing is sent: every recipient is resolved and the result is printed. A recipient
only counts as resolved with an exact name match from a complete lookup or a full chat ID; partial
names, incomplete lookups (use the full ID), several matches and no match are listed under
`unresolved` and the exit code is not 0. With --yes the messages are sent one after another with a
pause between recipients. The first failure stops the run, nothing is ever retried, and every
recipient is reported as sent, failed or not_attempted.

Every send carries `--require-e2ee`: a chat without end-to-end encryption fails with
`encryption_required` and nothing is sent to it. `--allow-non-e2ee` (part of the plan) drops that
guard so LINE's HTTPS/TLS fallback is used, which LINE can read.

Exit codes
  0  dry run: all recipients resolved / --yes: everything was sent
  1  a send failed (see `results`; later recipients were not attempted), `line` could not look
     a recipient up, or the attachment's temporary copy could not be written (nothing sent)
  2  usage error (bad file, empty or too long text, ...) or a refused attachment
     (`attachment_blocked`)
  3  needs the user: ambiguous, inexact or incomplete recipients, or the plan changed since the
     dry run
  4  every unresolved recipient matched nothing
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

if sys.version_info < (3, 11):  # noqa: UP036 - friendly message instead of an ImportError
    sys.exit("This script needs Python 3.11 or newer (found " + sys.version.split()[0] + ").")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from linecore import attach, runner, sendplan  # noqa: E402
from linecore.config import Config, load_config_safe  # noqa: E402
from linecore.plan import plan_digest  # noqa: E402

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_DECIDE, EXIT_NOT_FOUND = 0, 1, 2, 3, 4

DEFAULT_DELAY = 3.0  # seconds between recipients; keeps clear of LINE's rate limits
DEFAULT_MAX_RECIPIENTS = 50
MAX_TEXT_UNITS = 10_000  # upstream limit, in UTF-16 code units

_sleep = time.sleep  # indirection so tests can run without waiting


# ---------------------------------------------------------------- input


def read_recipients(path: Path) -> list[str]:
    """Names / IDs from the list file, in order. Blank lines and `#` comment lines are skipped."""
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    out: list[str] = []
    for raw in lines:
        entry = raw.strip()
        if entry and not entry.startswith("#"):
            out.append(entry)
    return out


def utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@dataclass(frozen=True)
class Message:
    text: str | None
    file: Path | None
    allow_non_e2ee: bool = False  # False: every send carries --require-e2ee
    attachment: attach.Attachment | None = None  # facts about `file`, from attach.inspect

    def steps(self) -> list[str]:
        return [name for name, present in (("text", self.text), ("file", self.file)) if present]


def plan_hash(chat_ids: list[str], message: Message) -> str:
    """Fingerprint of exactly what a --yes run would send and to whom (order matters).

    An attachment counts by path, size and the SHA-256 of its bytes, so a file edited after the
    dry run changes the plan.
    """
    payload = {
        "ids": chat_ids,
        "text": message.text,
        "file": str(message.file) if message.file else None,
        "file_size": message.attachment.size if message.attachment else None,
        "file_sha256": message.attachment.sha256 if message.attachment else None,
    }
    if message.allow_non_e2ee:
        payload["allow_non_e2ee"] = True
    return plan_digest(payload)


# ---------------------------------------------------------------- resolving


def resolve_recipients(entries: list[str], config: Config) -> dict[str, Any]:
    """Resolve every entry with lineq's chat resolution.

    Returns ``{resolved: [...], unresolved: [...], duplicates: [...]}``. Stricter than lineq for a
    bulk send: only an exact name match from a complete lookup, or a full ID, is accepted. A lone
    partial match is ``inexact``; a name whose lookup was incomplete (a search failed, so another
    chat with that name may be hiding) is ``incomplete``, also when nothing was found: the user
    fixes the list instead of trusting a guess, and a full chat ID always resolves.
    """
    from lineq import resolve_name  # same folder; imported late to keep --help fast

    resolved: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for entry in entries:
        payload, _code = resolve_name(entry, config=config)
        status = payload.get("status")
        if status == "resolved" and payload.get("matched_by") != "substring":
            chat_id = payload["id"]
            if chat_id in seen:
                duplicates.append({"query": entry, "id": chat_id, "same_as": seen[chat_id]})
                continue
            seen[chat_id] = entry
            row: dict[str, Any] = {
                "query": entry,
                "id": chat_id,
                "name": payload.get("name") or None,
                "type": payload.get("type"),
            }
            resolved.append(row)
            continue
        if status == "incomplete":  # a search failed: another chat with this name could be hiding
            kind = "incomplete"
        elif status == "resolved":  # a single partial-name hit: not good enough for a bulk send
            kind = "inexact"
        else:
            kinds = {"ambiguous": "ambiguous", "candidates": "inexact", "not_found": "not_found"}
            kind = kinds.get(status or "", "error")
        item: dict[str, Any] = {"query": entry, "status": kind}
        candidates = [
            {"id": c["id"], "name": c.get("name"), "type": c.get("type")}
            for c in payload.get("candidates", [])
        ]
        if candidates:
            item["candidates"] = candidates
        if payload.get("error"):
            item["error"] = payload["error"]
        if payload.get("failed_searches"):
            item["failed_searches"] = payload["failed_searches"]
        if kind == "incomplete":
            item["message"] = (
                "The chat search was incomplete (a lookup failed), so another chat with this name "
                "could exist. Use the full chat ID of the intended chat (see candidates, if any), "
                "or dry-run again in a moment if the failure was temporary."
            )
        unresolved.append(item)
    return {"resolved": resolved, "unresolved": unresolved, "duplicates": duplicates}


# ---------------------------------------------------------------- what the human sees


def check_names(resolved: list[dict[str, Any]], config: Config) -> None:
    """Dry run only: add the name behind every recipient given as a bare ID, or say it is unknown.

    A full ID stays valid without a name. Once `line` cannot be reached, the others are not asked.
    """
    failure: dict[str, Any] | None = None
    for row in resolved:
        if row["name"]:  # found by its exact name
            row.update(name_status="resolved", name_source="line")
            continue
        if failure is None:
            row.update(sendplan.recipient_name(row["id"], config))
            error = row.get("error") or {}
            kind = str(error.get("kind"))
            if kind in runner.TRANSIENT_KINDS | sendplan.FATAL_KINDS or kind.startswith("storage_"):
                failure = error
        else:
            row.update(name_status="lookup_failed", name_source=None, error=failure)


def describe(message: Message, resolved: list[dict[str, Any]]) -> dict[str, Any]:
    """``display`` (show it unchanged), ``hidden_characters`` and ``warnings`` of a dry run."""
    warnings = [
        f"the name of {row['id']} could not be verified: the user must recognise the full chat ID"
        for row in resolved
        if row["name_status"] != "resolved"
    ]
    out = [f"To:         {len(resolved)} recipient(s), in this order"]
    for number, row in enumerate(resolved, 1):
        name = sendplan.render_name(row["name"], row["name_status"], row["name_source"])
        out.append(f"{number:>4}. [{row['type']}] {name} {row['id']}")
    if message.allow_non_e2ee:
        out.append(
            "Encryption: NOT required - LINE can read this message in every chat without "
            "end-to-end encryption"
        )
    hidden: list[dict[str, Any]] = []
    if message.text is not None:
        facts = sendplan.text_facts(message.text)
        hidden = facts["hidden_characters"]
        listed, unknown = sendplan.split_hidden(facts)
        if listed:
            warnings.append("the text contains hidden characters, shown as <U+...>")
        if unknown:
            warnings.append(f"{unknown} in the text {sendplan.MAYBE_EMOJI}; shown as <U+...>")
        out += sendplan.render_text(facts)
    if message.attachment:
        path = str(message.attachment.path)
        known = "".join(c for c in path if not sendplan.maybe_new_emoji(c))
        if sendplan.visible(known, one_line=True) != known:
            warnings.append("the file's path contains hidden characters, shown as <U+...>")
        if known != path:
            warnings.append(
                f"a character in the file's path {sendplan.MAYBE_EMOJI}; shown as <U+...>"
            )
        out += sendplan.render_attachment(
            path, "file", message.attachment.size, message.attachment.sha256
        )
    return {"display": "\n".join(out), "hidden_characters": hidden, "warnings": warnings}


# ---------------------------------------------------------------- sending


def _send_one(chat_id: str, message: Message, config: Config) -> dict[str, Any]:
    """Send text then file to one chat. Never retries. Returns ``{status, ...}``."""
    delivered: list[str] = []
    policy = [] if message.allow_non_e2ee else ["--require-e2ee"]
    for step in message.steps():
        if step == "text":
            result = runner.run_line(
                ["send", chat_id, "--stdin", "--json", *policy],
                stdin_text=message.text,
                config=config,
            )
        else:
            result = runner.run_line(
                ["send", chat_id, "--file", str(message.file), "--json", *policy], config=config
            )
        if not result.ok:
            error = result.error.to_dict() if result.error else {"kind": "error"}
            out: dict[str, Any] = {
                "status": "failed",
                "delivered": delivered,
                "failed_step": step,
                "error": error,
                "may_have_been_delivered": runner.may_have_been_delivered(result.error),
            }
            return out
        delivered.append(step)
    return {"status": "sent", "delivered": delivered}


def send_all(
    recipients: list[dict[str, Any]], message: Message, config: Config, *, delay: float
) -> list[dict[str, Any]]:
    """Sequential send; stops at the first failure; the rest are ``not_attempted``."""
    results: list[dict[str, Any]] = []
    stopped = False
    for index, rec in enumerate(recipients):
        base = {"query": rec["query"], "id": rec["id"], "name": rec.get("name")}
        if stopped:
            results.append({**base, "status": "not_attempted"})
            continue
        if index and delay > 0:
            _sleep(delay)
        outcome = _send_one(rec["id"], message, config)
        results.append({**base, **outcome})
        if outcome["status"] != "sent":
            stopped = True
            runner.log(
                f"stopped: sending to recipient {index + 1} of {len(recipients)} failed "
                f"({outcome['error'].get('kind')}); the rest were not attempted"
            )
    return results


def summarize(results: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"sent": 0, "failed": 0, "not_attempted": 0}
    for row in results:
        counts[row["status"]] += 1
    return counts


# ---------------------------------------------------------------- command line


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="broadcast.py",
        description="Send one message to many LINE chats. Dry run unless --yes is given.",
        epilog="Exit codes: 0 ok, 1 send failed, 2 usage, 3 needs the user, 4 nothing matched.",
    )
    parser.add_argument(
        "--recipients",
        required=True,
        metavar="FILE",
        help="file with one chat name or full chat ID per line (# comments, blank lines ignored)",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--text", help="message text")
    source.add_argument("--stdin", action="store_true", help="read the message text from stdin")
    parser.add_argument("--file", metavar="PATH", help="also send this file (up to 20 MiB)")
    parser.add_argument(
        "--allow-non-e2ee",
        action="store_true",
        help="do not pass --require-e2ee: chats without end-to-end encryption get the message "
        "over HTTPS/TLS, which LINE can read (only after the user explicitly accepted that)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        metavar="SECONDS",
        help=f"pause between recipients (default {DEFAULT_DELAY:g})",
    )
    parser.add_argument(
        "--max-recipients",
        type=int,
        default=DEFAULT_MAX_RECIPIENTS,
        metavar="N",
        help=f"refuse longer lists (default {DEFAULT_MAX_RECIPIENTS})",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="the user approved this exact list and text: actually send",
    )
    parser.add_argument(
        "--plan",
        metavar="HASH",
        help="`plan` value from the dry run; REQUIRED with --yes (refused if anything changed)",
    )
    parser.add_argument("--json", action="store_true", help="accepted for symmetry; always JSON")
    return parser


def _usage_error(message: str) -> int:
    runner.emit({"status": "error", "error": {"kind": "usage", "message": message}})
    return EXIT_USAGE


def _load_message(
    args: argparse.Namespace, config: Config, config_error: str | None
) -> tuple[Message | None, str | None]:
    """``(message, None)`` or ``(None, problem)``; a refused file raises AttachmentError."""
    text: str | None = args.text
    if args.stdin:
        text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    if text is not None:
        text = text.rstrip("\r\n")  # a heredoc adds a final newline; it is not part of the message
        if not text.strip():
            return None, "the message text is empty"
        if utf16_units(text) > MAX_TEXT_UNITS:
            return None, f"the text is longer than {MAX_TEXT_UNITS} UTF-16 units (LINE's limit)"
    attachment: attach.Attachment | None = None
    if args.file is not None:
        attachment = attach.inspect(args.file, config, config_error=config_error)
    file = attachment.path if attachment else None
    if text is None and file is None:
        return None, "give the message with --text or --stdin (and/or --file)"
    return Message(text, file, args.allow_non_e2ee, attachment), None


def main(argv: list[str] | None = None) -> int:
    runner.configure_stdio()
    args = build_parser().parse_args(argv)
    if args.delay < 0 or args.max_recipients < 1:
        return _usage_error("--delay must be >= 0 and --max-recipients >= 1")
    if args.yes and not args.plan:
        return _usage_error(
            "--yes needs --plan HASH: run the dry run first, show it to the user, and pass the "
            "`plan` value of that dry run"
        )

    list_path = Path(args.recipients).expanduser()
    try:
        entries = read_recipients(list_path)
    except (OSError, UnicodeDecodeError) as exc:
        return _usage_error(f"cannot read the recipient list {list_path}: {exc}")
    if not entries:
        return _usage_error("the recipient list is empty")
    if len(entries) > args.max_recipients:
        return _usage_error(
            f"{len(entries)} recipients is more than --max-recipients {args.max_recipients}; "
            "sending to many chats at once can get an account restricted. Split the list or "
            "raise the limit on purpose."
        )
    config, config_error = load_config_safe()
    if config_error:
        runner.log(f"warning: {config_error}")
    if args.file is not None:  # an ignored key may have been meant to restrict attachments
        for warning in config.warnings:
            runner.log(f"warning: {warning}")
    try:
        message, problem = _load_message(args, config, config_error)
    except attach.AttachmentError as exc:
        runner.emit({"status": "error", "error": exc.to_dict()})
        return EXIT_USAGE
    if message is None:
        return _usage_error(problem or "no message")

    found = resolve_recipients(entries, config)
    resolved, unresolved = found["resolved"], found["unresolved"]
    ids = [r["id"] for r in resolved]
    plan = plan_hash(ids, message)
    report: dict[str, Any] = {
        "mode": "send" if args.yes else "dry_run",
        "text": message.text,
        "file": (
            {
                "path": str(message.file),
                "bytes": message.attachment.size,
                "sha256": message.attachment.sha256,
            }
            if message.attachment
            else None
        ),
        "steps_per_recipient": message.steps(),
        "require_e2ee": not message.allow_non_e2ee,
        "delay_seconds": args.delay,
        "recipients": resolved,
        "unresolved": unresolved,
        "duplicates": found["duplicates"],
        "plan": plan,
    }

    if not args.yes:
        check_names(resolved, config)
        report.update(describe(message, resolved))

    if unresolved:
        report["sent"] = False
        report["message"] = (
            "Some recipients are not resolved, so nothing was sent. Ask the user to fix the list "
            "(use an exact name or the full chat ID), then dry-run again."
        )
        runner.emit(report)
        kinds = {u["status"] for u in unresolved}
        if "error" in kinds:  # `line` itself failed while looking up (not logged in, offline...)
            return EXIT_FAIL
        return EXIT_NOT_FOUND if kinds == {"not_found"} else EXIT_DECIDE
    if not resolved:
        return _usage_error("no recipients")

    if not args.yes:
        report["sent"] = False
        report["message"] = (
            "Dry run: nothing was sent. Show the user `display` unchanged and any warnings, and "
            f"only after an explicit yes run again with --yes --plan {plan}."
        )
        runner.emit(report)
        return EXIT_OK

    if args.plan != plan:
        report["sent"] = False
        report["message"] = (
            f"The recipients or the message changed since the dry run (plan {args.plan} vs "
            f"{plan}), so nothing was sent. Show the user the new dry run and ask again."
        )
        runner.emit(report)
        return EXIT_DECIDE

    if message.attachment is None:
        results = send_all(resolved, message, config, delay=args.delay)
    else:
        try:  # every recipient gets the bytes the plan was checked against
            with attach.staged(message.attachment) as copy:
                approved = replace(message, file=copy)
                results = send_all(resolved, approved, config, delay=args.delay)
        except attach.AttachmentError as exc:  # the copy was not written: nothing sent
            runner.emit({"status": "error", "sent": False, "error": exc.to_dict()})
            return EXIT_FAIL
    counts = summarize(results)
    report.update(
        {
            "sent": counts["failed"] == 0 and counts["not_attempted"] == 0,
            "results": results,
            "summary": counts,
        }
    )
    if counts["failed"]:
        report["message"] = (
            "The run stopped at the first failure; nothing was retried. Tell the user who "
            "received the message (status sent), who failed and whether the failed one may "
            "still have been delivered, and who was not attempted. Do not run it again "
            "automatically: only send to the not_attempted recipients after the user says so."
        )
    runner.emit(report)
    return EXIT_FAIL if counts["failed"] else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
