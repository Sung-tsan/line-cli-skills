#!/usr/bin/env python3
"""migrate_archive - re-bind archive folders to new chat IDs after the login channel changed.

Usage
  migrate_archive.py [--map OLD_ID=NEW_ID ...] [--skip OLD_ID ...] [--accept-name-only]  # dry run
  migrate_archive.py --yes --plan HASH [--accept-name-only]                   # apply that plan
  both: [--max-pages N] [--delay SECONDS]

A new login channel gives every chat a new ID (message IDs stay the same), so the folders under the
old IDs are no longer continued. The dry run lists every folder whose chat ID is not in LINE's
complete chat list, looks its name up, and reads the candidate chat's history (read-only) for
evidence:

  proven      an archived message ID with the same created_time is in the history LINE serves
  name_only   exact, unique name from a complete lookup and the same chat type, but no shared
              message was possible: LINE serves no history, or only newer messages

name_only folders are listed separately and are applied only with --accept-name-only on BOTH runs
(it is part of the plan); --skip leaves out a folder whose chat the user did not recognise. A folder
only ever saved under the account ID that is signed in now, with a chat ID in today's format, is
never name_only: its IDs did not change, so that chat was left. Served messages that an earlier sync
should have saved make a match doubtful, which no flag overrides. A contradiction is never applied:
a served message whose ID is archived with another created_time or another readable text, or served
history that reaches back into the archived period without one shared message. --map replaces the
name lookup only; it needs `proven`.

The dry run changes no chat folder; it writes the plan to <archive_root>/_id_migration/. Apply
checks the evidence again, backs up, then renames the folder, or merges it into the folder a sync
already made for the new ID. A local failure is rolled back; an interrupted run is finished by
running the same command again. Nothing is sent and config.toml is never edited.

Exit codes
  0  dry run: every orphaned folder is ready or not found on LINE; apply: every row is done
  1  LINE or the archive could not be read, or a row failed
  2  usage error, or config.toml is invalid
  3  needs the user: undecided folders, `line watch` is running, or the plan no longer matches
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

if sys.version_info < (3, 11):  # noqa: UP036 - friendly message instead of an ImportError
    sys.exit("This script needs Python 3.11 or newer (found " + sys.version.split()[0] + ").")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from broadcast import resolve_recipients  # noqa: E402
from linecore import emoji, runner, store  # noqa: E402
from linecore.config import Config, load_config_safe  # noqa: E402
from linecore.plan import plan_digest  # noqa: E402
from lineq import FULL_ID, id_kind  # noqa: E402
from sync import (  # noqa: E402
    DEFAULT_MAX_PAGES,
    SYSTEMIC,
    Options,
    Syncer,
    SyncError,
    _reaches,
    iso_utc,
    positive_int,
)

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_DECIDE = 0, 1, 2, 3

MIGRATION_DIR = "_id_migration"
# Exact names only: store.safe_name also makes real chat folders that start with `_`.
RESERVED = {emoji.DIRNAME, MIGRATION_DIR}
MAP_NAME = "id_map.json"
ANCHOR = 20  # read back to the 20th newest archived message, so an unsent one hides no overlap
DEFAULT_DELAY = 1.0  # seconds between folders; keeps clear of LINE's rate limits
FATAL_KINDS = SYSTEMIC  # every further LINE call would fail as well
CLOCK_TOLERANCE = 10 * 60 * 1000  # ms; this computer's clock may be ahead of LINE's
FAILED = {"lookup_error", "read_failed", "unreadable"}
UNFINISHED = {"started", "rollback_failed"}  # journal states of a folder that may be half moved
PLAN_KEYS = (
    "folder",
    "old_id",
    "new_id",
    "name",
    "matched_by",
    "evidence",
    "reason",
    "warned",
    "name_from",
    "action",
    "new_folder",
    "target_folder",
    "archived_messages",
    "newest_message_id",
    "messages_sha256",
)

_sleep = time.sleep  # indirection so tests can run without waiting


class Stop(Exception):
    """End the run with one error document."""

    def __init__(self, kind: str, message: str, code: int, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.error = {"kind": kind, "message": message, "retryable": retryable}


class MigrationError(Exception):
    """One folder cannot be migrated; its text is shown to the user."""

    def __init__(self, message: str, status: str = "failed"):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- reading the archive


def list_dirs(root: Path) -> list[Path]:
    """Every folder that may hold a chat. An unreadable root is an error, never "no folders"."""
    try:
        return sorted(p for p in root.iterdir() if p.name not in RESERVED and p.is_dir())
    except OSError as exc:
        raise Stop(
            "archive_unreadable",
            f"cannot read the archive at {root}: {exc.strerror or exc}",
            EXIT_FAIL,
        ) from exc


def chat_dirs(root: Path, chat_id: str) -> list[Path]:
    """store.find_chat_dirs, but a read failure raises instead of looking like "none"."""
    return [p for p in list_dirs(root) if store._belongs_to(p.name, chat_id)]


def load_state(folder: Path) -> dict[str, Any]:
    """state.json, or {} when it is absent or not JSON. OSError when it cannot be read."""
    try:
        state = json.loads((folder / store.STATE_NAME).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def load_records(folder: Path) -> tuple[list[dict[str, Any]], list[str], str | None]:
    """(records, warnings, SHA-256 of messages.jsonl). OSError when it cannot be read."""
    path = folder / store.JSONL_NAME
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return [], [], None
    return *store.read_jsonl(path), digest


def chat_id_of(folder: Path, state: dict[str, Any]) -> str | None:
    """state.json's chat ID when the folder name agrees (any ID shape), else the name's own ID."""
    chat_id = state.get("chat_id")
    if isinstance(chat_id, str) and chat_id:
        base = store.safe_id(chat_id)
        if folder.name == base or folder.name.endswith("__" + base):
            return chat_id
    parsed = store.parse_folder(folder.name)
    return parsed[0] if parsed else None


def dated(records: list[dict[str, Any]]) -> list[tuple[int, str]]:
    """``(created_time, id)`` of the records that have a time, oldest first."""
    return sorted((store._time(r), r["id"]) for r in records if store._time(r) > 0)


# ---------------------------------------------------------------- read-only LINE calls


def require_no_watcher(config: Config) -> None:
    """Refuse while `line watch` runs: `doctor --offline` reports its lock from local state only."""
    result = runner.run_line(["doctor", "--offline", "--json"], config=config, timeout=30)
    checks = result.data.get("checks") if isinstance(result.data, dict) else None
    lock = None
    for check in checks if isinstance(checks, list) else []:
        if isinstance(check, dict) and check.get("id") == "watch":
            lock = (check.get("details") or {}).get("lock")
    if lock == "free":  # doctor exits 1 when any other check fails; only this one matters
        return
    if lock == "held":
        raise Stop(
            "watcher_running",
            "`line watch` is running and may write to the archive. Stop watch.py, then run this "
            "again.",
            EXIT_DECIDE,
        )
    if result.error and result.error.kind in FATAL_KINDS:
        raise Stop(result.error.kind, result.error.message, EXIT_FAIL)
    raise Stop(
        "watcher_unknown",
        "could not tell whether `line watch` is running (`line doctor --offline --json`), so "
        "nothing was changed.",
        EXIT_DECIDE,
    )


def _failed_call(result: runner.LineResult, what: str) -> Stop:
    if result.error:
        err = result.error
        return Stop(err.kind, f"{what}: {err.message}", EXIT_FAIL, retryable=err.retryable)
    return Stop("unexpected_output", f"{what}: unexpected output", EXIT_FAIL)


def live_self_mid(config: Config) -> str:
    result = runner.run_line(["whoami", "--json"], config=config)
    mid = result.data.get("mid") if result.ok and isinstance(result.data, dict) else None
    if not isinstance(mid, str) or not mid:
        raise _failed_call(result, "could not read the signed-in account")
    return mid


def live_chat_ids(config: Config) -> set[str]:
    """IDs of all chats, inactive ones included. A damaged list would invent orphans: refuse it."""
    result = runner.run_line(["chats", "--json"], config=config)
    rows = result.data if result.ok else None
    if not isinstance(rows, list) or not all(
        isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"] for r in rows
    ):
        raise _failed_call(result, "could not read the complete chat list")
    if not rows:
        raise Stop("empty_listing", "LINE returned an empty chat list", EXIT_FAIL)
    return {r["id"] for r in rows}


FOLDER_NAME_ONLY = (
    "Only the folder name is known, and characters of the chat name may have been replaced or cut "
    "off. Use --map OLD_ID=NEW_ID."
)


def name_uncertain(row: dict[str, Any]) -> bool:
    """The name is a folder label in which store.safe_name may have changed or cut characters."""
    label = row["name"]
    return row["name_from"] == "folder" and ("_" in label or len(label) >= store.NAME_LIMIT)


def identify(row: dict[str, Any], mapped: str | None, config: Config) -> None:
    """Set ``new_id``, or ``status`` when the row stops here."""
    if mapped:
        row.update(new_id=mapped, matched_by="map")
    elif not row["name"]:
        row.update(
            status="no_name",
            message="The archive has no chat name. Find the chat, then use --map OLD_ID=NEW_ID.",
        )
        return
    else:
        found = resolve_recipients([row["name"]], config)
        if found["unresolved"]:
            item = found["unresolved"][0]
            row.update({k: v for k, v in item.items() if k != "query"})
            if row["status"] == "error":
                row["status"] = "lookup_error"
                if (item.get("error") or {}).get("kind") in FATAL_KINDS:
                    raise Stop(item["error"]["kind"], item["error"]["message"], EXIT_FAIL)
            elif row["status"] == "not_found" and name_uncertain(row):
                row.update(status="no_name", message=FOLDER_NAME_ONLY)
            return
        hit = found["resolved"][0]
        if not hit["name"]:  # the name looks like a full ID, so it was never looked up
            row.update(status="inexact", message="The chat name looks like an ID. Use --map.")
            return
        row.update(new_id=hit["id"], matched_by="name")
    kinds = {id_kind(row["old_id"]), id_kind(row["new_id"])}
    if len(kinds) > 1 and "unknown" not in kinds:
        row.update(
            status="type_mismatch",
            message="The archived chat and the chat found are not the same type.",
        )


# ---------------------------------------------------------------- evidence


def contradicts(archived: dict[str, Any], other: dict[str, Any]) -> bool:
    """The same message ID, but certainly not the same message.

    True when both copies have a created_time and they differ, or when both are readable texts and
    the SHA-256 of (content type, text) differs. Senders, reactions, encryption status and copies
    that could not be decrypted are ignored: those legitimately change with the login channel.
    """
    times = store._time(archived), store._time(other)
    if all(times) and times[0] != times[1]:
        return True

    def fingerprint(record: dict[str, Any]) -> str | None:
        text = record.get("text")
        if record.get("status") not in (None, "plaintext", "decrypted"):
            return None
        if not isinstance(text, str) or not text:
            return None
        blob = json.dumps([record.get("content_type"), text], ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8", "surrogatepass")).hexdigest()

    prints = fingerprint(archived), fingerprint(other)
    return all(prints) and prints[0] != prints[1]


def same_id_format(first: str, second: str) -> bool:
    """Whether two chat IDs look alike: length, case of the type letter, hex digits or not.

    A login channel gives all chats IDs of one format, so a folder ID of another format than LINE
    serves now is an old one. The same format proves nothing."""

    def shape(chat_id: str) -> tuple[int, bool, bool]:
        return len(chat_id), chat_id[:1].isupper(), bool(re.fullmatch("[0-9a-f]+", chat_id[1:]))

    return shape(first) == shape(second)


def saved_as(state: dict[str, Any], chat_id: str) -> str | None:
    """The account ID the folder was last saved under, if state.json is about this chat."""
    return state.get("self_mid") if state.get("chat_id") == chat_id else None


def probe(
    row: dict[str, Any], root: Path, config: Config, max_pages: int, self_mid: str
) -> dict[str, Any]:
    """Compare the archive with what LINE serves for the candidate chat. Changes nothing.

    Returns ``{verdict, reason, probe, unknown_history, gaps, needs_backfill, warnings}``.
    ``verdict`` is proven | name_only | contradiction | doubtful_match | target_taken |
    not_reached | read_failed.
    """
    folder = root / row["folder"]
    records, warnings, _ = load_records(folder)
    target = load_records(root / row["target_folder"])[0] if row["target_folder"] else []
    times = dated(records)
    options = Options(types=(), max_bytes=1, download=False, max_pages=max_pages)
    anchor = times[-min(ANCHOR, len(times))] if times else None
    try:
        fetched = Syncer(config=config, options=options).fetch(row["new_id"], anchor)
    except SyncError as exc:
        if exc.error.get("kind") in FATAL_KINDS:
            raise Stop(exc.error["kind"], exc.error["message"], EXIT_FAIL) from exc
        return {"verdict": "read_failed", "error": exc.error, "warnings": warnings}

    served = fetched.messages
    by_id = {r["id"]: r for r in records}
    shared = [m for m in served if m["id"] in by_id]
    in_target = [m for m in target if m["id"] in by_id]
    conflicts = [m["id"] for m in shared + in_target if contradicts(by_id[m["id"]], m)]
    overlap = sum(1 for m in shared if 0 < store._time(m) == store._time(by_id[m["id"]]))
    in_common = sum(1 for m in in_target if 0 < store._time(m) == store._time(by_id[m["id"]]))
    bound = load_state(root / row["target_folder"]) if row["target_folder"] else {}
    bound = [m for m in bound.get("id_migrations") or [] if isinstance(m, dict)]
    # What a sync saved for the new ID counts like served history, unless the folder got its
    # messages from an archive that was itself matched by name only.
    target_counts = not any(m.get("evidence") == "name_only" for m in bound)
    others = dated(served + target)
    served_times = dated(served)
    out: dict[str, Any] = {
        "reason": None,
        "probe": {
            "overlap": overlap,
            "overlap_in_target": in_common,
            "served_messages": len(served),
            "oldest_served": iso_utc(served_times[0][0]) if served_times else None,
            "newest_archived": iso_utc(times[-1][0]) if times else None,
            "pages": fetched.pages,
        },
        "unknown_history": None,
        "gaps": [],
        "needs_backfill": False,
        "warnings": warnings + fetched.warnings,
    }
    if conflicts:
        out.update(verdict="contradiction", reason="same_id_different_message")
        out["probe"]["conflicts"] = len(set(conflicts))
        return out
    if overlap or (in_common and target_counts):
        out["verdict"] = "proven"
    elif fetched.page_limit_hit:
        return {**out, "verdict": "not_reached", "reason": "page_limit"}
    elif not fetched.exhausted and times and not _reaches(served, anchor):
        return {**out, "verdict": "read_failed", "reason": "history_incomplete"}
    elif times and others and others[0][0] <= times[-1][0] and not in_target:
        return {**out, "verdict": "contradiction", "reason": "same_period_no_shared_message"}
    elif bound and not in_target:
        return {**out, "verdict": "target_taken", "reason": "another_archive_already_bound"}
    else:
        out["verdict"] = "name_only"
        if in_target:
            out["reason"] = "shares_messages_with_a_name_only_archive"
        elif not times:
            out["reason"] = "archive_has_no_dated_message"
        elif served:
            out["reason"] = "served_history_starts_after_archive"
        else:
            out["reason"] = "no_history_served"
        state = load_state(folder)
        if saved_as(state, row["old_id"]) == self_mid and not same_id_format(
            row["old_id"], row["new_id"]
        ):
            # The last sync ran after the login change, but under the old chat ID: it could not
            # save the chat's messages, so its time says nothing about what is missing.
            state = {}
        if _note_unknown_history(out, state, times, others, served_times):
            out.update(verdict="doubtful_match", reason="served_messages_an_earlier_sync_lacks")
            return out

    # A sync only pages back to the newest message of the merged folder, never behind it.
    newer = dated(target)
    if times and newer and not in_target and newer[0][0] > times[-1][0]:
        if newer[0][1] not in [g["before_id"] for g in out["gaps"]]:
            out["gaps"].append(_gap(times[-1], newer[0], times[-1][0]))
            out["needs_backfill"] = True
    return out


def _gap(after: tuple[int, str], before: tuple[int, str] | None, start: int) -> dict[str, Any]:
    return {
        "after_id": after[1],
        "before_id": before[1] if before else None,
        "from": iso_utc(start),
        "to": iso_utc(before[0]) if before else None,
    }


def _note_unknown_history(
    out: dict[str, Any],
    state: dict[str, Any],
    times: list[tuple[int, str]],
    others: list[tuple[int, str]],
    served_times: list[tuple[int, str]],
) -> bool:
    """Nobody can say what was written between the last sync and the oldest served message.

    True when LINE serves messages that the last sync should have saved: probably another chat.
    """
    try:
        synced = int(datetime.fromisoformat(state["last_sync_at"]).timestamp() * 1000)
    except (KeyError, TypeError, ValueError):
        synced = 0
    oldest = others[0] if others else None
    start = times[-1][0] if times else 0
    if oldest and oldest[0] <= start:
        return False  # the new ID's folder overlaps the archive: nothing is missing in between
    if synced > start and (oldest is None or synced < oldest[0]):
        start = synced
    out["unknown_history"] = {
        "from": iso_utc(start) if start else None,
        "to": iso_utc(oldest[0]) if oldest else None,  # null: LINE serves nothing at all
    }
    if times:
        out["gaps"].append(_gap(times[-1], oldest, start))
        missed = [t for t, _ in served_times if times[-1][0] < t <= synced]
        if missed:
            out["warnings"].append(
                f"LINE serves {len(missed)} message(s) from before the last sync that the archive "
                "does not have: check with the user that this is the same chat"
            )
            return missed[0] <= synced - CLOCK_TOLERANCE
    return False


# ---------------------------------------------------------------- private files


def write_private_json(path: Path, value: Any) -> None:
    """Atomic write, readable by the user only (0600; the folder is 0700)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.unlink(missing_ok=True)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        store._replace(str(tmp), path)
    finally:
        tmp.unlink(missing_ok=True)


def read_private_json(path: Path, default: Any) -> Any:
    """``default`` only when the file is absent; a damaged file is an error."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except ValueError as exc:
        raise MigrationError(f"{path} is damaged") from exc
    if not isinstance(value, dict):
        raise MigrationError(f"{path} is damaged")
    return value


# ---------------------------------------------------------------- dry run


def parse_maps(values: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for value in values:
        old, sep, new = value.partition("=")
        old, new = old.strip().removeprefix("id:"), new.strip().removeprefix("id:")
        if not sep or not old or not FULL_ID.fullmatch(new) or old == new:
            raise Stop("usage", f"--map needs OLD_ID=NEW_ID with full IDs, not {value!r}", 2)
        if old in mapping or new in mapping.values():
            raise Stop("usage", f"--map uses the same ID twice: {value!r}", EXIT_USAGE)
        mapping[old] = new
    return mapping


def _orphan_row(folder: Path, old_id: str) -> dict[str, Any]:
    row: dict[str, Any] = {
        "folder": folder.name,
        "old_id": old_id,
        "name": None,
        "new_id": None,
        "matched_by": None,
        "status": None,
    }
    try:
        state = load_state(folder)
        records, warnings, digest = load_records(folder)
    except OSError as exc:
        row.update(status="unreadable", message=f"cannot read {folder}: {exc.strerror or exc}")
        return row
    name = state.get("name")
    from_state = isinstance(name, str) and bool(name.strip())
    times = dated(records)
    row.update(
        name=name if from_state else store.folder_label(folder, old_id),
        name_from="state" if from_state else "folder",
        saved_as=saved_as(state, old_id),
        former_self_mids=store.former_self_mids(state),
        archived_messages=len(records),
        newest_message_id=times[-1][1] if times else None,
        messages_sha256=digest,
    )
    if warnings and not records:
        row.update(status="unreadable", message="; ".join(warnings))
    return row


def _block_duplicates(rows: list[dict[str, Any]], key: str, status: str, message: str) -> None:
    values = [r[key] for r in rows if r[key]]
    for row in rows:
        if row[key] and values.count(row[key]) > 1:
            row.update(status=status, message=message)


def _block_shared_targets(rows: list[dict[str, Any]]) -> None:
    """One chat for several folders: only a row the user mapped goes on to the evidence check."""
    mapped = {r["new_id"] for r in rows if r["matched_by"] == "map"}
    _block_duplicates(
        [r for r in rows if r["new_id"] not in mapped],
        "new_id",
        "duplicate_target",
        "Several folders point to this chat. Use --map for the right one.",
    )
    for row in rows:
        if row["new_id"] in mapped and row["matched_by"] != "map":
            row.update(
                status="duplicate_target",
                message="Another folder was given this chat with --map.",
            )


def _choose_action(row: dict[str, Any], root: Path) -> None:
    label = store.folder_label(root / row["folder"], row["old_id"])
    base = store.safe_id(row["new_id"])
    existing = chat_dirs(root, row["new_id"])
    if not existing:
        new_folder = f"{label}__{base}" if label else base
        row.update(action="rename", new_folder=new_folder, target_folder=None)
        return
    row.update(action="merge", new_folder=existing[0].name, target_folder=existing[0].name)
    if len(existing) > 1:
        row.update(
            status="duplicate_target",
            message="The new chat ID has several folders. Sync that chat once, then try again.",
        )
        return
    try:
        broken = load_records(root / row["folder"])[1] + load_records(existing[0])[1]
    except OSError as exc:
        row.update(status="unreadable", message=str(exc))
        return
    if broken:
        row.update(status="unreadable_lines", message="; ".join(broken))


SYNCED_SINCE = (
    "this folder was already synced after the login change, so the stored account ID cannot tell "
    "whether its chat ID changed or the user left the chat: check with the user that both are the "
    "same chat"
)


def _judge(
    row: dict[str, Any], facts: dict[str, Any], accept_name_only: bool, self_mid: str
) -> None:
    verdict = facts["verdict"]
    row["warned"] = bool(facts["warnings"])
    for key in ("reason", "probe", "unknown_history", "needs_backfill", "warnings", "error"):
        if facts.get(key) is not None:
            row[key] = facts[key]
    if verdict in ("proven", "name_only"):
        row["evidence"] = verdict
    saved_live = verdict in ("name_only", "doubtful_match") and row["saved_as"] == self_mid
    # Only then did no ID change: not the account's, and not the format of the chat's.
    left = not row["former_self_mids"] and same_id_format(row["old_id"], row["new_id"])
    if saved_live and not left:
        row["warnings"] = [*row.get("warnings", []), SYNCED_SINCE]
    if verdict == "proven":
        row["status"] = "ready"
    elif verdict == "name_only" and saved_live and left:
        row.update(
            status="not_found",
            message="This archive was already saved under the account ID that is signed in now, so "
            "the login change did not change its chat ID: the user probably left that chat, and "
            "the chat found is another one with the same name.",
        )
    elif verdict == "name_only" and row["matched_by"] == "map":
        row["status"] = "unproven_map"
        row["message"] = "A mapped chat needs a shared message, and LINE serves none."
    elif verdict == "name_only" and name_uncertain(row):  # perhaps another chat's exact name
        row.update(status="no_name", message=FOLDER_NAME_ONLY)
    elif verdict == "name_only":
        row["status"] = "ready" if accept_name_only else "name_only"
        if row["name_from"] == "folder":
            row["warnings"] = [
                *row.get("warnings", []),
                "state.json has no chat name; the name was taken from the folder name",
            ]
    else:
        row["status"] = verdict
        messages = {
            "contradiction": "This does not look like the archived chat. It is never applied.",
            "doubtful_match": "LINE serves messages from before the last sync that the archive "
            "does not have, so this is probably another chat with the same name. It is not applied "
            "without a shared message.",
            "not_reached": "The archive was not reached. Try a higher --max-pages.",
            "target_taken": "Another old archive is already bound to this chat, and no message "
            "shows that this one belongs to it too.",
        }
        if verdict in messages:
            row["message"] = messages[verdict]


def config_references(config: Config, new_ids: dict[str, str]) -> list[dict[str, str]]:
    """Old IDs in config.toml. They are reported for the user to change, never edited."""
    out = []
    for key, entries in (
        ("watch.vip_chats", config.watch_vip_chats),
        ("watch.archive_chats", config.watch_archive_chats),
    ):
        for entry in entries:
            old = entry.removeprefix("id:")
            if old in new_ids:
                out.append({"key": key, "old_id": old, "new_id": new_ids[old]})
    return out


def known_new_ids(base: Path) -> dict[str, str]:
    doc = read_private_json(base / MAP_NAME, {})
    return {c["old_id"]: c["new_id"] for c in doc.get("chats", [])}


def unfinished_plans(root: Path) -> list[str]:
    """Plans whose run was interrupted between moving a folder and completing it."""
    out = []
    for path in sorted((root / MIGRATION_DIR).glob("run-*.json")):
        rows = read_private_json(path, {}).get("rows", {}).values()
        if any(r["status"] in UNFINISHED and not (root / r["folder"]).is_dir() for r in rows):
            out.append(path.stem.removeprefix("run-"))
    return out


def dry_run(args: argparse.Namespace, config: Config) -> tuple[dict[str, Any], int]:
    root = config.archive_root
    base = root / MIGRATION_DIR
    mapping = parse_maps(args.map)
    skip = {value.strip().removeprefix("id:") for value in args.skip}
    if skip & set(mapping):
        raise Stop("usage", "--map and --skip name the same folder", EXIT_USAGE)
    folders = list_dirs(root)
    require_no_watcher(config)
    self_mid = live_self_mid(config)
    live = live_chat_ids(config)
    live_safe = {store.safe_id(i) for i in live}

    rows: list[dict[str, Any]] = []
    unrecognized: list[str] = []
    current = 0
    for folder in folders:
        try:
            state = load_state(folder)
        except OSError:
            state = {}  # reported by _orphan_row if the folder is an orphan
        chat_id = chat_id_of(folder, state)
        if chat_id is None:
            unrecognized.append(folder.name)
        elif store.safe_id(chat_id) in live_safe:
            current += 1
        else:
            rows.append(_orphan_row(folder, chat_id))
    unused = set(mapping) - {r["old_id"] for r in rows}
    if unused:
        raise Stop("usage", f"--map: no orphaned folder has the ID {sorted(unused)[0]}", EXIT_USAGE)
    unused = skip - {r["old_id"] for r in rows}
    if unused:
        raise Stop(
            "usage", f"--skip: no orphaned folder has the ID {sorted(unused)[0]}", EXIT_USAGE
        )
    for row in rows:
        if row["old_id"] in skip:
            row.update(status="skipped", message="Left out with --skip.")
    _block_duplicates(
        [r for r in rows if r["status"] != "skipped"],
        "old_id",
        "duplicate_source",
        "Several folders have this old chat ID; merge them first.",
    )

    def open_rows() -> list[dict[str, Any]]:
        return [r for r in rows if r["status"] is None]

    for index, row in enumerate(open_rows()):
        if index and args.delay > 0:
            _sleep(args.delay)
        identify(row, mapping.get(row["old_id"]), config)
        if row["new_id"] == row["old_id"]:  # the chat list missed it, but the ID is still valid
            row["status"] = "current"
            current += 1
    _block_shared_targets([r for r in rows if r["status"] != "current"])
    for index, row in enumerate(open_rows()):
        if index and args.delay > 0:
            _sleep(args.delay)
        runner.log(f"checking folder {index + 1}")
        _choose_action(row, root)
        if row["status"] is None:
            try:
                facts = probe(row, root, config, args.max_pages, self_mid)
            except OSError as exc:
                row.update(status="unreadable", message=str(exc))
                continue
            _judge(row, facts, args.accept_name_only, self_mid)
        if row["new_id"] not in live:
            row.setdefault("warnings", []).append("the new chat ID is not in LINE's chat list")

    rows = [r for r in rows if r["status"] != "current"]
    groups: dict[str, list[dict[str, Any]]] = {
        "ready": [],
        "name_only": [],
        "needs_user": [],
        "not_found": [],
        "skipped": [],
        "failed": [],
    }
    for row in rows:
        group = "failed" if row["status"] in FAILED else row["status"]
        groups[group if group in groups else "needs_user"].append(row)
    ready = groups["ready"]
    unfinished = unfinished_plans(root)
    plan = None
    if ready:
        payload = {
            "schema": 1,
            "archive_root": str(root),
            "self_mid": self_mid,
            "accept_name_only": args.accept_name_only,
            "max_pages": args.max_pages,
            "rows": [{key: row.get(key) for key in PLAN_KEYS} for row in ready],
        }
        plan = plan_digest(payload)
        write_private_json(base / f"plan-{plan}.json", payload)

    new_ids = known_new_ids(base) | {r["old_id"]: r["new_id"] for r in ready}
    report = {
        "mode": "dry_run",
        "migrated": False,
        "archive_root": str(root),
        "folders_total": len(folders),
        "current": current,
        **groups,
        "unrecognized": unrecognized,
        "unfinished_plans": unfinished,
        "config_references": config_references(config, new_ids),
        "summary": {name: len(items) for name, items in groups.items()},
        "accept_name_only": args.accept_name_only,
        "plan": plan,
        "warnings": list(config.warnings),
        "message": _dry_run_message(root, groups, plan, args.accept_name_only, unfinished),
    }
    if groups["failed"]:
        return report, EXIT_FAIL
    undecided = groups["name_only"] or groups["needs_user"] or unfinished
    return report, EXIT_DECIDE if undecided else EXIT_OK


def _accepted_name_only(root: Path, plan: str) -> bool:
    try:
        saved = read_private_json(root / MIGRATION_DIR / f"plan-{plan}.json", {})
    except (OSError, MigrationError):
        return False
    return bool(saved.get("accept_name_only"))


def _dry_run_message(
    root: Path,
    groups: dict[str, list[Any]],
    plan: str | None,
    accepted: bool,
    unfinished: list[str],
) -> str:
    parts = ["Dry run: no chat folder was changed."]
    if unfinished:
        flag = " --accept-name-only" if _accepted_name_only(root, unfinished[0]) else ""
        parts.append(f"First finish the interrupted run: --yes --plan {unfinished[0]}{flag}.")
    if plan:
        flag = " --accept-name-only" if accepted else ""
        parts.append(
            f"Show the user every pair under `ready` with its evidence, and only after an explicit "
            f"yes run again with --yes --plan {plan}{flag}."
        )
    if groups["name_only"]:
        parts.append(
            "`name_only` folders match by name only, with no shared message as proof. Show them "
            "with the reason and unknown_history; only if the user accepts exactly that, dry-run "
            "again with --accept-name-only, plus --skip OLD_ID for each one they did not recognise."
        )
    if groups["needs_user"]:
        parts.append("`needs_user` folders are left alone until the user decides.")
    if groups["not_found"]:
        parts.append(
            "`not_found` folders have no chat on LINE any more (probably left); keep them."
        )
    if not any(groups.values()):
        parts.append("Every folder already has a current chat ID.")
    return " ".join(parts)


# ---------------------------------------------------------------- apply


@dataclass
class Run:
    root: Path
    plan: str
    self_mid: str = ""

    @property
    def base(self) -> Path:
        return self.root / MIGRATION_DIR

    def journal(self) -> dict[str, Any]:
        return read_private_json(self.base / f"run-{self.plan}.json", {"schema": 1, "rows": {}})

    def entry(self, row: dict[str, Any]) -> dict[str, Any]:
        return self.journal()["rows"].get(row["old_id"], {})

    def note(self, row: dict[str, Any], entry: dict[str, Any]) -> None:
        doc = self.journal()
        doc["rows"][row["old_id"]] = entry
        write_private_json(self.base / f"run-{self.plan}.json", doc)

    def temp(self, row: dict[str, Any]) -> Path:
        """Parses as a folder of the new ID (old layout), so even a plain sync would merge it."""
        return self.root / f"{store.safe_id(row['new_id'])}__migrating-{self.plan}"


def load_plan(root: Path, plan: str, accept_name_only: bool) -> dict[str, Any]:
    path = root / MIGRATION_DIR / f"plan-{plan}.json"
    again = "nothing was changed. Run the dry run again and show the user the new plan."
    try:
        payload = read_private_json(path, None)
    except MigrationError:
        payload = {}
    if payload is None:
        raise Stop("plan_not_found", f"there is no saved plan {plan}; {again}", EXIT_DECIDE)
    if not payload or plan_digest(payload) != plan or payload["archive_root"] != str(root):
        raise Stop("plan_changed", f"the saved plan was altered or moved; {again}", EXIT_DECIDE)
    if payload["accept_name_only"] != accept_name_only:
        raise Stop(
            "plan_changed",
            f"--accept-name-only must be given on the dry run and on --yes, or on neither; {again}",
            EXIT_DECIDE,
        )
    return payload


def changed_since_plan(root: Path, row: dict[str, Any]) -> str | None:
    source = root / row["folder"]
    if not source.is_dir():
        return "the folder is gone"
    if load_records(source)[2] != row["messages_sha256"]:
        return "its messages changed"
    expected = [row["target_folder"]] if row["target_folder"] else []
    if [p.name for p in chat_dirs(root, row["new_id"])] != expected:
        return "the folders of the new chat ID changed"
    if expected and load_records(root / expected[0])[1]:
        return "the folder of the new chat ID has unreadable lines"
    if not expected and (root / row["new_folder"]).exists():
        return f"{row['new_folder']} already exists"
    return None


def check_evidence(
    row: dict[str, Any], root: Path, config: Config, pages: int, self_mid: str
) -> dict[str, Any]:
    """Prove the row again right before it is changed. MigrationError when it no longer holds."""
    if row["evidence"] == "name_only":  # the name is all there is, so look it up again too
        again = {**row, "new_id": None, "status": None, "name_from": "state"}
        identify(again, None, config)
        if again["status"] or again["new_id"] != row["new_id"]:
            state = again["status"] or "another chat"
            status = "failed" if state in FAILED else "unproven"
            raise MigrationError(f"the chat name could not be confirmed again ({state})", status)
    facts = probe(row, root, config, pages, self_mid)
    allowed = {"proven", row["evidence"]}
    if facts["verdict"] not in allowed:
        status = "failed" if facts["verdict"] in FAILED else "unproven"
        raise MigrationError(f"the evidence no longer holds ({facts['verdict']})", status)
    if facts["verdict"] == "name_only" and (
        facts["reason"] != row.get("reason") or (facts["warnings"] and not row.get("warned"))
    ):  # the user accepted another situation than this one
        raise MigrationError(
            f"LINE's answers changed since the dry run (now: {facts['reason']}"
            f"{'; ' + '; '.join(facts['warnings']) if facts['warnings'] else ''})",
            "unproven",
        )
    return facts


def _unique(path: Path) -> Path:
    candidate, counter = path, 1
    while candidate.exists():
        counter += 1
        candidate = path.with_name(f"{path.name}-{counter}")
    return candidate


def make_backup(run: Run, row: dict[str, Any]) -> Path:
    """What a rollback needs, complete before the first change. A rename moves the messages
    untouched, so only state.json is copied, plus messages.jsonl when it has unreadable lines: the
    next sync rewrites that file without them. A merge copies both folders."""
    dest = _unique(run.base / f"backup-{run.plan}" / store.safe_id(row["old_id"]))
    partial = dest.with_name(dest.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True)
    source = run.root / row["folder"]
    try:
        partial.mkdir(parents=True, mode=0o700)
        if row["action"] == "merge":
            shutil.copytree(source, partial / "source", symlinks=True)
            shutil.copytree(run.root / row["target_folder"], partial / "target", symlinks=True)
            kept = [partial / "source", partial / "target"]
        else:
            (partial / "source").mkdir()
            if (source / store.STATE_NAME).exists():
                shutil.copy2(source / store.STATE_NAME, partial / "source" / store.STATE_NAME)
            if load_records(source)[1]:
                shutil.copy2(source / store.JSONL_NAME, partial / "source" / store.JSONL_NAME)
            kept = [source]
        ids = sorted({r["id"] for folder in kept for r in load_records(folder)[0]})
        write_private_json(partial / "message_ids.json", {"ids": ids})
        os.rename(partial, dest)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return dest


def backed_up_ids(backup: Path) -> set[str]:
    """Every message ID the folders had. Without this list nothing can be checked: an error."""
    path = backup / "message_ids.json"
    ids = (read_private_json(path, None) or {}).get("ids")
    if not isinstance(ids, list):
        raise MigrationError(f"{path} is missing or damaged, so nothing can be checked")
    return set(ids)


def migrate_row(run: Run, row: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
    backup = make_backup(run, row)
    problem = changed_since_plan(run.root, row)  # reading and copying took a while
    if problem:
        shutil.rmtree(backup, ignore_errors=True)
        raise MigrationError(problem, "changed_since_plan")
    entry = {
        "folder": row["folder"],
        "status": "started",
        "started_at": _now(),
        "backup": str(backup.relative_to(run.base)),
        "evidence": facts["verdict"],
        "reason": facts["reason"],
        "unknown_history": facts["unknown_history"],
        "gaps": facts["gaps"],
        "needs_backfill": facts["needs_backfill"],
        "warnings": facts["warnings"],
    }
    run.note(row, entry)  # from here on an interrupted run can be finished
    source = run.root / row["folder"]
    destination = run.temp(row) if row["action"] == "merge" else run.root / row["new_folder"]
    try:
        if destination.exists():
            raise MigrationError(f"{destination.name} already exists")
        os.rename(source, destination)
    except (OSError, MigrationError) as exc:
        return roll_back(run, row, entry, exc)
    return finish(run, row, entry)


def finish(run: Run, row: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """Complete a row whose folder was already moved; also how an interrupted run is resumed.

    Works forward from whatever is there now (a sync may have merged and extended it meanwhile) and
    only accepts a folder that holds every message both folders had.
    """
    backup = run.base / entry["backup"]
    try:
        if row["action"] == "merge":
            fold(run, row)
        found = chat_dirs(run.root, row["new_id"])
        if len(found) != 1:
            raise MigrationError(f"expected one folder for the new chat ID, found {len(found)}")
        missing = backed_up_ids(backup) - {r["id"] for r in load_records(found[0])[0]}
        if missing:
            raise MigrationError(f"{len(missing)} archived message(s) are missing afterwards")
        entry = {**entry, "status": "done", "finished_at": _now(), "new_folder": found[0].name}
        write_state(run, row, entry, found[0])
        if load_state(found[0]).get("chat_id") != row["new_id"]:
            raise MigrationError("state.json could not be read back")
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, undo this row
        return roll_back(run, row, entry, exc)
    try:
        run.note(row, entry)
    except (OSError, MigrationError) as exc:  # the folder is complete; a rerun records it
        message = f"the folder was migrated, but the journal was not written; run again: {exc}"
        return {"status": "failed", "error": {"kind": "local_io", "message": message}}
    return {"status": "migrated"}


def fold(run: Run, row: dict[str, Any]) -> None:
    """Merge the moved folder into the new ID's folder; a no-op when a sync already did it."""
    temp = run.temp(row)
    if not temp.is_dir():
        return
    kept, _ = store.merge_chat_dirs(run.root, row["new_id"])
    target = run.root / row["target_folder"]
    emptied = target if kept == temp else temp
    if emptied.is_dir():
        _move_leftovers(emptied, kept)
    if kept == temp:
        os.rename(temp, target)


def _move_leftovers(source: Path, target: Path) -> None:
    """Move what store.merge_chat_dirs leaves behind (such as `files/*.digest/` folders)."""
    if (source / store.JSONL_NAME).exists():
        raise MigrationError(f"{source.name} was not merged")
    for sub in (store.FILES_DIRNAME, "."):
        folder = source / sub
        if not folder.is_dir():
            continue
        for entry in sorted(folder.iterdir()):
            dest = target / sub / entry.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.rename(entry, store._suffixed(dest.parent, dest.name) if dest.exists() else dest)
        folder.rmdir()


def write_state(run: Run, row: dict[str, Any], entry: dict[str, Any], folder: Path) -> None:
    """Point state.json at the new ID. Every other key keeps its current value."""
    load_state(folder)  # raises when unreadable; read_state would silently start afresh
    state = store.read_state(folder / store.STATE_NAME, row["new_id"])
    before = load_state(run.base / entry["backup"] / "source")
    state["chat_id"] = row["new_id"]
    store.note_self_mid(state, run.self_mid)
    state["self_mid"] = run.self_mid
    if not state.get("name") and row.get("name_from") != "folder":
        state["name"] = row["name"]  # a folder label may be cut: the next sync looks the name up

    known = {(g.get("after_id"), g.get("before_id")) for g in state["gaps"] if isinstance(g, dict)}
    own = [{**g, "detected_at": entry["finished_at"], "plan": run.plan} for g in entry["gaps"]]
    for gap in [*(before.get("gaps") or []), *own]:
        if isinstance(gap, dict) and (gap.get("after_id"), gap.get("before_id")) not in known:
            known.add((gap.get("after_id"), gap.get("before_id")))
            state["gaps"].append(gap)

    record = {
        "old_id": row["old_id"],
        "evidence": entry["evidence"],
        "unknown_history": entry["unknown_history"],
        "plan": run.plan,
        "migrated_at": entry["finished_at"],
    }
    history = [*(before.get("id_migrations") or []), *(state.get("id_migrations") or [])]
    history = {m["old_id"]: m for m in history if isinstance(m, dict) and m.get("old_id")}
    state["id_migrations"] = [*({**history, row["old_id"]: record}).values()]
    store.write_json(folder / store.STATE_NAME, state)


# ---------------------------------------------------------------- rollback


def roll_back(
    run: Run, row: dict[str, Any], entry: dict[str, Any], cause: Exception
) -> dict[str, Any]:
    """Put one row back. Folders are only ever moved here, never overwritten or deleted."""
    message = str(cause) or cause.__class__.__name__
    out: dict[str, Any] = {"error": {"kind": "migration_failed", "message": message}}
    try:
        undo = _undo_merge if row["action"] == "merge" else _undo_rename
        aside = undo(run, row, entry)
        out["status"] = "rolled_back"
        if aside:
            out["moved_aside"] = str(aside)
    except Exception as exc:  # noqa: BLE001 - report both problems, touch nothing more
        out["status"] = "rollback_failed"
        out["error"]["rollback"] = str(exc) or exc.__class__.__name__
    try:
        run.note(row, {**entry, "status": out["status"]})
    except (OSError, MigrationError) as exc:
        runner.log(f"warning: could not write the journal: {exc}")
    return out


def _undo_rename(run: Run, row: dict[str, Any], entry: dict[str, Any]) -> None:
    source = run.root / row["folder"]
    if source.is_dir():
        return  # it was never moved
    found = chat_dirs(run.root, row["new_id"])
    if len(found) > 1:  # a sync made another one meanwhile; ours has the name this run gave it
        found = [p for p in found if p.name == row["new_folder"]]
    if len(found) != 1:
        raise MigrationError(f"expected one folder for the new chat ID, found {len(found)}")
    os.rename(found[0], source)  # with everything in it, newer messages included
    state = load_state(source)
    if state.get("chat_id") == row["new_id"]:
        state["chat_id"] = row["old_id"]
        # The account ID it was saved under: the next dry run must see that the IDs changed.
        before = load_state(run.base / entry["backup"] / "source").get("self_mid")
        if before:
            store.note_self_mid(state, before)
        else:
            state.pop("self_mid", None)
        for key in ("gaps", "id_migrations"):  # only what this run added; newer values stay
            state[key] = [
                item
                for item in state.get(key) or []
                if not (isinstance(item, dict) and item.get("plan") == run.plan)
            ]
        store.write_json(source / store.STATE_NAME, state)


def _undo_merge(run: Run, row: dict[str, Any], entry: dict[str, Any]) -> Path | None:
    source, target = run.root / row["folder"], run.root / row["target_folder"]
    if source.is_dir():
        return None  # it was never moved
    backup = run.base / entry["backup"]
    known = backed_up_ids(backup)  # before anything is moved
    aside = _unique(backup / "aside")
    aside.mkdir()
    for folder in chat_dirs(run.root, row["new_id"]):
        os.rename(folder, aside / folder.name)

    # The target first: while the source is missing, a rerun knows that this is unfinished.
    def add_newer(folder: Path) -> None:
        _add_newer(run, backup, folder, known)

    _restore(run, backup / "target", target, add_newer)
    _restore(run, backup / "source", source)
    return aside


def _add_newer(run: Run, backup: Path, folder: Path, known: set[str]) -> None:
    """Give the copy of the target what the folders moved aside received after the backup."""
    base, source = load_state(folder), load_state(backup / "source")
    state = base
    asides = backup.glob("aside*/*")
    for current in sorted(asides, key=lambda p: (len(p.parent.name), p)):  # oldest first
        newer = [r for r in load_records(current)[0] if r["id"] not in known]
        store.append_jsonl(folder / store.JSONL_NAME, newer)
        known |= {r["id"] for r in newer}
        state = _newer_state(run, state, base, source, load_state(current))
    if state != base:
        store.write_json(folder / store.STATE_NAME, state)


def _newer_state(
    run: Run,
    state: dict[str, Any],
    base: dict[str, Any],
    source: dict[str, Any],
    current: dict[str, Any],
) -> dict[str, Any]:
    """`state` plus every value of `current` that is in neither backup (`base`, `source`) and was
    not added by this run."""
    out = dict(state)
    for key, value in current.items():
        if key in ("gaps", "id_migrations"):
            seen = [*(out.get(key) or []), *(source.get(key) or [])]
            added = [
                item
                for item in value or []
                if item not in seen
                and not (isinstance(item, dict) and item.get("plan") == run.plan)
            ]
            if added:
                out[key] = [*(out.get(key) or []), *added]
        elif key == "failed_files":
            old = [base.get(key) or {}, source.get(key) or {}]
            added = {k: v for k, v in (value or {}).items() if v not in [o.get(k) for o in old]}
            if added:
                out[key] = {**(out.get(key) or {}), **added}
        elif key == "former_self_mids":
            continue  # follows self_mid; the merge also put the source's own MIDs here
        elif value not in (base.get(key), source.get(key)):
            if key == "self_mid":
                store.note_self_mid(out, value)
            out[key] = value
    return out


def _restore(run: Run, copy: Path, dest: Path, amend: Any = None) -> None:
    """`amend` completes the copy before it becomes visible as `dest`."""
    if dest.exists():
        raise MigrationError(f"{dest.name} exists, so its backup {copy} was not restored")
    tmp = run.base / "restoring"
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(copy, tmp, symlinks=True)
    if amend:
        amend(tmp)
    os.rename(tmp, dest)


# ---------------------------------------------------------------- apply: the run


def record_mapping(run: Run, row: dict[str, Any], entry: dict[str, Any]) -> None:
    path = run.base / MAP_NAME
    doc = read_private_json(path, {"schema": 1, "chats": []})
    item = {
        "old_id": row["old_id"],
        "new_id": row["new_id"],
        "name": row["name"],
        "old_folder": row["folder"],
        "new_folder": entry["new_folder"],
        "action": row["action"],
        "evidence": entry["evidence"],
        "reason": entry["reason"],
        "unknown_history": entry["unknown_history"],
        "plan": run.plan,
        "migrated_at": entry["finished_at"],
    }
    if item not in doc["chats"]:
        doc["chats"] = [c for c in doc["chats"] if c["old_id"] != row["old_id"]] + [item]
        write_private_json(path, doc)


def apply_plan(args: argparse.Namespace, config: Config) -> tuple[dict[str, Any], int]:
    root = config.archive_root
    list_dirs(root)  # an unreadable archive stops here
    run = Run(root, args.plan)
    plan = load_plan(root, args.plan, args.accept_name_only)
    rows = plan["rows"]
    pages = max(args.max_pages, plan.get("max_pages", 0))  # never less than what found the evidence
    outcome: dict[str, dict[str, Any]] = {}
    error: dict[str, Any] | None = None
    code = EXIT_OK
    pending = []
    for row in rows:
        moved = not (root / row["folder"]).is_dir() and bool(chat_dirs(root, row["new_id"]))
        if run.entry(row).get("status") == "done" and moved:  # not put back by hand since
            outcome[row["old_id"]] = {"status": "already_done"}
        else:
            pending.append(row)

    if pending:
        require_no_watcher(config)
        run.self_mid = live_self_mid(config)
        if run.self_mid != plan["self_mid"]:
            raise Stop(
                "account_changed",
                "another LINE account is signed in than at the dry run; nothing was changed.",
                EXIT_DECIDE,
            )
    fresh = []
    for row in pending:  # finish what an interrupted run left half done, before anything else
        entry = run.entry(row)
        if entry.get("status") in UNFINISHED and not (root / row["folder"]).is_dir():
            outcome[row["old_id"]] = finish(run, row, entry)
        else:
            fresh.append(row)

    for row in fresh:
        problem = _try(changed_since_plan, root, row)
        if problem:
            outcome[row["old_id"]] = {"status": "changed_since_plan", "message": problem}
            error = {
                "kind": "plan_changed",
                "message": "The archive changed since the dry run, so no further folder was "
                "changed. Run the dry run again and show the user the new plan.",
                "retryable": False,
            }
            code = EXIT_DECIDE
    for index, row in enumerate([] if error else fresh):
        if index and args.delay > 0:
            _sleep(args.delay)
        runner.log(f"migrating folder {index + 1} of {len(fresh)}")
        try:
            facts = check_evidence(row, root, config, pages, run.self_mid)
            require_no_watcher(config)  # reading took a while
            outcome[row["old_id"]] = migrate_row(run, row, facts)
        except Stop as exc:
            error, code = exc.error, exc.code
            break
        except MigrationError as exc:
            outcome[row["old_id"]] = {"status": exc.status, "message": str(exc)}
            if exc.status == "changed_since_plan":
                code = EXIT_DECIDE
        except OSError as exc:  # the backup or the journal failed: nothing was changed yet
            problem = {"kind": "local_io", "message": str(exc)}
            outcome[row["old_id"]] = {"status": "failed", "error": problem}

    results, warnings = [], []
    for row in rows:
        entry = run.entry(row)
        done = outcome.get(row["old_id"], {}).get("status") in ("migrated", "already_done")
        result = {
            "folder": row["folder"],
            "old_id": row["old_id"],
            "new_id": row["new_id"],
            "name": row["name"],
            "action": row["action"],
            "evidence": entry.get("evidence") or row["evidence"],
            "new_folder": entry.get("new_folder") or row["new_folder"],
            "backup": str(run.base / entry["backup"]) if entry else None,
            "unknown_history": entry.get("unknown_history"),
            "needs_backfill": entry.get("needs_backfill", False),
            "warnings": entry.get("warnings", []),
            **outcome.get(row["old_id"], {"status": "not_attempted"}),
        }
        results.append(result)
        if done:
            try:
                record_mapping(run, row, entry)
            except (OSError, MigrationError) as exc:
                warnings.append(f"{MAP_NAME} was not updated for {row['folder']}: {exc}")

    statuses = [r["status"] for r in results]
    if warnings or {"failed", "rolled_back", "rollback_failed"} & set(statuses):
        code = EXIT_FAIL
    elif code == EXIT_OK and "unproven" in statuses:
        code = EXIT_DECIDE
    finished = [r for r in results if r["status"] in ("migrated", "already_done")]
    report = {
        "mode": "apply",
        "plan": run.plan,
        "migrated": len(finished) == len(results),
        "archive_root": str(root),
        "results": results,
        "summary": {s: statuses.count(s) for s in dict.fromkeys(statuses)},
        "id_map": str(run.base / MAP_NAME),
        "sync_next": [r["new_id"] for r in finished],  # an interrupted run never reported its own
        "config_references": config_references(
            config, {r["old_id"]: r["new_id"] for r in finished}
        ),
        "warnings": [*config.warnings, *warnings],
        "message": (
            "Sync each chat under sync_next by its ID (not --all), with --backfill where "
            "needs_backfill is true. Tell the user every unknown_history range: messages written "
            "then are not in the archive and LINE does not serve them. Backups stay until the user "
            "deletes them."
        ),
    }
    if error:
        report["error"] = error
    return report, code


def _try(check: Any, root: Path, row: dict[str, Any]) -> str | None:
    try:
        return check(root, row)
    except OSError as exc:
        return f"it cannot be read: {exc.strerror or exc}"


# ---------------------------------------------------------------- command line


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate_archive.py",
        description="Re-bind archive folders to new chat IDs after the login channel changed. "
        "Dry run unless --yes is given.",
        epilog="Exit codes: 0 ok, 1 failure, 2 usage, 3 needs the user.",
    )
    parser.add_argument(
        "--map",
        action="append",
        default=[],
        metavar="OLD_ID=NEW_ID",
        help="dry run: the chat for a folder whose name is missing, changed or ambiguous "
        "(repeatable; a shared message is still required)",
    )
    parser.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="OLD_ID",
        help="dry run: leave this folder out of the plan, e.g. a name-only match the user did not "
        "recognise (repeatable)",
    )
    parser.add_argument(
        "--accept-name-only",
        action="store_true",
        help="also apply folders matched by name only (the user accepted that there is no proof); "
        "needed on the dry run and on --yes",
    )
    parser.add_argument(
        "--max-pages",
        type=positive_int,
        default=DEFAULT_MAX_PAGES,
        metavar="N",
        help=f"history pages of 100 read per chat for evidence (default {DEFAULT_MAX_PAGES}; "
        "--yes reads at least as many as its dry run)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        metavar="SECONDS",
        help=f"pause between folders (default {DEFAULT_DELAY:g})",
    )
    parser.add_argument("--yes", action="store_true", help="the user approved this plan: apply it")
    parser.add_argument("--plan", metavar="HASH", help="`plan` of the dry run; required with --yes")
    parser.add_argument("--json", action="store_true", help="accepted for symmetry; always JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    runner.configure_stdio()
    args = build_parser().parse_args(argv)
    try:
        if args.delay < 0:
            raise Stop("usage", "--delay must be >= 0", EXIT_USAGE)
        if args.yes != bool(args.plan):
            raise Stop("usage", "--yes and --plan HASH go together (see the dry run)", EXIT_USAGE)
        if args.yes and (args.map or args.skip):
            raise Stop(
                "usage",
                "--map and --skip belong to the dry run; the plan fixes the pairs",
                EXIT_USAGE,
            )
        if args.plan and not re.fullmatch(r"[0-9a-f]{12}", args.plan):
            raise Stop("usage", "--plan needs the 12-digit `plan` of the dry run", EXIT_USAGE)
        config, config_error = load_config_safe()
        if config_error:  # the default archive_root would be the wrong archive
            raise Stop("config_invalid", config_error, EXIT_USAGE)
        for warning in config.warnings:
            runner.log(f"warning: {warning}")
        if config.archive_root_typo:
            raise Stop(
                "config_invalid",
                f"{config.config_path}: `{config.archive_root_typo}` is not a setting; the archive "
                "folder is the top-level key `archive_root`. Nothing was read, because the default "
                "folder would be the wrong archive.",
                EXIT_USAGE,
            )
        report, code = (apply_plan if args.yes else dry_run)(args, config)
    except Stop as exc:
        report, code = {"error": exc.error}, exc.code
    except (OSError, MigrationError) as exc:
        report, code = {"error": {"kind": "local_io", "message": str(exc)}}, EXIT_FAIL
    if "error" in report and "mode" not in report:
        report = {"mode": "apply" if args.yes else "dry_run", "migrated": False, **report}
    runner.emit(report)
    return code


if __name__ == "__main__":
    sys.exit(main())
