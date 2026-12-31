#!/usr/bin/env python3
"""sync - keep a local archive of LINE chats (messages.jsonl, messages.md, files/).

Usage
  sync.py CHAT [--name NAME] [--types image,video,audio,file] [--max-bytes N] [--no-download]
              [--max-pages N] [--backfill]
  sync.py --all [same options]

An attachment that is archived without its file (an earlier --no-download, a failure, an older
version of this skill) is downloaded by a later ordinary sync while LINE still has it (files about 7
days, photos and videos about 14), a limited number per run. "missing_files" in the summary counts
what is still missing.

History is read in pages of 100 (`line messages --page --json`, newest first). A sync pages back
until it reaches the newest archived message, so missed messages are filled in; it stops after
--max-pages pages (default 10). A first sync reads one page unless --backfill is given, which keeps
paging back until LINE has no older history (or --max-pages is reached).

CHAT is a chat name or a full chat ID. One JSON document is printed on stdout (diagnostics go to
stderr); `--json` is accepted for symmetry and changes nothing.

Exit codes
  0  success (--all: every chat synced)
  1  `line` failed or could not be run (--all: at least one chat failed; the rest were synced)
  2  usage error
  3  CHAT is ambiguous or its lookup was incomplete: ask the user which chat (see candidates)
  4  CHAT matched nothing
"""

from __future__ import annotations

import argparse
import sys
import time
from bisect import bisect_right
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

if sys.version_info < (3, 11):  # noqa: UP036 - friendly message instead of an ImportError
    sys.exit("This script needs Python 3.11 or newer (found " + sys.version.split()[0] + ").")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from linecore import chatlist, emoji, media, msgtext, names, runner, store  # noqa: E402
from linecore.config import DOWNLOAD_TYPES, Config, load_config_safe  # noqa: E402
from linecore.render import render_markdown  # noqa: E402

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_DECIDE, EXIT_NOT_FOUND = 0, 1, 2, 3, 4
FETCH_LIMIT = 100  # upstream returns at most this many messages per history page
DEFAULT_MAX_PAGES = 10  # pages one sync reads at most (1000 messages)

# Catching up on attachments that were archived earlier without a file. No new download starts once
# a limit is reached; what is left waits for the next sync.
CATCH_UP_LIMIT = 20  # attempts per chat ...
CATCH_UP_SECONDS = 60.0  # ... and time per chat
CATCH_UP_TOTAL = 100  # the same for all chats of one run (--all)
CATCH_UP_TOTAL_SECONDS = 300.0

# Failures that say nothing about one attachment: stop trying the rest of this chat.
SYSTEMIC = {
    "not_logged_in",
    "session_replaced",
    "authentication_failed",
    "storage_invalid",
    "storage_unavailable",
    "storage_uncertain",
    "storage_config",
    "binary_missing",
    "exec_failed",
    "cancelled",
}
UNWRITABLE = "archive_unwritable"  # disk full, no permission: stop as well, but it may be this file
OUTAGE = SYSTEMIC | {UNWRITABLE, "network", "busy"}  # the next download would fail as well
ERRORS_IN_A_ROW = 3  # so many unexplained failures or timeouts in a row count as an outage too

_clock = time.monotonic  # indirection so tests can control the time


class SyncError(Exception):
    def __init__(self, error: dict[str, Any]):
        super().__init__(error.get("message", "sync failed"))
        self.error = error


@dataclass
class Options:
    types: tuple[str, ...]
    max_bytes: int
    download: bool = True
    tz: tzinfo | None = None  # None = local time
    max_pages: int = DEFAULT_MAX_PAGES
    backfill: bool = False


@dataclass
class Fetched:
    messages: list[dict[str, Any]]  # oldest first, unique IDs
    warnings: list[str]
    exhausted: bool = False  # LINE has no older history than the oldest fetched message
    pages: int = 0
    page_limit_hit: bool = False


@dataclass
class Job:
    """One chat of a run, from the pages just read until its summary is final."""

    chat_id: str
    name: str | None
    chat_dir: Path
    state: dict[str, Any]
    names: dict[str, str]
    now: datetime
    page: Fetched
    merged: store.MergeResult
    warnings: list[str]
    served: set[str]  # attachments LINE has just returned
    new_ids: set[str]  # new messages, with those of an interrupted run (see "unreported")
    self_mid: str | None
    times: list[int]  # of the archived messages LINE may still count, sorted
    stored: dict[str, str] = field(default_factory=dict)
    waiting: list[dict[str, Any]] = field(default_factory=list)  # no file yet, worth an attempt
    tried: set[str] = field(default_factory=set)  # attempts of this run (watch.py: of this step)
    new_files: list[dict[str, Any]] = field(default_factory=list)
    failed_files: list[dict[str, Any]] = field(default_factory=list)
    stopped: str = ""  # the error that every download would run into until it is solved
    missing: dict[str, Any] = field(default_factory=dict)
    left_behind: str | None = None  # the warning about attachments this run did not try
    gap: dict[str, Any] | None = None
    first_new: int | None = None
    total: int = 0
    summary: dict[str, Any] = field(default_factory=dict)

    @property
    def files_dir(self) -> Path:
        return self.chat_dir / store.FILES_DIRNAME

    @property
    def now_iso(self) -> str:
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")

    @property
    def now_ms(self) -> int:
        return int(self.now.timestamp() * 1000)


def _wants_name(entry: dict[str, Any]) -> bool:
    return not entry.get("name") or bool(entry.get("stale"))


@dataclass
class Syncer:
    config: Config
    options: Options
    binary: str | None = None
    _cache: dict[str, dict[str, Any]] | None = None
    _self_mid: str | None = None
    self_error: str | None = None  # why the last `whoami` gave no answer
    _active_names: dict[str, str] | None = None
    _notes: list[str] = field(default_factory=list)
    # Set by a caller that syncs several chats and calls catch_up() itself after the last one.
    defer_catch_up: bool = False
    arrived: set[str] = field(default_factory=set)  # new messages the caller archived itself
    later: list[Job] = field(default_factory=list)  # chats whose catch-up is not finished
    trouble: str = ""  # why the last chat's downloads ended early: the catch-up would fail as well
    _errors: int = 0  # unexplained failures in a row

    # ------------------------------------------------------------ helpers

    def _error_from(self, result: runner.LineResult) -> dict[str, Any]:
        if result.error:
            return result.error.to_dict()
        return {"kind": "error", "message": "line failed", "retryable": False}

    def self_mid(self) -> str | None:
        """The MID of the logged-in account. Only an answer is remembered, never a failure."""
        if self._self_mid is None:
            result = runner.run_line(["whoami", "--json"], config=self.config, binary=self.binary)
            data = result.data if result.ok else None
            if isinstance(data, dict) and isinstance(data.get("mid"), str):
                self._self_mid = data["mid"]
                self.self_error = None
            else:
                self.self_error = result.error.kind if result.error else "bad_output"
        return self._self_mid

    def active_name(self, chat_id: str) -> str | None:
        """Name of an active chat from the text listing (one call per run, best effort)."""
        if self._active_names is None:
            try:
                rows, _ = chatlist.fetch_active_chats(config=self.config, binary=self.binary)
                self._active_names = chatlist.named_only(rows)
            except Exception:  # noqa: BLE001 - a failed lookup must never fail the sync
                self._active_names = {}
        return self._active_names.get(chat_id)

    def _page(self, chat_id: str, cursor: str | None) -> runner.LineResult:
        args = ["messages", chat_id, "--page", "--json", "--limit", str(FETCH_LIMIT)]
        if cursor:
            args += ["--cursor", cursor]
        return runner.run_line(args, config=self.config, binary=self.binary)

    def fetch(self, chat_id: str, newest: tuple[int, str] | None = None) -> Fetched:
        """Read history pages, newest first, until the archive is reached.

        ``newest`` is ``(created_time, id)`` of the newest archived message (None: no archive).
        Without an archive one page is read, unless ``backfill`` is on. Reading stops early when
        LINE says the history is exhausted or after ``max_pages`` pages.
        """
        opts = self.options
        out = Fetched(messages=[], warnings=[])
        seen: set[str] = set()
        cursor: str | None = None
        while True:
            result = self._page(chat_id, cursor)
            data = result.data if result.ok else None
            items = data.get("messages") if isinstance(data, dict) else None
            if not isinstance(items, list):
                error = (
                    self._error_from(result)
                    if not result.ok
                    else {
                        "kind": "unexpected_output",
                        "message": "`line messages --page --json` did not return a page",
                        "retryable": False,
                    }
                )
                if out.pages == 0:
                    raise SyncError(error)
                out.warnings.append(
                    f"stopped reading older history after {out.pages} page(s): "
                    f"{error.get('message', 'line failed')}"
                )
                break
            out.pages += 1
            out.warnings += result.warnings
            good = [m for m in items if isinstance(m, dict) and isinstance(m.get("id"), str)]
            if len(good) != len(items):
                out.warnings.append(f"ignored {len(items) - len(good)} malformed message item(s)")
            for item in good:
                if item["id"] not in seen:
                    seen.add(item["id"])
                    out.messages.append(item)
            next_cursor = data.get("next_cursor")
            if data.get("exhausted") is True or not isinstance(next_cursor, str) or not next_cursor:
                out.exhausted = data.get("exhausted") is True
                break
            if not opts.backfill and (newest is None or _reaches(out.messages, newest)):
                break
            if out.pages >= opts.max_pages:
                out.page_limit_hit = True
                break
            cursor = next_cursor
        out.messages.sort(key=lambda r: (_time(r), _id_key(r["id"])))
        return out

    def _text_fallback(self, chat_id: str, records: list[dict[str, Any]], now_ms: int) -> bool:
        """Fill missing sender names from `messages --show-ids` text (once per sync of a chat).

        Returns True when the names cache gained at least one name.
        """
        result = runner.run_line(
            ["messages", chat_id, "--limit", str(FETCH_LIMIT), "--show-ids"],
            config=self.config,
            binary=self.binary,
        )
        if not result.ok or not result.text:
            return False
        by_message = msgtext.parse_sender_names(result.text)
        gained = False
        for rec in records:
            mid, name = rec.get("from"), by_message.get(str(rec.get("id")))
            if (
                name
                and isinstance(mid, str)
                and mid
                and _wants_name((self._cache or {}).get(mid, {}))
            ):
                self._cache[mid] = {"name": name, "ts": now_ms, "source": "messages-text"}
                gained = True
        return gained

    # ------------------------------------------------------------ attachments

    def _record(self, job: Job, message_id: str, record: dict[str, Any] | None) -> None:
        """Set (None: remove) what state.json says about one attachment, right away."""
        if not job.chat_dir.is_dir():
            return  # deleted by the user in the meantime: it must not come back
        path = job.chat_dir / store.STATE_NAME
        job.state = store.read_state(path, job.chat_id)
        if record is None:
            job.state["failed_files"].pop(message_id, None)
        else:
            job.state["failed_files"][message_id] = record
        store.write_json(path, job.state)

    def _attempt(self, job: Job, rec: dict[str, Any]) -> str:
        """Download one attachment and note the outcome.

        Returns "" or, when the next download would fail as well, the error to report.
        """
        opts, mid = self.options, rec["id"]
        sid, kind = store.safe_id(mid), media.kind_of(rec)
        previous = _failure(job, rec)
        job.tried.add(mid)
        try:
            # In case the process is killed meanwhile: the next sync then tries the others first.
            note = media.DownloadResult(False, reason="interrupted", kind="interrupted")
            self._record(job, mid, media.failure_record(rec, note, job.now_iso, previous))
            result = media.download_attachment(
                job.chat_id,
                rec,
                job.files_dir,
                max_bytes=opts.max_bytes,
                config=self.config,
                binary=self.binary,
                tz=opts.tz,
            )
        except OSError as exc:
            message = f"cannot write the archive: {exc.strerror or exc}"
            result = media.DownloadResult(
                False, reason=UNWRITABLE, kind=UNWRITABLE, message=message
            )
        outcome = None
        if result.kind in SYSTEMIC:
            outcome = previous
            job.tried.discard(mid)
        elif not result.ok:
            outcome = media.failure_record(rec, result, job.now_iso, previous)
        with suppress(OSError):  # then the note above stays; _save() warns
            self._record(job, mid, outcome)
        if not job.chat_dir.is_dir():
            return ""  # whatever happened, it says nothing about the other chats
        if result.ok and result.path:
            job.stored[sid] = result.path.name
            job.new_files.append(
                {
                    "message_id": mid,
                    "type": kind,
                    "path": str(result.path),
                    "file": f"{store.FILES_DIRNAME}/{result.path.name}",
                    "bytes": result.size,
                }
            )
            self._errors = 0
            return ""
        job.failed_files.append(
            {
                "message_id": mid,
                "type": kind,
                "reason": result.reason,
                "kind": result.kind,
                "message": result.message,
            }
        )
        self._errors = self._errors + 1 if result.kind in ("error", "timeout") else 0
        if result.kind not in OUTAGE and self._errors < ERRORS_IN_A_ROW:
            return ""
        error = f"stopped downloading attachments ({result.kind}): {result.message}"
        if result.kind in SYSTEMIC or result.kind == UNWRITABLE:
            job.stopped = error
            _warn(job, error)
        return error

    def _open(self, job: Job, rec: dict[str, Any]) -> bool:
        """No file yet, of a type to download, and an attempt now or later may succeed."""
        return (
            self.options.download
            and media.kind_of(rec) in self.options.types
            and store.safe_id(rec["id"]) not in job.stored
            and media.should_retry(
                _failure(job, rec), self.options.max_bytes, served=rec["id"] in job.served
            )
            and not self._out_of_reach(job, rec)
        )

    def _due(self, job: Job) -> list[dict[str, Any]]:
        """The waiting attachments to try now."""
        return [
            rec
            for rec in job.waiting
            if rec["id"] not in job.tried
            and self._open(job, rec)
            and not media.paused(_failure(job, rec), job.now_ms)
        ]

    def _out_of_reach(self, job: Job, rec: dict[str, Any]) -> str | None:
        if rec.get("possibly_unsent_at"):  # LINE left it out of the range it had just returned
            return "message_not_found"
        return media.out_of_reach(
            _time(rec),
            job.now_ms,
            len(job.times) - bisect_right(job.times, _time(rec)),
            served=rec["id"] in job.served,
            failure=_failure(job, rec),
        )

    def catch_up(
        self,
        *,
        files: int | None = None,
        seconds: float | None = None,
        pause: Callable[[], None] | None = None,
    ) -> str:
        """Download attachments that earlier syncs left out, for every chat in ``later``.

        The first to expire comes first, whichever chat it is in (see _order). ``files`` and
        ``seconds`` bound this call (default: the run's limits); ``pause`` runs between two
        downloads.

        Returns "" or the error that ended it, which every other download would run into as well.
        Afterwards the summaries are up to date, and ``later`` has the chats with attachments that
        another call can try, now or after their pause.
        """
        files = CATCH_UP_TOTAL if files is None else files
        seconds = CATCH_UP_TOTAL_SECONDS if seconds is None else seconds
        trouble, self.trouble, self._errors = self.trouble, "", 0
        jobs = [job for job in self.later if job.chat_dir.is_dir()]
        for job in jobs:  # watch.py calls this long after the sync
            job.now = datetime.now(UTC)
            job.state = store.read_state(job.chat_dir / store.STATE_NAME, job.chat_id)
            if job.stopped != trouble:
                job.stopped = ""  # over: LINE has answered since
        queue = [] if trouble else [(job, rec) for job in jobs for rec in self._due(job)]

        began = _clock()
        used: dict[str, tuple[int, float]] = {}  # chat ID -> attempts, seconds
        touched: set[str] = set()
        attempts = 0
        for job, rec in sorted(queue, key=lambda item: _order(*item)):
            start = _clock()
            if attempts >= files or start - began >= seconds:
                break
            tried, spent = used.get(job.chat_id, (0, 0.0))
            if tried >= CATCH_UP_LIMIT or spent >= CATCH_UP_SECONDS:
                continue
            if not job.chat_dir.is_dir():
                continue  # deleted by the user in the meantime
            touched.add(job.chat_id)
            job.stored = media.index_files(job.files_dir)
            if store.safe_id(rec["id"]) in job.stored:
                continue  # another sync has saved it in the meantime
            if attempts and pause:
                pause()
            attempts += 1
            trouble = self._attempt(job, rec)
            used[job.chat_id] = (tried + 1, spent + _clock() - start)
            if trouble:
                break
        stopped = next((job.stopped for job in jobs if job.stopped), "")
        for job in jobs:
            if stopped and self._due(job):
                job.stopped = stopped
                _warn(job, stopped)
                touched.add(job.chat_id)
            if job.chat_id in touched:
                self._save(job)
            elif store.UNREPORTED in job.state:
                self._reported(job)
            job.summary.update(self._summary(job))
            job.served -= job.tried  # LINE's answer is known now
            job.tried.clear()
            job.waiting = [rec for rec in job.waiting if self._open(job, rec)]
        self.later = [job for job in jobs if job.waiting]
        return trouble

    # ------------------------------------------------------------ one chat

    def sync_chat(self, chat_id: str, name_hint: str | None = None) -> dict[str, Any]:
        """Sync one chat and return its summary.

        With ``defer_catch_up`` the chat is added to ``later``, and catch_up() completes the
        summary that was returned.
        """
        cfg, opts = self.config, self.options
        root = cfg.archive_root
        warnings: list[str] = list(cfg.warnings)
        now = datetime.now(UTC)
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        now_ms = int(now.timestamp() * 1000)

        repo = enclosing_git_repo(root)
        if repo:
            warnings.append(
                f"archive_root ({root}) is inside the git repository {repo}. Chat archives are "
                "private: move archive_root outside the repo or make sure it is git-ignored, and "
                "never commit or publish it."
            )

        chat_dir, merge_warnings = store.merge_chat_dirs(root, chat_id)
        warnings += merge_warnings
        existing: list[dict[str, Any]] = []
        state = store.new_state(chat_id)
        if chat_dir is not None:
            existing, read_warnings = store.read_jsonl(chat_dir / store.JSONL_NAME)
            warnings += read_warnings
            state = store.read_state(chat_dir / store.STATE_NAME, chat_id)

        archived = [(_time(r), r["id"]) for r in existing if _time(r) > 0]
        page = self.fetch(chat_id, max(archived) if archived else None)
        self.trouble, self._errors = "", 0  # LINE has answered
        fetched = page.messages
        warnings += page.warnings
        if not fetched and chat_dir is None:
            warnings.append("the chat has no messages to archive yet")
            return summary_for(chat_id, name_hint, None, warnings=warnings)

        merged = store.merge_window(
            existing, fetched, now_iso=now_iso, history_exhausted=page.exhausted
        )
        records = merged.records

        # --- names
        if self._cache is None:
            self._cache = names.load_cache(root)
        changed, name_warnings = names.refresh_names(
            names.mids_in(records) + ([chat_id] if chat_id[:1].lower() == "u" else []),
            self._cache,
            now_ms=now_ms,
            config=cfg,
            binary=self.binary,
        )
        warnings += name_warnings
        unresolved = [
            m
            for m in dict.fromkeys(names.mids_in(records))
            if m[:1].lower() == "u" and not self._cache.get(m, {}).get("name")
        ]
        # a kept (stale) name can only be refreshed for someone who wrote in the fetched pages
        stale = any(self._cache.get(r.get("from") or "", {}).get("stale") for r in fetched)
        if (unresolved or stale) and self._text_fallback(chat_id, records, now_ms):
            changed = True
            if unresolved and all(self._cache.get(m, {}).get("name") for m in unresolved):
                warnings = [w for w in warnings if w not in name_warnings]
        name_by_mid = names.name_map(self._cache)
        contact = self._cache.get(chat_id, {}) if chat_id[:1].lower() == "u" else {}
        # a kept (stale) contact name may be older than the name the archive already has
        fresh_name = name_hint or (None if contact.get("stale") else contact.get("name"))
        if not fresh_name and not state.get("name"):  # name unknown: look it up, else id-only
            fresh_name = self.active_name(chat_id)
        chat_name = fresh_name or state.get("name")
        if not chat_name and chat_dir is not None:
            chat_name = store.folder_label(chat_dir, chat_id)
        chat_name = chat_name or contact.get("name")

        # --- folder (keyed by ID; only the name part of the folder changes on a rename)
        wanted = store.folder_name(chat_id, chat_name) if chat_name else None
        try:
            root.mkdir(parents=True, exist_ok=True)
            if chat_dir is None:
                chat_dir = root / (wanted or store.folder_name(chat_id, chat_name))
                chat_dir.mkdir(parents=True, exist_ok=True)
            elif wanted and chat_dir.name != wanted:
                target = chat_dir.with_name(wanted)
                if target.exists() and not target.samefile(chat_dir):
                    warnings.append(f"could not rename {chat_dir.name} to {wanted}: target exists")
                else:
                    try:
                        chat_dir = chat_dir.rename(target)
                    except OSError as exc:
                        warnings.append(
                            f"could not rename the archive folder ({exc.strerror or exc}); "
                            "keeping the old name"
                        )
        except OSError as exc:
            raise SyncError(
                {
                    "kind": "archive_unwritable",
                    "message": f"cannot write the archive at {root}: {exc.strerror or exc}",
                    "retryable": False,
                    "hint": "Choose another archive_root (config.toml) or LINE_SKILL_ARCHIVE.",
                }
            ) from exc

        # --- messages.jsonl (truth) first; before it, the note that nobody has seen the new ones
        carried = _ids(state.pop(store.UNREPORTED, None))
        new_ids = {*merged.new_ids, *(r["id"] for r in records if r["id"] in carried)}
        if merged.new_ids:
            store.write_json(
                chat_dir / store.STATE_NAME, {**state, store.UNREPORTED: sorted(new_ids)}
            )
        jsonl = chat_dir / store.JSONL_NAME
        if merged.changed or (merged.new_ids and not jsonl.is_file()):
            store.write_jsonl(jsonl, records)
        elif merged.new_ids:
            by_id = {r["id"]: r for r in records}
            store.append_jsonl(jsonl, [by_id[i] for i in merged.new_ids])

        if merged.gap_possible and not any(
            g.get("before_id") == merged.gap_before_id for g in state["gaps"]
        ):
            state["gaps"].append(
                {
                    "after_id": merged.gap_after_id,
                    "before_id": merged.gap_before_id,
                    "detected_at": now_iso,
                }
            )

        if changed:
            names.save_cache(root, self._cache)

        live_mid = self.self_mid()
        if live_mid is None:
            warnings.append(
                f"could not check which account is logged in ({self.self_error}), so your own "
                'messages may not be labelled "Me"; the next successful sync corrects that'
            )
        gap = None
        if merged.gap_possible:
            gap = {
                "after_id": merged.gap_after_id,
                "before_id": merged.gap_before_id,
                "from": iso_utc(merged.gap_from_time),
                "to": iso_utc(merged.gap_to_time),
            }
            if page.page_limit_hit:
                why = (
                    f"after {page.pages} page(s) (--max-pages) the oldest fetched message "
                    f"({gap['to']}) is still newer than the last archived one ({gap['from']}); "
                    "sync again with a higher --max-pages to fill it"
                )
            else:
                why = (
                    f"reading older history stopped at {gap['to']}, after the last archived "
                    f"message ({gap['from']}), so the messages in between were not fetched; "
                    "sync again later, and if it persists LINE no longer serves them"
                )
            warnings.append(f"possible gap: {why}")

        job = Job(
            chat_id=chat_id,
            name=chat_name,
            chat_dir=chat_dir,
            state=state,
            names=name_by_mid,
            now=now,
            page=page,
            merged=merged,
            warnings=warnings,
            served={r["id"] for r in fetched if media.kind_of(r)},
            new_ids=new_ids,
            self_mid=live_mid,
            times=sorted(_time(r) for r in records if not r.get("possibly_unsent_at")),
            gap=gap,
        )
        state["failed_files"] = {
            k: v for k, v in state["failed_files"].items() if isinstance(v, dict)
        }
        job.stored = media.index_files(job.files_dir)

        # --- attachments: those of the new messages now, what earlier syncs left out afterwards
        # Without any served message nothing older can be found either; and under a chat ID that a
        # login change replaced, "not found" would wrongly be final for the new ID.
        job.waiting = [r for r in records if fetched and self._open(job, r)]
        new = {*job.new_ids, *self.arrived}
        first = [r for r in self._due(job) if r["id"] in new and r["id"] in job.served]
        if self._due(job):
            # Downloads can take minutes. If this process is killed meanwhile, the messages are
            # readable, and the next sync still reports them as new.
            self._save(job, finished=False)
        for rec in sorted(first, key=lambda r: _order(job, r)):
            job.stored = media.index_files(job.files_dir)
            if store.safe_id(rec["id"]) not in job.stored:
                self.trouble = self._attempt(job, rec)
            if self.trouble:
                break
        emoji_warnings = emoji.ensure(
            root,
            emoji.keys_in(records),
            now=now,
            download=opts.download and cfg.download_line_emoji,
        )[1]
        warnings += emoji_warnings
        self._save(job, finished=not (self.defer_catch_up or self._due(job)))
        job.summary = self._summary(job)
        self.later.append(job)
        if not self.defer_catch_up:
            self.catch_up()
            self.later = []
        return job.summary

    def _save(self, job: Job, *, finished: bool = True) -> None:
        """Write state.json and messages.md, and work out what is still missing.

        Both files are read again first: watch.py may have added messages during the downloads.
        ``finished`` False: the summary has not been returned yet, so the new messages are noted
        as unreported. An error while writing is raised the first time and a warning afterwards.
        """
        root = self.config.archive_root
        if not job.chat_dir.is_dir():
            return  # deleted by the user in the meantime
        records, _ = store.read_jsonl(job.chat_dir / store.JSONL_NAME)
        again = bool(job.missing)
        if again:  # the file has this run's state, or that of a later sync
            job.state = store.read_state(job.chat_dir / store.STATE_NAME, job.chat_id)
        state = job.state
        job.stored = media.index_files(job.files_dir)
        self._note_missing(job, records)

        newest = max(records, key=_time, default=None)
        if not again:
            store.note_self_mid(state, job.self_mid)
            state["name"] = job.name
            state["self_mid"] = job.self_mid or state.get("self_mid")
            state["last_sync_at"] = job.now_iso  # when LINE was read, not when a file was fetched
        state.update(
            {
                "newest_message_id": newest["id"] if newest else None,
                "newest_created_time": _time(newest) if newest else None,
            }
        )
        _set_unreported(job, finished=finished)
        emoji_index, _ = emoji.ensure(root, emoji.keys_in(records), now=job.now, download=False)
        rendered = render_markdown(
            records,
            chat_id=job.chat_id,
            chat_name=job.name,
            names=names.with_former_self(job.names, state),
            self_mid=state.get("self_mid"),  # the stored one when whoami failed
            files=job.stored,
            failures=state["failed_files"],
            gaps=[
                {"before_id": g.get("before_id"), "after_id": g.get("after_id")}
                for g in state["gaps"]
            ],
            synced_at=job.now,
            tz=self.options.tz,
            quiet_gap_days=self.config.render_quiet_gap_days,
            emoji=emoji.render_info(root, emoji_index),
        )
        try:
            store.atomic_write_text(job.chat_dir / store.MD_NAME, rendered.text)
            store.write_json(job.chat_dir / store.STATE_NAME, state)
        except OSError as exc:
            if not again:
                raise
            _warn(
                job,
                f"could not update {store.MD_NAME} and {store.STATE_NAME} after the downloads "
                f"({exc.strerror or exc}): solve that, then sync this chat again",
            )
        job.total = len(records)
        job.first_new = min(
            (rendered.first_line[i] for i in job.new_ids if i in rendered.first_line),
            default=None,
        )

    def _reported(self, job: Job) -> None:
        """The summary with the new messages is about to be printed."""
        path = job.chat_dir / store.STATE_NAME
        job.state = store.read_state(path, job.chat_id)
        if _set_unreported(job, finished=True):
            with suppress(OSError):  # they are then reported once more
                store.write_json(path, job.state)

    def _note_missing(self, job: Job, records: list[dict[str, Any]]) -> None:
        """Every attachment without a file gets a record in `failed_files` that says why."""
        cfg, opts = self.config, self.options
        ids = {r["id"] for r in records}
        failures = {
            k: v for k, v in job.state["failed_files"].items() if k in ids and isinstance(v, dict)
        }
        job.state["failed_files"] = failures
        missing: dict[str, Any] = {"count": 0, "reasons": {}, "oldest": None, "lost": 0}
        left: list[tuple[int, str]] = []  # time, why: not tried though the user's settings want it
        for rec in sorted(records, key=_time):
            mid, kind = rec["id"], media.kind_of(rec)
            if not kind or store.safe_id(mid) in job.stored:
                failures.pop(mid, None)
                continue
            failure = failures.get(mid) or {}
            reason = failure.get("reason") or "error"
            pending = media.should_retry(failure, opts.max_bytes, served=mid in job.served)
            if pending and mid not in job.tried:
                switched_off = kind not in cfg.download_types
                gone = self._out_of_reach(job, rec)
                if gone and switched_off and store.untried(failure) and reason not in media.LOST:
                    why = "type_excluded"  # the user's choice, not a loss
                elif gone:
                    why = gone
                elif kind not in opts.types:
                    why = "type_excluded"
                elif not opts.download:
                    why = "no_download"
                else:
                    why = "stopped" if job.stopped else "queued"
                # what a real attempt said stays, unless this run knows better
                outdated = gone or store.untried(failure)
                if outdated or (mid in job.served and reason in media.OUT_OF_HISTORY):
                    note = media.untried_record(rec, why, job.now_iso, failure)
                    if why == "type_excluded" and not switched_off:
                        note["this_run_only"] = True
                    if reason != why or failure.get("this_run_only") != note.get("this_run_only"):
                        failures[mid] = note
                    reason = why
                pending = not gone
                waits = opts.download and kind in opts.types and media.paused(failure, job.now_ms)
                if pending and not switched_off and not waits and reason != "undecryptable":
                    left.append((_time(rec), why))
            if pending:
                missing["count"] += 1
                missing["reasons"][reason] = missing["reasons"].get(reason, 0) + 1
                if missing["oldest"] is None and _time(rec) > 0:
                    missing["oldest"] = iso_utc(_time(rec))
            elif reason in media.LOST:
                missing["lost"] += 1
        job.missing = missing
        job.left_behind = self._left_behind(job, left) if left else None

    def _left_behind(self, job: Job, left: list[tuple[int, str]]) -> str:
        whys = {why for _, why in left}
        times = [created for created, _ in left if created > 0]
        since = f", the oldest from {iso_utc(min(times))}" if times else ""
        if not job.page.messages:
            advice = (
                "LINE returned no history at all for this chat ID, so syncing it again does not "
                "help. If the login changed, move the archive to the new chat IDs first "
                "(migrate_archive.py), then sync the new ID"
            )
        elif "stopped" in whys:
            advice = "solve the error named in these warnings, then sync this chat again"
        elif whys & {"no_download", "type_excluded"}:
            flags = [
                flag
                for flag, why in (("--no-download", "no_download"), ("--types", "type_excluded"))
                if why in whys
            ]
            advice = f"sync this chat again without {' or '.join(flags)}"
        else:
            advice = "sync this chat again to fetch more of them"
        return (
            f"{len(left)} attachment(s) of this chat are not saved yet{since} (see missing_files). "
            f"{media.RETENTION}, then they are lost: {advice}"
        )

    def _summary(self, job: Job) -> dict[str, Any]:
        unsent = [
            {
                "message_id": r["id"],
                "created_time": r.get("created_time"),
                "from": job.names.get(r.get("from") or "") or r.get("from"),
                "excerpt": _excerpt(r),
            }
            for r in job.merged.possibly_unsent
        ]
        return summary_for(
            job.chat_id,
            job.name,
            job.chat_dir,
            new_messages=len(job.new_ids),
            pages=job.page.pages,
            new_files=job.new_files,
            failed_files=job.failed_files,
            missing_files=job.missing,
            possibly_unsent=unsent,
            gap_possible=job.merged.gap_possible,
            gap=job.gap,
            warnings=[*job.warnings, *([job.left_behind] if job.left_behind else [])],
            total_messages=job.total,
            new_messages_from_line=job.first_new,
        )


# ---------------------------------------------------------------- module helpers


def _time(record: dict[str, Any] | None) -> int:
    value = (record or {}).get("created_time")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _failure(job: Job, record: dict[str, Any]) -> dict[str, Any] | None:
    return job.state["failed_files"].get(record["id"])


def _tried_at(job: Job, record: dict[str, Any]) -> str:
    """For sorting: attachments that were never tried come first."""
    failure = _failure(job, record)
    return "" if store.untried(failure) else str(failure.get("at") or "0")


def _order(job: Job, record: dict[str, Any]) -> tuple[bool, str, int]:
    """For sorting: the first to expire comes first.

    One that failed before goes behind all that were never tried, so it cannot block them. Those
    that LINE has probably dropped already go last. That LINE has just served the message rules this
    out for a photo, but not for a file.
    """
    kind = media.kind_of(record)
    expires = media.expires_ms(kind, _time(record))
    dropped = expires <= job.now_ms and (kind == "file" or record["id"] not in job.served)
    return dropped, _tried_at(job, record), expires


def _ids(value: Any) -> set[str]:
    return set(value) if isinstance(value, list) else set()


def _set_unreported(job: Job, *, finished: bool) -> bool:
    """Note this job's new messages as unreported, or as reported (``finished``).

    The IDs of another sync that was killed stay: nobody has seen those messages yet. Returns True
    when job.state has changed.
    """
    before = _ids(job.state.pop(store.UNREPORTED, None))
    after = before - job.new_ids if finished else before | job.new_ids
    if after:
        job.state[store.UNREPORTED] = sorted(after)
    return after != before


def _warn(job: Job, warning: str) -> None:
    if warning not in job.warnings:
        job.warnings.append(warning)


def _id_key(message_id: str) -> tuple[int, str]:
    return (int(message_id), "") if message_id.isdigit() else (0, message_id)


def _reaches(messages: list[dict[str, Any]], newest: tuple[int, str]) -> bool:
    """True when the fetched history goes back to (or past) the newest archived message."""
    newest_time, newest_id = newest
    return any(m["id"] == newest_id or 0 < _time(m) <= newest_time for m in messages)


def iso_utc(millis: int) -> str:
    return datetime.fromtimestamp(millis / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _excerpt(record: dict[str, Any], limit: int = 80) -> str:
    text = record.get("text")
    if isinstance(text, str) and text:
        one = " ".join(text.split())
        return one if len(one) <= limit else one[: limit - 3] + "..."
    kind = media.kind_of(record)
    return f"[{media.LABEL[kind]}]" if kind else ""


def enclosing_git_repo(path: Path) -> Path | None:
    """The nearest parent (or the path itself) that contains a `.git` entry."""
    try:
        start = path.resolve()
    except OSError:
        start = path
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def summary_for(
    chat_id: str,
    chat: str | None,
    archive_dir: Path | None,
    *,
    new_messages: int = 0,
    pages: int = 0,
    new_files: list[dict[str, Any]] | None = None,
    failed_files: list[dict[str, Any]] | None = None,
    missing_files: dict[str, Any] | None = None,
    possibly_unsent: list[dict[str, Any]] | None = None,
    gap_possible: bool = False,
    gap: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    total_messages: int = 0,
    new_messages_from_line: int | None = None,
) -> dict[str, Any]:
    return {
        "chat": chat,
        "chat_id": chat_id,
        "archive_dir": str(archive_dir) if archive_dir else None,
        "messages_md": str(archive_dir / store.MD_NAME) if archive_dir else None,
        "new_messages": new_messages,
        "new_messages_from_line": new_messages_from_line,
        "total_messages": total_messages,
        "pages": pages,
        "new_files": new_files or [],
        "failed_files": failed_files or [],
        "missing_files": missing_files or {"count": 0, "reasons": {}, "oldest": None, "lost": 0},
        "possibly_unsent": possibly_unsent or [],
        "gap_possible": gap_possible,
        "gap": gap,
        "warnings": warnings or [],
    }


def parse_types(value: str) -> tuple[str, ...]:
    chosen = [part.strip().lower() for part in value.split(",") if part.strip()]
    bad = [t for t in chosen if t not in DOWNLOAD_TYPES]
    if bad or not chosen:
        raise argparse.ArgumentTypeError(
            f"--types takes a comma-separated list of: {', '.join(DOWNLOAD_TYPES)}"
        )
    return tuple(dict.fromkeys(chosen))


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sync.py",
        description="Archive LINE chats locally: messages.jsonl, messages.md and downloaded files.",
        epilog="Exit codes: 0 ok, 1 failure, 2 usage, 3 ambiguous chat or incomplete lookup, "
        "4 chat not found.",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("chat", nargs="?", metavar="CHAT", help="chat name or full chat ID")
    target.add_argument("--all", action="store_true", help="sync every chat, one after another")
    parser.add_argument("--name", help="label for the archive folder when CHAT is a full ID")
    parser.add_argument(
        "--types",
        type=parse_types,
        help=f"attachment types to download (default from config: {','.join(DOWNLOAD_TYPES)})",
    )
    parser.add_argument(
        "--max-bytes", type=positive_int, help="skip attachments larger than this many bytes"
    )
    parser.add_argument(
        "--no-download", action="store_true", help="archive text only; download no attachments"
    )
    parser.add_argument(
        "--max-pages",
        type=positive_int,
        default=DEFAULT_MAX_PAGES,
        metavar="N",
        help=f"read at most N history pages of {FETCH_LIMIT} per chat "
        f"(default {DEFAULT_MAX_PAGES})",
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="keep reading older history until LINE has none left (bounded by --max-pages)",
    )
    parser.add_argument("--json", action="store_true", help="accepted for symmetry; always JSON")
    return parser


def _resolve_target(chat: str, config: Config) -> tuple[str | None, str | None, dict | None, int]:
    """Return (chat_id, name, payload_if_stop, exit_code)."""
    from lineq import FULL_ID, resolve_name  # same folder; imported late to keep --help fast

    bare = chat[3:] if chat.startswith("id:") else chat
    if FULL_ID.match(bare):
        return bare, None, None, EXIT_OK
    payload, code = resolve_name(chat, config=config)
    if code == EXIT_OK and payload.get("status") == "resolved":
        return payload["id"], payload.get("name") or None, None, EXIT_OK
    return None, None, payload, code


def main(argv: list[str] | None = None) -> int:
    runner.configure_stdio()
    args = build_parser().parse_args(argv)
    if args.all and args.name:
        build_parser().error("--name only works with a single CHAT")

    config, config_error = load_config_safe()
    if config_error:
        runner.log(f"warning: {config_error}")
    options = Options(
        types=args.types if args.types is not None else config.download_types,
        max_bytes=args.max_bytes or config.download_max_bytes,
        download=not args.no_download,
        max_pages=args.max_pages,
        backfill=args.backfill,
    )
    syncer = Syncer(config=config, options=options)

    if not args.all:
        chat_id, name, stop, code = _resolve_target(args.chat, config)
        if stop is not None or chat_id is None:
            runner.emit(stop)
            return code
        try:
            summary = syncer.sync_chat(chat_id, args.name or name)
        except SyncError as exc:
            runner.emit({"chat_id": chat_id, "error": exc.error})
            return EXIT_FAIL
        if config_error:
            summary["warnings"].insert(0, config_error)
        runner.emit(summary)
        return EXIT_OK

    # The fallback settings may point at another archive than the user's: never leave that out.
    problems = [config_error] if config_error else []
    listing = runner.run_line(["chats", "--json"], config=config)
    if not listing.ok or not isinstance(listing.data, list):
        error = syncer._error_from(listing)
        runner.emit({"all": True, "error": error, "chats": [], "failed": [], "warnings": problems})
        return EXIT_FAIL
    chat_ids = [
        row["id"]
        for row in listing.data
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    ]
    # Active-chat names from the text listing (the JSON listing has IDs only). Best effort.
    listed, text_listing = chatlist.fetch_active_chats(config=config, binary=syncer.binary)
    listed_names = chatlist.named_only(listed)
    syncer._active_names = listed_names
    syncer.defer_catch_up = True  # so that the first to expire comes first over all chats
    done: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for chat_id in chat_ids:
        try:
            done.append(syncer.sync_chat(chat_id, listed_names.get(chat_id)))
        except SyncError as exc:
            failed.append({"chat_id": chat_id, "error": exc.error})
            runner.log(f"warning: {chat_id}: {exc}")
        except Exception as exc:  # noqa: BLE001 - one broken chat must not stop the rest
            failed.append(
                {
                    "chat_id": chat_id,
                    "error": {"kind": "unexpected", "message": str(exc), "retryable": False},
                }
            )
            runner.log(f"warning: {chat_id}: {exc}")
    try:
        syncer.catch_up()  # completes the summaries in `done`
    except Exception as exc:  # noqa: BLE001 - never lose the summaries of what was synced
        problems.append(f"fetching attachments that earlier syncs left out failed: {exc}")
        runner.log(f"warning: {problems[-1]}")
        for job in syncer.later:
            syncer._reported(job)
    runner.emit(
        {
            "all": True,
            "chats": done,
            "failed": failed,
            "total": len(chat_ids),
            "warnings": problems,
        }
    )
    return EXIT_FAIL if failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
