"""Preview and single-use approval of one ``line send`` (stdlib only).

A dry run parses the arguments strictly, builds a preview for the human and issues a ``plan``:
``<nonce>-<issue time>-<digest>``, where the digest covers the nonce, the issue time and everything
LINE will receive. The apply step rebuilds the request from the same inputs, compares the digest,
refuses a plan older than PLAN_LIFETIME and claims the plan with an exclusive marker file before
``line`` is called, so one approval gives at most one send attempt.

It stops mistakes, drift and blind repeats. It is not a security boundary: whoever has a shell can
compute a plan or run ``line send`` directly.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import time
import unicodedata
from collections.abc import Sequence, Set
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import attach, names, runner, store
from .config import Config, default_archive_dir
from .plan import plan_digest

MAX_TEXT_UNITS = 10_000  # upstream limit, in UTF-16 code units (same as broadcast.py)
MAX_MENTIONS = 100
REPLY_WINDOW = 100  # newest messages searched for a reply target that is not archived
FIRST_LINE_LIMIT = 200

PLAN_LIFETIME = 24 * 3600  # seconds from the dry run; an unused plan is refused after that
CLOCK_TOLERANCE = 5 * 60  # seconds a plan may seem to come from the future (clock corrections)

PLAN = re.compile(r"([0-9a-f]{8})-([0-9a-f]{8})-[0-9a-f]{12}")  # nonce, issue time, digest
USER_MID = re.compile(r"[uU][A-Za-z0-9_-]{43}|u[0-9a-f]{32}")
GO_DURATION = re.compile(r"0|(?:\d+(?:\.\d+)?(?:ns|us|µs|ms|s|m|h))+")
VALUE_FLAGS = frozenset({"text", "file", "image", "reply-to", "mentions", "timeout"})
BOOL_FLAGS = frozenset({"stdin", "json", "show-ids", "require-e2ee"})

# `line` cannot be used at all, so a preview would only delay the bad news.
FATAL_KINDS = {
    "binary_missing",
    "exec_failed",
    "not_logged_in",
    "session_replaced",
    "authentication_failed",
}

# line-cli v0.9.2: PrepareImage (internal/messaging/images.go:37-88). Encrypted chats take
# these images too (uploadImage, images.go:114-140), so nothing here predicts a refusal.
IMAGE_NOTE = (
    "LINE receives a re-encoded JPEG (at most about 1280x1280 pixels in area, quality 60, metadata "
    "removed, renamed .jpg), so the SHA-256 covers the source file only."
)

_now = time.time  # indirection so tests can move the clock


class SendUsageError(ValueError):
    """The arguments or the message cannot be sent as given."""


# ---------------------------------------------------------------- arguments


@dataclass(frozen=True)
class SendArgs:
    chat_id: str
    source: str  # "text" | "stdin" | "file" | "image"
    value: str | None  # the text or the path; None for stdin
    reply_to: str | None = None
    mentions: str | None = None
    timeout: str | None = None
    show_ids: bool = False
    require_e2ee: bool = False


def read_flags(
    tokens: Sequence[str], value_flags: Set[str], bool_flags: Set[str], command: str
) -> tuple[dict[str, str], list[str]]:
    """``(flags, other arguments)``; anything unknown, repeated or incomplete is refused."""
    flags: dict[str, str] = {}
    others: list[str] = []
    rest = iter(tokens)
    for token in rest:
        if token == "--":
            raise SendUsageError(f"`--` is not accepted inside the {command} arguments")
        if not token.startswith("-") or token == "-":
            others.append(token)
            continue
        match = re.fullmatch(r"--?([a-z][a-z0-9-]*)(?:=(.*))?", token, re.S)
        name, value = (match.group(1), match.group(2)) if match else ("", None)
        if name not in value_flags | bool_flags:
            raise SendUsageError(f"unknown {command} option {token.partition('=')[0]!r}")
        if name in flags:
            raise SendUsageError(f"--{name} is given twice")
        if name in value_flags:
            if value is None:
                value = next(rest, None)
            if value is None:
                raise SendUsageError(f"--{name} needs a value")
        elif value not in (None, "true", "1", "t"):
            raise SendUsageError(f"--{name} takes no value (leave it out to turn it off)")
        flags[name] = value or ""
    return flags, others


def is_message_id(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9]{1,20}", value)) and 0 < int(value) < 2**64


def parse_send_args(line_args: Sequence[str]) -> SendArgs:
    """Read ``send ...`` the way line's own flag parser does, but refuse whatever is not known.

    A value flag takes the next token verbatim. Values are never echoed in an error.
    """
    from lineq import FULL_ID  # same folder; imported late, lineq imports this module

    leading, tokens = runner.split_global(line_args)
    if leading:
        raise SendUsageError("put no global option before `send`: a send cannot run read-only")
    flags, chats = read_flags(tokens[1:], VALUE_FLAGS, BOOL_FLAGS, "send")
    if len(chats) != 1:
        raise SendUsageError("give exactly one chat ID, and quote values that contain spaces")
    chat_id = chats[0].removeprefix("id:")
    if not FULL_ID.fullmatch(chat_id):
        raise SendUsageError(
            "send needs the full chat ID, not a name: run `lineq.py resolve NAME` first"
        )
    sources = [s for s in ("text", "stdin", "file", "image") if s in flags]
    if len(sources) != 1:
        raise SendUsageError("give exactly one of --text, --stdin, --file or --image")
    source = sources[0]
    if "mentions" in flags and source not in ("text", "stdin"):
        raise SendUsageError("--mentions works only with --text or --stdin")
    reply_to = flags.get("reply-to")
    if reply_to is not None:
        if source == "image":
            raise SendUsageError("--image cannot be combined with --reply-to")
        if not is_message_id(reply_to):
            raise SendUsageError("--reply-to needs a numeric message ID")
    timeout = flags.get("timeout")
    if timeout is not None and not GO_DURATION.fullmatch(timeout):
        raise SendUsageError("send --timeout needs a duration such as 30s or 2m")
    return SendArgs(
        chat_id=chat_id,
        source=source,
        value=None if source == "stdin" else flags[source],
        reply_to=reply_to,
        mentions=flags.get("mentions"),
        timeout=timeout,
        show_ids="show-ids" in flags,
        require_e2ee="require-e2ee" in flags,
    )


# ---------------------------------------------------------------- content


@dataclass(frozen=True)
class SendRequest:
    """Everything LINE will receive, read and checked once."""

    args: SendArgs
    kind: str  # "text" | "file" | "image"
    text: str | None
    attachment: attach.Attachment | None
    mentions: tuple[dict[str, Any], ...]  # canonical: this is shown, hashed and sent
    require_e2ee: bool

    def plan_payload(self) -> dict[str, Any]:
        file = self.attachment
        return {
            "op": "send",
            "chat_id": self.args.chat_id,
            "kind": self.kind,
            "text": self.text,
            "attachment": file and {"name": file.name, "size": file.size, "sha256": file.sha256},
            "reply_to": self.args.reply_to,
            "mentions": list(self.mentions),
            "require_e2ee": self.require_e2ee,
        }


def read_stdin_text() -> str:
    """The message on stdin, byte for byte. Never waits for a human to type."""
    if sys.stdin is None or sys.stdin.isatty():
        raise SendUsageError("--stdin was given but no text was piped in")
    data = sys.stdin.buffer.read(MAX_TEXT_UNITS * 4 + 1)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if len(data) > MAX_TEXT_UNITS * 4:  # cut inside a character
            raise SendUsageError(_TOO_LONG) from exc
        raise SendUsageError("the text on stdin is not valid UTF-8") from exc


_TOO_LONG = f"the text is longer than {MAX_TEXT_UNITS} UTF-16 units (LINE's limit)"


def _check_text(text: str) -> str:
    try:
        units = _units(text)
    except UnicodeEncodeError as exc:
        raise SendUsageError("the text is not valid Unicode") from exc
    if not text.strip():
        raise SendUsageError("the message text is empty")
    if units > MAX_TEXT_UNITS:
        raise SendUsageError(_TOO_LONG)
    return text


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) != len(pairs):
        raise SendUsageError("--mentions repeats a key")
    return dict(pairs)


def parse_mentions(raw: str, text: str, chat_id: str) -> tuple[dict[str, Any], ...]:
    """Checked and rebuilt spans in text order. Go would match keys loosely, so be exact here."""
    try:
        rows = json.loads(raw, object_pairs_hook=_unique_keys)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise SendUsageError("--mentions is not valid JSON") from exc
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_MENTIONS:
        raise SendUsageError(f"--mentions needs a list of 1 to {MAX_MENTIONS} objects")
    offsets = _offsets(text)
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"start", "end", "mid", "all"}:
            raise SendUsageError("each mention has only the keys start, end and mid or all")
        start, end, mid, everyone = (row.get(k) for k in ("start", "end", "mid", "all"))
        if type(start) is not int or type(end) is not int or start >= end:
            raise SendUsageError("a mention needs whole numbers with start < end")
        if start not in offsets or end not in offsets:
            raise SendUsageError("a mention lies outside the text or splits a character")
        if everyone is not None and type(everyone) is not bool:
            raise SendUsageError("`all` in a mention must be true")
        if everyone:
            if mid is not None:
                raise SendUsageError("a mention has either mid or all, not both")
            if chat_id[0] in "uU":
                raise SendUsageError("mentioning everyone needs a group or room")
            out.append({"start": start, "end": end, "all": True})
        elif isinstance(mid, str) and USER_MID.fullmatch(mid):
            out.append({"start": start, "end": end, "mid": mid})
        else:
            raise SendUsageError("a mention needs a full user ID in mid, or all: true")
    out.sort(key=lambda m: m["start"])
    if any(a["end"] > b["start"] for a, b in zip(out, out[1:], strict=False)):
        raise SendUsageError("mentions overlap")
    return tuple(out)


def _offsets(text: str) -> dict[int, int]:
    """UTF-16 offset of every character boundary -> index in the Python string."""
    out, units = {0: 0}, 0
    for index, char in enumerate(text, 1):
        units += 2 if ord(char) > 0xFFFF else 1
        out[units] = index
    return out


def load_request(
    args: SendArgs, config: Config, *, config_error: str | None, allow_non_e2ee: bool
) -> SendRequest:
    """Read the text or file. Raises SendUsageError or attach.AttachmentError; calls no `line`."""
    text: str | None = None
    attachment: attach.Attachment | None = None
    mentions: tuple[dict[str, Any], ...] = ()
    if args.source in ("text", "stdin"):
        text = _check_text(read_stdin_text() if args.source == "stdin" else args.value or "")
        if args.mentions is not None:
            mentions = parse_mentions(args.mentions, text, args.chat_id)
    else:
        attachment = attach.inspect(args.value or "", config, config_error=config_error)
        name = attachment.name
        if "\\" in name or any(unicodedata.category(c) in ("Cc", "Cs") for c in name):
            raise SendUsageError("`line` refuses this file name (control characters or backslash)")
    return SendRequest(
        args=args,
        kind="text" if text is not None else args.source,
        text=text,
        attachment=attachment,
        mentions=mentions,
        require_e2ee=args.require_e2ee or not allow_non_e2ee,
    )


# ---------------------------------------------------------------- plan


class Plannable(Protocol):
    """A SendRequest, or an Action of actionplan.py."""

    def plan_payload(self) -> dict[str, Any]:
        """Everything that decides what the one attempt does, with its ``op``."""


def _plan(request: Plannable, nonce: str, issued: str) -> str:
    payload = {"v": 2, "nonce": nonce, "issued": issued, **request.plan_payload()}
    return f"{nonce}-{issued}-{plan_digest(payload)}"


def new_plan(request: Plannable) -> str:
    """A fresh plan. The nonce makes every dry run's plan different, so the user can approve the
    same text twice while one approval still works only once."""
    return _plan(request, secrets.token_hex(4), f"{int(_now()):08x}")


def plan_matches(request: Plannable, plan: str) -> bool:
    match = PLAN.fullmatch(plan)
    return bool(match) and _plan(request, match.group(1), match.group(2)) == plan


def plan_expired(plan: str) -> str | None:
    """Why a matching plan is no longer valid, or None. A plan from the future cannot be dated."""
    match = PLAN.fullmatch(plan)
    age = _now() - int(match.group(2), 16) if match else PLAN_LIFETIME + 1
    if age > PLAN_LIFETIME:
        return f"The dry run is more than {PLAN_LIFETIME // 3600} hours old"
    if age < -CLOCK_TOLERANCE:
        return "The dry run lies in the future (this computer's clock was changed)"
    return None


def used_plans_dir() -> Path:
    return default_archive_dir().parent / "used-plans"


def plan_used(plan: str) -> bool:
    return os.path.exists(used_plans_dir() / plan)


def claim_plan(plan: str) -> bool:
    """Mark a matching plan as used; False when it already was. OSError: it could not be recorded.

    One tiny file per attempt, named after the plan and holding only the time. Nothing here
    deletes them: a removed marker would make its plan valid again until it expires.
    """
    folder = used_plans_dir()
    folder.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(folder / plan, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(time.strftime("%Y-%m-%dT%H:%M:%SZ\n", time.gmtime()))
        handle.flush()
        os.fsync(handle.fileno())
    return True


def send_argv(request: SendRequest, file: Path | None) -> list[str]:
    """The rebuilt ``line`` arguments (text goes through stdin), without the E2EE policy."""
    args = request.args
    argv = ["send", args.chat_id]
    argv += ["--stdin"] if file is None else [f"--{request.kind}", str(file)]
    if args.reply_to is not None:
        argv += ["--reply-to", args.reply_to]
    if request.mentions:
        argv += ["--mentions", json.dumps(request.mentions, separators=(",", ":"))]
    if args.timeout is not None:
        argv += ["--timeout", args.timeout]
    if args.show_ids:
        argv.append("--show-ids")
    return [*argv, "--json"]


# ---------------------------------------------------------------- lookups for the preview


@dataclass
class _Archive:
    """What the local archive knows about one chat. Problems become warnings, never silence."""

    name: str | None = None
    names: dict[str, str] = field(default_factory=dict)
    records: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    own_mids: set[str] = field(default_factory=set)  # the user's own IDs, former ones included


def _read_archive(chat_id: str, config: Config, *, with_messages: bool) -> _Archive:
    out = _Archive()
    root = config.archive_root
    try:
        with os.scandir(root):  # find_chat_dirs() reports an unreadable root as "no folders"
            pass
    except FileNotFoundError:
        if config.archive_source != "default":
            out.warnings.append(f"the archive folder {root} does not exist (is the disk mounted?)")
        return out
    except OSError as exc:
        out.warnings.append(f"the local archive could not be read ({exc.strerror or exc})")
        return out
    out.names = names.name_map(names.load_cache(root))
    try:
        folder = store.find_chat_dir(root, chat_id)
        if folder is None:
            return out
        out.name = store.folder_label(folder, chat_id)
        try:
            state = json.loads((folder / store.STATE_NAME).read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {}
        if not isinstance(state, dict):
            raise ValueError("state.json is not an object")
        if isinstance(state.get("name"), str) and state["name"].strip():
            out.name = state["name"].strip()
        out.names = names.with_former_self(out.names, state)
        out.own_mids |= set(names.former_self_mids(state))
        if isinstance(state.get("self_mid"), str):
            out.names[state["self_mid"]] = "Me"
            out.own_mids.add(state["self_mid"])
        if with_messages:
            out.records, problems = store.read_jsonl(folder / store.JSONL_NAME)
            out.warnings += problems
    except (OSError, ValueError) as exc:
        out.warnings.append(f"this chat's local archive could not be read completely ({exc})")
    return out


def _error(result: runner.LineResult) -> dict[str, Any]:
    if result.error:
        return result.error.to_dict()
    return {"kind": "bad_output", "message": "`line` returned no usable answer", "retryable": False}


def lookup_chat(
    chat_id: str, config: Config
) -> tuple[str | None, dict[str, str], dict[str, Any] | None]:
    """``(chat name, member names, error)`` from one read. No name and no error: LINE has none."""
    if chat_id[0] in "uU":
        result = runner.run_lookup(["contacts", "--mid", chat_id, "--json"], config=config)
        rows = result.data if isinstance(result.data, list) else []
        row = next((r for r in rows if isinstance(r, dict) and r.get("mid") == chat_id), None)
        if not result.ok or row is None:
            return None, {}, _error(result)
        if result.partial or row.get("status") == "unavailable":
            return None, {}, None
        name = names.effective_name(row)
        return (name, {chat_id: name}, None) if name else (None, {}, None)
    result = runner.run_lookup(["members", chat_id, "--json"], config=config)
    data = result.data if isinstance(result.data, dict) else {}
    chat = data.get("chat")
    if not result.ok or not isinstance(chat, dict) or chat.get("id") != chat_id:
        return None, {}, _error(result)
    rows = data.get("members")
    members = {
        r["mid"]: r["name"]
        for r in (rows if isinstance(rows, list) else [])
        if isinstance(r, dict) and isinstance(r.get("mid"), str) and isinstance(r.get("name"), str)
    }
    name = chat.get("name")
    name = (name.strip() or None) if isinstance(name, str) else None
    others = [r for r in rows if isinstance(r, dict) and not r.get("self")] if rows else []
    if name is None and chat_id[0] in "rR" and others and not any(r.get("name") for r in others):
        # A room is named after its members, and `line` hides a failure to read their profiles
        # (internal/cli/details.go, enrichmentError).
        return (
            None,
            members,
            {
                "kind": "names_unavailable",
                "message": "LINE gave no name for any other member of this room, which also "
                "happens when that lookup fails",
                "retryable": True,
            },
        )
    return name, members, None


def lookup_message(
    chat_id: str, target: str, archive: _Archive, known: dict[str, str], config: Config
) -> dict[str, Any]:
    """Who wrote message ``target`` and how it starts: from the archive, else the newest page."""
    return find_message(chat_id, target, archive, known, config)[0]


def find_message(
    chat_id: str, target: str, archive: _Archive, known: dict[str, str], config: Config
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """lookup_message() and the message record itself."""
    from thread import _brief  # same folder; imported late like lineq above

    out: dict[str, Any] = dict.fromkeys(("source", "time", "sender", "first_line"))
    out = {"id": target, "status": "not_found", **out}
    source, rows = "archive", archive.records
    if not any(r["id"] == target for r in rows):
        result = runner.run_line(
            ["messages", chat_id, "--limit", str(REPLY_WINDOW), "--json"],
            config=config,
        )
        if not result.ok or not isinstance(result.data, list):
            return {**out, "status": "lookup_failed", "error": _error(result)}, None
        source, rows = "line", [r for r in result.data if isinstance(r, dict)]
        if result.partial and not any(r.get("id") == target for r in rows):
            # An incomplete answer does not prove that the message is not there.
            error = {
                "kind": "partial_result",
                "message": "LINE returned only part of this chat's latest messages",
                "retryable": True,
            }
            return {**out, "status": "lookup_failed", "error": error}, None
    record = next((r for r in rows if r.get("id") == target), None)
    if record is None:
        return out, None
    brief = _brief(record, known)
    line = brief["first_line"]
    if len(line) > FIRST_LINE_LIMIT:
        line = line[:FIRST_LINE_LIMIT] + "..."
    out = {**out, **brief, "first_line": line, "status": "found", "source": source}
    return out, record


# ---------------------------------------------------------------- preview


# Unicode's default-ignorable characters outside the categories below: drawn as nothing by design.
IGNORABLE = (
    (0x034F, 0x034F),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x2065, 0x2065),
    (0xFE00, 0xFE0F),
    (0xFFF0, 0xFFF8),
    (0xE0000, 0xE0FFF),
)
SELECTOR_BASES = "#*0123456789\u203c\u2049\u3030"  # besides symbols: keycaps and emoji punctuation
# Blocks in which every new Unicode version adds emoji.
EMOJI_BLOCKS = (
    (0x1F300, 0x1F64F),
    (0x1F680, 0x1F6FF),
    (0x1F7E0, 0x1F7FF),
    (0x1F900, 0x1F9FF),
    (0x1FA70, 0x1FAFF),
)
MAYBE_EMOJI = "may be an emoji newer than this Python's Unicode data"
BLANK = "\u115f\u1160\u3164\uffa0\u2800"  # letters and symbols that are drawn as nothing
EMOJI_MODIFIERS = "\ufe0f\U0001f3fb\U0001f3fc\U0001f3fd\U0001f3fe\U0001f3ff"


def _emoji(char: str) -> bool:
    """Good enough to recognise the neighbours of a joiner (the stdlib has no emoji table)."""
    if not char or char in BLANK:
        return False
    return char == "\u2194" or unicodedata.category(char) == "So"


def _invisible(char: str) -> bool:
    if char in "\n\t":
        return False
    return (
        char in BLANK
        or unicodedata.category(char) in ("Cc", "Cf", "Cn", "Co", "Zl", "Zp")
        or any(first <= ord(char) <= last for first, last in IGNORABLE)
    )


def maybe_new_emoji(char: str) -> bool:
    """Unassigned as far as this Python knows, but where emoji are added: it cannot be verified."""
    return unicodedata.category(char) == "Cn" and any(
        first <= ord(char) <= last for first, last in EMOJI_BLOCKS
    )


def _takes_selector(char: str) -> bool:
    """Whether a text/emoji variation selector right after ``char`` is ordinary writing."""
    return (
        bool(char)
        and char not in BLANK
        and (char in SELECTOR_BASES or unicodedata.category(char) in ("So", "Sm"))
    )


def _marked(text: str) -> list[tuple[str, bool]]:
    """Every character, and whether it is invisible, layout-changing or without a meaning (not
    assigned, private use), so no payload can hide behind harmless-looking text.

    A zero-width joiner is fine only inside an emoji: after one (a skin tone or variation selector
    may stand in between) and before the next. One variation selector is fine after a symbol.
    """
    out = []
    for index, char in enumerate(text):
        if char == "\u200d":
            before = text[max(0, index - 3) : index].rstrip(EMOJI_MODIFIERS)
            hidden = not (_emoji(before[-1:]) and _emoji(text[index + 1 : index + 2]))
        elif char in "\ufe0e\ufe0f":
            hidden = not _takes_selector(text[max(0, index - 1) : index])
        else:
            hidden = _invisible(char)
        out.append((char, hidden))
    return out


def _code(char: str) -> str:
    return f"U+{ord(char):04X}"


def visible(text: str, *, one_line: bool = False) -> str:
    """``text`` with hidden characters spelled out, so it cannot rearrange or fake the preview."""
    return "".join(
        f"<{_code(c)}>" if hidden or (one_line and c in "\n\t") else c
        for c, hidden in _marked(text)
    )


def text_facts(text: str) -> dict[str, Any]:
    hidden: dict[str, dict[str, Any]] = {}
    for char in (c for c, is_hidden in _marked(text) if is_hidden):
        entry = hidden.setdefault(_code(char), {"code": _code(char), "count": 0})
        entry["count"] += 1
        if maybe_new_emoji(char):
            entry["note"] = MAYBE_EMOJI
    return {
        "content": text,
        "bytes": len(text.encode("utf-8")),
        "utf16_units": _units(text),
        "lines": len(text.rstrip("\n").split("\n")),
        "trailing_newline": text.endswith("\n"),
        "hidden_characters": list(hidden.values()),
    }


@dataclass
class Preview:
    data: dict[str, Any] | None  # None: no plan may be issued, see `error`
    warnings: list[str]
    error: dict[str, Any] | None = None


@dataclass
class ChatInfo:
    """Who a write goes to, as far as it could be confirmed."""

    warnings: list[str]
    chat: dict[str, Any] = field(default_factory=dict)
    members: dict[str, str] = field(default_factory=dict)
    archive: _Archive = field(default_factory=_Archive)
    error: dict[str, Any] | None = None  # no plan may be issued


def describe_chat(
    chat_id: str, config: Config, *, with_messages: bool, mids: Set[str] = frozenset()
) -> ChatInfo:
    """Name the chat (reads only). ``mids``: users whose names are needed as well."""
    from lineq import id_kind

    warnings: list[str] = []
    name, members, error = lookup_chat(chat_id, config)
    kind = error["kind"] if error else ""
    if kind in FATAL_KINDS or kind.startswith("storage_"):
        return ChatInfo(warnings, error=error)
    needs_archive = name is None or with_messages or mids - set(members)
    archive = (
        _read_archive(chat_id, config, with_messages=with_messages) if needs_archive else _Archive()
    )
    warnings += archive.warnings

    chat: dict[str, Any] = {
        "id": chat_id,
        "type": id_kind(chat_id),
        "name": name,
        "name_status": "resolved" if name else "lookup_failed" if error else "not_found",
        "name_source": "line" if name else None,
    }
    if name is None:
        if error:
            chat["error"] = error
        if archive.name:
            chat.update(name=archive.name, name_source="archive")
            warnings.append(
                "LINE did not confirm the chat's name; the name shown is from the local archive"
            )
        elif kind in runner.TRANSIENT_KINDS:
            # A chat nobody can recognise must not be approved because of a hiccup.
            return ChatInfo(
                warnings,
                error={
                    "kind": "chat_name_unavailable",
                    "message": f"The chat's name could not be looked up right now ({kind}) and no "
                    "name for it is in the local archive, so nobody could check the recipient. No "
                    "plan was issued and nothing was sent. Run the same dry run again shortly.",
                    "retryable": True,
                    "cause": error,
                },
            )
        else:
            warnings.append(
                "the chat's name could not be verified: the user must recognise the full chat ID"
                + (
                    "; run the dry run again first, it may work then"
                    if error and error.get("retryable")
                    else ""
                )
            )
    return ChatInfo(warnings, chat, members, archive)


def build_preview(request: SendRequest, config: Config) -> Preview:
    """Look up names (reads only) and describe exactly what would be sent, and to whom."""
    args = request.args
    found = describe_chat(
        args.chat_id,
        config,
        with_messages=args.reply_to is not None,
        mids={m["mid"] for m in request.mentions if "mid" in m},
    )
    warnings = found.warnings
    if found.error:
        return Preview(None, warnings, found.error)
    chat, members, archive = found.chat, found.members, found.archive

    known = {**archive.names, **members}
    reply = None
    if args.reply_to is not None:
        reply = lookup_message(args.chat_id, args.reply_to, archive, known, config)
        if reply["status"] == "not_found":
            warnings.append(
                f"the message to reply to is neither in the local archive nor in the latest "
                f"{REPLY_WINDOW} messages; `line` checks it before sending"
            )
        elif reply["status"] == "lookup_failed":
            warnings.append("the message to reply to could not be looked up")

    mentions = []
    for span in request.mentions:
        offsets, mid = _offsets(request.text or ""), span.get("mid")
        who = known.get(mid or "") or None
        mentions.append(
            {
                "start": span["start"],
                "end": span["end"],
                "text": (request.text or "")[offsets[span["start"]] : offsets[span["end"]]],
                "mid": mid,
                "all": "all" in span,
                "name": who,
                "name_source": ("line" if mid in members else "archive") if who else None,
            }
        )
        if mid and not who:
            warnings.append(f"the name of the mentioned user {mid} could not be verified")

    attachment = None
    if request.attachment:
        attachment = request.attachment.to_dict()
        if request.kind == "image":
            attachment["note"] = IMAGE_NOTE
    data = {
        "chat": chat,
        "kind": request.kind,
        "text": text_facts(request.text) if request.text is not None else None,
        "attachment": attachment,
        "reply_to": reply,
        "mentions": mentions,
        "require_e2ee": request.require_e2ee,
    }
    data["display"] = render_display(data)
    return Preview(data, warnings)


def recipient_name(chat_id: str, config: Config) -> dict[str, Any]:
    """``{name, name_status, name_source}`` of a recipient given as a bare ID (broadcast.py),
    plus ``error`` when the lookup failed."""
    name, _, error = lookup_chat(chat_id, config)
    out: dict[str, Any] = {
        "name": name,
        "name_status": "resolved" if name else "lookup_failed" if error else "not_found",
        "name_source": "line" if name else None,
    }
    if name is None:
        if error:
            out["error"] = error
        archived = _read_archive(chat_id, config, with_messages=False).name
        if archived:
            out.update(name=archived, name_source="archive")
    return out


def render_name(name: str | None, status: str, source: str | None) -> str:
    """A recipient as the human sees it: never an unconfirmed name without saying so."""
    shown = visible(name, one_line=True) if name else ""
    if shown and source != "line":
        shown += " (from local archive)"
    if status != "resolved":
        shown = " - ".join(filter(None, [shown, f"NAME NOT VERIFIED ({status})"]))
    return shown


def split_hidden(facts: dict[str, Any]) -> tuple[str, str]:
    """``hidden_characters`` as text: (certainly hidden or meaningless, perhaps a new emoji)."""
    rows = facts["hidden_characters"]
    hidden, unknown = (
        ", ".join(f"{h['code']} x{h['count']}" for h in rows if ("note" in h) is noted)
        for noted in (False, True)
    )
    return hidden, unknown


def render_text(facts: dict[str, Any]) -> list[str]:
    out = []
    hidden, unknown = split_hidden(facts)
    if hidden:
        out.append(f"Hidden:     {hidden} (shown below as <U+...>)")
    if unknown:
        out.append(f"Unknown:    {unknown} ({MAYBE_EMOJI}; shown below as <U+...>)")
    out.append(
        f"Text:       {facts['lines']} line(s), {facts['utf16_units']} UTF-16 units "
        '(each line is shown after "| ")'
    )
    body = facts["content"].rstrip("\n")
    newlines = len(facts["content"]) - len(body)
    # The prefix keeps text that looks like the end of the preview from passing for it.
    shown = [f"| {line}" for line in visible(body).split("\n")]
    return [*out, "-----", *shown, *["⏎ (trailing newline)"] * newlines, "-----"]


def render_attachment(path: object, kind: str, size: int, sha256: str) -> list[str]:
    return [
        f"Attachment: {visible(str(path), one_line=True)}",
        f"Sent as:    {kind}, {size} bytes",
        f"SHA-256:    {sha256}",
    ]


def render_display(data: dict[str, Any]) -> str:
    """The block to show the human unchanged."""

    def label(name: str | None, source: str | None) -> str:
        if not name:
            return ""
        return visible(name, one_line=True) + (" (from local archive)" if source != "line" else "")

    chat = data["chat"]
    to = render_name(chat["name"], chat["name_status"], chat["name_source"])
    out = [f"To:         {to}", f"Type:       {chat['type']}", f"ID:         {chat['id']}"]
    out.append(
        "Encryption: end-to-end required (nothing is sent without it)"
        if data["require_e2ee"]
        else "Encryption: NOT required - LINE can read this message if the chat has no end-to-end "
        "encryption"
    )
    reply = data["reply_to"]
    if reply:
        if reply["status"] == "found":
            quoted = visible(f"{reply['sender']}: {reply['first_line']}", one_line=True)
            out.append(f"Reply to:   {reply['time']} {quoted} (message {reply['id']})")
        else:
            out.append(f"Reply to:   message {reply['id']} - NOT VERIFIED ({reply['status']})")
    for mention in data["mentions"]:
        who = "everyone in the chat"
        if not mention["all"]:
            name = label(mention["name"], mention["name_source"]) or "NAME NOT VERIFIED"
            who = f"{name} ({mention['mid']})"
        out.append(f"Mentions:   {visible(mention['text'], one_line=True)} -> {who}")
    file = data["attachment"]
    if file:
        out += render_attachment(file["path"], data["kind"], file["bytes"], file["sha256"])
        if file.get("note"):
            out.append(f"Note:       {file['note']}")
    text = data["text"]
    if text:
        out += render_text(text)
    return "\n".join(out)
