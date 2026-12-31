"""Attachment download for the archive: names, extensions, magic bytes (stdlib only).

Downloads go through ``line download CHAT --message ID --output PATH --json``. The CLI never
overwrites an existing path and only handles image/video/audio/file messages,
up to the CLI's default limit of 20 MiB (the skill never passes ``--max-size``).
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from . import runner
from .config import Config
from .store import safe_id, untried

TYPE_BY_CONTENT = {1: "image", 2: "video", 3: "audio", 14: "file"}
CONTENT_BY_TYPE = {v: k for k, v in TYPE_BY_CONTENT.items()}
DEFAULT_EXT = {1: ".jpg", 2: ".mp4", 3: ".m4a"}
LABEL = {"image": "Image", "video": "Video", "audio": "Audio", "file": "File"}

# Failure reasons that are final (retrying cannot help) vs worth another attempt next sync.
UPSTREAM_CAP_BYTES = 20 * 1024 * 1024  # the CLI's default limit; larger is refused
PERMANENT = {"expired", "external", "too_large", "auth_failed"}
# Final too, unless a sync just read the message from LINE's history again.
OUT_OF_HISTORY = {"message_not_found", "lookup_incomplete"}
ONLY_IF_SERVED = OUT_OF_HISTORY | {"undecryptable"}
LOST = ONLY_IF_SERVED | {"expired", "aged_out"}  # never saved, and it cannot be fetched any more

# LINE serves about the last 14 days of a chat and `line download` finds a message only there.
# One day of margin: a try too many is answered once, a try too few loses the file.
LINE_KEEPS_DAYS = 14
# Generic files (PDF, ZIP, documents) expire sooner, although LINE still serves the message. Seen on
# one account in January 2027, not promised by LINE: all files up to 3.7 days old could be
# downloaded and none from 7.2 days on (`attachment_expired`), while photos of 13.8 days and videos
# of 8.4 days were still there. Audio: no sample, 14 days is assumed.
FILE_KEEPS_DAYS = 7
RETENTION = (
    f"LINE keeps files (PDF, documents) for only about {FILE_KEEPS_DAYS} days, "
    f"photos and videos for about {LINE_KEEPS_DAYS}"
)
CATCH_UP_DAYS = LINE_KEEPS_DAYS + 1
LOOKUP_DEPTH = 1000  # `line download` looks at no more than this many messages, newest first

# Hours before an archived attachment that failed 1, 2, 3 ... times is tried again. A failure that
# says nothing about the attachment itself does not count as its fault.
RETRY_PAUSES = (0, 6, 12, 24, 48)
NO_PAUSE = {"network", "busy", "too_large"}
_REASON_BY_KIND = {
    "attachment_expired": "expired",
    "attachment_external": "external",
    "attachment_too_large": "too_large",
    "attachment_processing": "processing",
    "attachment_undecryptable": "undecryptable",
}
_FILE_RE = re.compile(r"^\d{8}-\d{6}_(?P<id>[^.]+)\.[^.]+$")
_EXT_OK = re.compile(r"^[a-z0-9]{1,10}$")

# Equivalent spellings: the declared extension is kept when it already matches the real format.
_EQUIV = {
    "jpg": {"jpg", "jpeg", "jpe", "jfif"},
    "mp4": {"mp4", "m4v", "mov", "3gp"},
    "m4a": {"m4a", "m4b", "aac"},
}


def kind_of(record: Mapping[str, Any]) -> str | None:
    """Download type name for an attachment message, else None."""
    content_type = record.get("content_type")
    if record.get("status") == "attachment" and content_type in TYPE_BY_CONTENT:
        return TYPE_BY_CONTENT[content_type]
    return None


def expires_ms(kind: str | None, created_ms: int) -> int:
    """When LINE probably drops an attachment: good for sorting, no reason to skip an attempt."""
    days = FILE_KEEPS_DAYS if kind == "file" else LINE_KEEPS_DAYS
    return created_ms + days * 86_400_000


# ---------------------------------------------------------------- names and extensions


def stamp(created_ms: int | None, tz: tzinfo | None = None) -> str:
    """``YYYYMMDD-HHMMSS`` in local time (or ``tz``); a placeholder when LINE gave no time."""
    if not isinstance(created_ms, int) or created_ms <= 0:
        return "00000000-000000"
    return datetime.fromtimestamp(created_ms / 1000, tz).strftime("%Y%m%d-%H%M%S")


def declared_ext(record: Mapping[str, Any]) -> str:
    """Extension implied by content_type (and, for files, the sanitized original file_name)."""
    content_type = record.get("content_type")
    if content_type in DEFAULT_EXT:
        return DEFAULT_EXT[content_type]
    name = record.get("file_name")
    if isinstance(name, str):
        suffix = Path(name.replace("\\", "/").rsplit("/", 1)[-1]).suffix.lower().lstrip(".")
        if _EXT_OK.match(suffix) and suffix != "part":  # .part is a download in progress
            return "." + suffix
    return ".bin"


def sniff_ext(head: bytes) -> str | None:
    """Extension from magic bytes: jpg, png, gif, webp, mp4, m4a, pdf (None when unknown)."""
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith(b"%PDF-"):
        return ".pdf"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"M4A ", b"M4B ", b"M4P "):
            return ".m4a"
        return ".mp4"
    return None


def final_ext(record: Mapping[str, Any], head: bytes) -> str:
    """Declared extension, corrected by the file's magic bytes when they disagree."""
    declared = declared_ext(record)
    sniffed = sniff_ext(head)
    if sniffed is None:
        return declared
    want, have = sniffed.lstrip("."), declared.lstrip(".")
    if have == want or have in _EQUIV.get(want, ()):
        return declared
    # audio sent as an MP4 container is still an m4a voice message
    if want == "mp4" and record.get("content_type") == 3:
        return ".m4a"
    return sniffed


def target_name(record: Mapping[str, Any], ext: str, tz: tzinfo | None = None) -> str:
    return f"{stamp(record.get('created_time'), tz)}_{safe_id(record['id'])}{ext}"


def index_files(files_dir: Path) -> dict[str, str]:
    """Map message ID -> file name for everything already downloaded."""
    found: dict[str, str] = {}
    try:
        names = sorted(os.listdir(files_dir))
    except OSError:
        return found
    for name in names:
        match = _FILE_RE.match(name)
        if match and not name.endswith(".part"):
            found.setdefault(match.group("id"), name)
    return found


def _unique(directory: Path, name: str) -> Path:
    """``name`` or ``name`` with -1, -2, ... so an existing file is never overwritten."""
    candidate = directory / name
    stem, dot, suffix = name.rpartition(".")
    counter = 0
    while candidate.exists():
        counter += 1
        candidate = directory / f"{stem}-{counter}{dot}{suffix}"
    return candidate


# ---------------------------------------------------------------- download


def _remove_leftovers(files_dir: Path, pattern: str) -> None:
    """Temp files of crashed runs: older than any download can take."""
    for old in files_dir.glob(pattern):
        try:
            if time.time() - old.stat().st_mtime > 2 * runner.DOWNLOAD_TIMEOUT:
                old.unlink()
        except OSError:
            pass  # gone already, or in use


@dataclass
class DownloadResult:
    ok: bool
    path: Path | None = None
    size: int = 0
    reason: str | None = None  # expired | external | too_large | processing | error | ...
    kind: str | None = None  # runner error kind
    message: str = ""
    limit: int | None = None  # for too_large: the byte limit that was exceeded


def download_attachment(
    chat_id: str,
    record: Mapping[str, Any],
    files_dir: Path,
    *,
    max_bytes: int,
    config: Config | None = None,
    binary: str | None = None,
    tz: tzinfo | None = None,
) -> DownloadResult:
    """Download one attachment into ``files_dir`` as ``<stamp>_<id>.<ext>``; never overwrites."""
    files_dir.mkdir(exist_ok=True)  # an error when the user has deleted the chat's folder
    stem = f"{stamp(record.get('created_time'), tz)}_{safe_id(record['id'])}"
    part = files_dir / f"{stem}.{os.getpid()}.part"  # another sync may be loading the same file
    part.unlink(missing_ok=True)
    _remove_leftovers(files_dir, f"{stem}.*.part")
    result = runner.run_line(
        ["download", chat_id, "--message", str(record["id"]), "--output", str(part), "--json"],
        config=config,
        binary=binary,
    )
    if not result.ok:
        part.unlink(missing_ok=True)
        err = result.error
        kind = err.kind if err else "error"
        message = err.message if err else "download failed"
        if kind == "error" and runner.DEADLINE in message:
            kind = "timeout"
        reason = _REASON_BY_KIND.get(kind, kind)
        if reason == "too_large":
            return DownloadResult(
                False,
                reason=reason,
                kind=kind,
                message=message,
                limit=max(UPSTREAM_CAP_BYTES, max_bytes),
            )
        return DownloadResult(False, reason=reason, kind=kind, message=message)

    try:
        size = part.stat().st_size
    except OSError:
        return DownloadResult(
            False, reason="error", kind="missing_output", message="line wrote no file"
        )
    if size > max_bytes:
        part.unlink(missing_ok=True)
        return DownloadResult(
            False,
            reason="too_large",
            kind="over_max_bytes",
            message=f"{size} bytes exceeds the configured limit of {max_bytes}",
            limit=max_bytes,
        )
    with open(part, "rb") as handle:
        head = handle.read(32)
    ext = final_ext(record, head)
    destination = _unique(files_dir, target_name(record, ext, tz))
    os.replace(part, destination)  # destination is guaranteed not to exist
    # Not earlier: older versions used this name for temp files and for complete files named .part.
    _remove_leftovers(files_dir, f"{stem}.part")
    return DownloadResult(True, path=destination, size=size)


def _tries(failure: Mapping[str, Any] | None) -> int:
    """Failed attempts so far; a record without the number (older versions) counts as one."""
    if untried(failure):
        return 0
    count = failure.get("tries")
    return count if isinstance(count, int) and count >= 0 else 1


def _undecryptable_tries(failure: Mapping[str, Any] | None) -> int:
    count = (failure or {}).get("undecryptable_tries")
    return count if isinstance(count, int) else 0


def failure_record(
    record: Mapping[str, Any],
    result: DownloadResult,
    now_iso: str,
    previous: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "reason": result.reason,
        "kind": result.kind,
        "message": result.message,
        "content_type": record.get("content_type"),
        "at": now_iso,
        "tries": _tries(previous) + (result.reason not in NO_PAUSE),
    }
    if result.limit is not None:
        out["limit"] = result.limit
    # apart from `tries`: an interrupted download or a timeout is no answer about the decryption
    answers = _undecryptable_tries(previous) + (result.reason == "undecryptable")
    if answers:
        out["undecryptable_tries"] = answers
    return out


def untried_record(
    record: Mapping[str, Any], reason: str, now_iso: str, previous: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The note for an attachment that has no file and was not tried (see UNTRIED_REASONS)."""
    out = {"reason": reason, "content_type": record.get("content_type"), "at": now_iso}
    if previous:
        # what an earlier attempt ended with or, once it is too late, why nobody tried
        was = previous.get("was")
        if not was and (reason in LOST or not untried(previous)):
            was = previous.get("reason")
        if was:
            out["was"] = was
    return out


def paused(failure: Mapping[str, Any] | None, now_ms: int) -> bool:
    """True while an attachment that failed repeatedly has to wait (see RETRY_PAUSES)."""
    tries = _tries(failure)
    if not tries or failure.get("reason") in NO_PAUSE:
        return False
    try:
        at = datetime.fromisoformat(str(failure.get("at"))).timestamp() * 1000
    except ValueError:
        return False
    hours = RETRY_PAUSES[min(tries, len(RETRY_PAUSES)) - 1]
    return 0 <= now_ms - at < hours * 3_600_000


def out_of_reach(
    created_ms: int,
    now_ms: int,
    newer: int,
    *,
    served: bool = False,
    failure: Mapping[str, Any] | None = None,
) -> str | None:
    """Why `line download` cannot find an archived message any more; None when it may.

    ``newer`` is the number of archived messages that are newer than it. ``served``: LINE has just
    returned the message, so its age does not matter. Without a time the age is unknown: such a
    message is given up after a few failed attempts instead.
    """
    if not served:
        if created_ms <= 0:
            given_up = _tries(failure) >= len(RETRY_PAUSES)
            return "aged_out" if given_up or (failure or {}).get("reason") == "aged_out" else None
        if created_ms < now_ms - CATCH_UP_DAYS * 86_400_000:
            return "aged_out"
    return "lookup_incomplete" if created_ms > 0 and newer >= LOOKUP_DEPTH else None


def should_retry(failure: Mapping[str, Any] | None, max_bytes: int, *, served: bool = True) -> bool:
    """Whether an earlier failure is worth another attempt at all (see also ``paused``).

    ``served``: the message is in the history this sync just read from LINE.
    """
    if not failure:
        return True
    reason = failure.get("reason")
    if reason == "too_large":
        limit = failure.get("limit")
        return isinstance(limit, int) and max_bytes > limit
    if reason == "undecryptable" and _undecryptable_tries(failure) < 2:
        return True  # the transfer itself may have been damaged: ask once more
    if reason in ONLY_IF_SERVED:
        return served or lookup_timed_out(failure)
    return reason not in PERMANENT


def lookup_timed_out(failure: Mapping[str, Any]) -> bool:
    """The lookup ran out of time, not out of messages: it may work next time."""
    return (
        failure.get("reason") == "lookup_incomplete"
        and "deadline" in str(failure.get("message")).lower()
    )
