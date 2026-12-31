"""Which local files may leave the machine as LINE attachments (stdlib only).

This is the only code that reads or copies an attachment. ``inspect`` applies the policy and reads
the bytes once; ``staged`` writes exactly those bytes to a private temporary copy, and only that
copy is handed to ``line``, so what is sent is what was inspected.

It is defence in depth against a one-step tricked send, not a security boundary: whoever has a
shell can copy a file elsewhere first. The control that matters is a human reading the real path,
size and SHA-256 before approving.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import shutil
import signal
import stat
import tempfile
import threading
import time
import unicodedata
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any

from .config import (
    DEFAULT_MAX_BYTES,
    Config,
    config_dir,
    current_os,
    default_archive_dir,
)

MAX_FILE_BYTES = DEFAULT_MAX_BYTES  # upstream attachment cap
MAX_NAME_BYTES = 255  # `line` refuses longer file names (UTF-8 bytes)

ALLOWED_HIDDEN = {".shortcut-targets-by-id"}  # Google Drive's folder for shortcuts
SENSITIVE_NAMES = (
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "*.pem", "*.ppk", "*.p12", "*.pfx",
    "*.jks", "*.keystore", "*.kdbx", "*.keychain", "*.keychain-db", "*.ovpn", "*.env",
    "credentials", "credentials.json", "credentials.csv", "client_secret*.json",
    "service-account*.json", "*accesskeys.csv", "secrets.json", "secrets.yaml", "secrets.yml",
    "secrets.toml", "token.json", "session.enc", "session.dpapi", "native-paths.json",
    "wallet.dat", "key4.db", "logins.json", "cookies", "cookies.sqlite", "login data", "_netrc",
    "shadow", "passwd", "htpasswd", "password.txt", "*passwords.txt", "passwords", "passwords.*",
    "*password*.csv", "*.1pux", "bitwarden_export*", "lastpass*.csv", "*recovery[-_ ]codes*",
    "*backup[-_ ]codes*",
)  # fmt: skip
# Searched in the whole file: a key can follow a certificate chain, and age-keygen writes comment
# lines first. The label length is bounded so that a crafted file cannot make the search slow.
_PRIVATE_KEY = re.compile(
    rb"-----BEGIN [^\r\n]{0,64}PRIVATE KEY"
    rb"|(?:\A(?:\xef\xbb\xbf)?|[\r\n])AGE-SECRET-KEY-"
    rb"|\A(?:\xef\xbb\xbf)?PuTTY-User-Key-File"
)

_MESSAGES = {
    "symlink": "the path is a symbolic link; give the real file",
    "hardlink": "the file has more than one name (hard link)",
    "hidden_path": "the file is hidden or inside a hidden folder",
    "sensitive_location": "the file is in a system or application-data location",
    "sensitive_name": "the file name looks like a key, password or session file",
    "private_key": "the file contains a private key",
    "line_data": "the file belongs to this skill's archive or settings, or to the `line` CLI",
    "outside_allowed_dirs": "the file is not inside a folder listed in attachments.allowed_dirs",
    "network_path": "the path is a loopback or administrative network share",
    "config_invalid": "the attachment settings cannot be read, so no file may be sent",
}
_HINT = (
    "Do not copy, rename or re-encode the file to get past this. Tell the user what was refused "
    "and why."
)


class AttachmentError(ValueError):
    """The file cannot be sent. ``kind`` is attachment_blocked, usage or staging failure."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "usage",
        reason: str | None = None,
        path: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind, self.reason, self.path, self.hint = kind, reason, path, hint

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "message": str(self)}
        if self.kind == "attachment_blocked":
            out.update(reason=self.reason, path=self.path, hint=self.hint, retryable=False)
        return out


def _blocked(reason: str, path: object, detail: str = "") -> AttachmentError:
    return AttachmentError(
        _MESSAGES[reason] + (f": {detail}" if detail else ""),
        kind="attachment_blocked",
        reason=reason,
        path=str(path),
        hint=_HINT,
    )


@dataclass(frozen=True)
class Attachment:
    path: Path  # the resolved source file, never the temporary copy
    name: str
    size: int
    sha256: str
    data: bytes = field(repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "name": self.name,
            "bytes": self.size,
            "sha256": self.sha256,
        }


# ---------------------------------------------------------------- path policy


def _split(value: str, os_name: str) -> tuple[str, ...]:
    """Path components as that OS would read them, without aliases of the same location."""
    if os_name == "windows":
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        return PureWindowsPath(value).parts
    parts = PurePosixPath(value).parts
    if os_name == "macos" and [p.casefold() for p in parts[1:4]] == ["system", "volumes", "data"]:
        parts = (parts[0], *parts[4:])  # the firmlinked spelling of /Users, /Library, ...
    return parts


def _fold(parts: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(unicodedata.normalize("NFC", p).casefold() for p in parts)


def _within(parts: tuple[str, ...], root: tuple[str, ...]) -> bool:
    return bool(root) and parts[: len(root)] == root


def _roots(values: list[str], os_name: str) -> list[tuple[str, ...]]:
    """Folded components of each root and, on the OS we run on, of its real location."""
    if os_name == current_os():
        values = values + [os.path.realpath(v) for v in values]
    return [_fold(_split(v, os_name)) for v in values]


def denied_reason(
    path: PurePath,
    config: Config,
    *,
    env: Mapping[str, str] | None = None,
    os_name: str | None = None,
) -> str | None:
    """Why this absolute path may never be sent, or None. Every OS list works on any host."""
    env = os.environ if env is None else env
    os_name = os_name or current_os()
    flavour = PureWindowsPath if os_name == "windows" else PurePosixPath
    raw = _split(str(path), os_name)
    parts = _fold(raw)
    home_var = "USERPROFILE" if os_name == "windows" else "HOME"
    home = flavour(env.get(home_var) or str(Path.home()))

    def text(value: object) -> str:
        # config.py builds host paths; on a Windows host those print with backslashes.
        if os_name != "windows" and isinstance(value, PurePath):
            return value.as_posix()
        return str(value)

    def under(*values: object) -> bool:
        return any(_within(parts, r) for r in _roots([text(v) for v in values], os_name))

    # This skill's own data and the CLI's state: history, settings and session files.
    own: list[object] = [
        config_dir(env, os_name),
        default_archive_dir(env, os_name).parent,
        config.archive_root,
        home / ".config" / "line-cli",
    ]
    if config.config_archive_root is not None:  # still an archive when the env var overrides it
        own.append(config.config_archive_root)
    local = flavour(env.get("LOCALAPPDATA") or home / "AppData" / "Local")
    roaming = flavour(env.get("APPDATA") or home / "AppData" / "Roaming")
    if os_name == "windows":
        own += [local / "line-cli", roaming / "line-cli"]
    elif os_name == "macos":
        support = home / "Library"
        own += [support / "Application Support" / "line-cli", support / "Caches" / "line-cli"]
    else:
        own.append(home / ".cache" / "line-cli")
        for var in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
            value = env.get(var)
            if value and value.startswith("/"):
                own.append(flavour(value) / "line-cli")
    if under(*own) or (parts and parts[-1] == "messages.jsonl"):
        return "line_data"

    if os_name == "windows" and raw and raw[0].startswith("\\\\"):
        host, _, share = raw[0].strip("\\").casefold().partition("\\")
        if host in (".", "?"):  # device namespace
            return "sensitive_location"
        computer = (env.get("COMPUTERNAME") or "").casefold()
        if host in ("localhost", "127.0.0.1", "::1", computer) or share.endswith("$"):
            return "network_path"

    if any(
        p.startswith(".") and p not in (".", "..") and p not in ALLOWED_HIDDEN for p in parts[1:]
    ):
        return "hidden_path"

    if os_name == "windows":
        system = [
            env.get("ProgramData") or "C:\\ProgramData",
            env.get("SystemRoot") or "C:\\Windows",
        ]
        app_data = under(home / "AppData", roaming, local) and not under(local / "Temp")
        if app_data or under(*system):
            return "sensitive_location"
        if any(":" in p for p in raw[1:]):  # an alternate data stream
            return "sensitive_name"
    elif os_name == "macos":
        clouds = (home / "Library" / "CloudStorage", home / "Library" / "Mobile Documents")
        if under(home / "Library") and not under(*clouds):
            return "sensitive_location"
        system = [
            "/Library",
            "/etc",
            "/private/etc",
            "/private/var/db",
            "/private/var/root",
            "/dev",  # /dev/fd/N looks like a regular file and hides which file it really is
        ]
        if under(*system):
            return "sensitive_location"
    else:
        system = [
            "/etc",
            "/proc",
            "/sys",
            "/dev",
            "/run/secrets",
            "/run/user",
            "/var/lib",
            "/var/log",
        ]
        if not _within(_fold(home.parts), ("/", "root")):
            system.append("/root")
        if under(*system):
            return "sensitive_location"

    name = parts[-1] if parts else ""
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in SENSITIVE_NAMES):
        return "sensitive_name"
    return None


def _allowed(resolved: Path, allowed: tuple[Path, ...], os_name: str) -> bool:
    def key(value: str) -> tuple[str, ...]:
        parts = _split(value, os_name)
        return parts if os_name == "linux" else _fold(parts)  # Linux names are case-sensitive

    parts = key(str(resolved))
    return any(_within(parts, key(os.path.realpath(folder))) for folder in allowed)


# ---------------------------------------------------------------- inspect and stage


def _name_too_long(path: Path) -> bool:
    return len(path.name.encode("utf-8", "surrogateescape")) > MAX_NAME_BYTES


def inspect(
    path: str | Path,
    config: Config,
    *,
    config_error: str | None,
    env: Mapping[str, str] | None = None,
    os_name: str | None = None,
) -> Attachment:
    """Check the policy and read the file once. Raises AttachmentError; never returns a guess."""
    os_name = os_name or current_os()
    raw = str(path)
    problem = config_error or config.attachments_error
    if problem:  # an unreadable allowlist must not turn into "no allowlist"
        raise _blocked("config_invalid", raw, problem)
    if not raw:
        raise AttachmentError("--file: the path is empty")
    not_a_file = f"--file {raw}: not a file"
    too_long = f"the file name is longer than {MAX_NAME_BYTES} UTF-8 bytes (the CLI's limit)"
    requested = Path(os.path.expanduser(raw)).absolute()
    if _name_too_long(requested):
        raise AttachmentError(too_long)
    try:
        if stat.S_ISLNK(os.lstat(requested).st_mode):
            raise _blocked("symlink", requested)
        resolved = Path(os.path.realpath(requested, strict=True))
        if _name_too_long(resolved):
            raise AttachmentError(too_long)
        # The real location decides; the typed one (without `.` and `..`) is checked too, so a
        # hidden folder that is itself a link stays hidden.
        for candidate in (resolved, Path(os.path.normpath(requested))):
            reason = denied_reason(candidate, config, env=env, os_name=os_name)
            if reason:
                raise _blocked(reason, resolved)
        if not stat.S_ISREG(os.stat(resolved).st_mode):  # also keeps a FIFO from being opened
            raise AttachmentError(not_a_file)
        allowed = config.attachment_allowed_dirs
        if allowed is not None and not _allowed(resolved, allowed, os_name):
            listed = ", ".join(map(str, allowed)) or "(empty list: nothing may be sent)"
            raise _blocked("outside_allowed_dirs", resolved, f"allowed: {listed}")
        data = _read(resolved, not_a_file)
    except AttachmentError:
        raise
    except FileNotFoundError as exc:
        raise AttachmentError(not_a_file) from exc
    except (OSError, ValueError) as exc:
        raise AttachmentError(f"--file {raw}: cannot read it ({exc})") from exc

    if _PRIVATE_KEY.search(data):
        raise _blocked("private_key", resolved)
    # `*.key` is also an Apple Keynote deck, which is a zip file.
    if resolved.name.casefold().endswith(".key") and not data.startswith(b"PK\x03\x04"):
        raise _blocked("sensitive_name", resolved)
    digest = hashlib.sha256(data).hexdigest()
    return Attachment(resolved, resolved.name, len(data), digest, data)


def _read(resolved: Path, not_a_file: str) -> bytes:
    flags = os.O_RDONLY
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
        flags |= getattr(os, name, 0)
    with os.fdopen(os.open(resolved, flags), "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise AttachmentError(not_a_file)
        if info.st_nlink > 1:
            raise _blocked("hardlink", resolved)
        data = handle.read(MAX_FILE_BYTES + 1) if info.st_size <= MAX_FILE_BYTES else None
    if data is None or len(data) > MAX_FILE_BYTES:
        raise AttachmentError("the file is larger than 20 MiB (the CLI's limit)")
    return data


STAGING_PREFIX = "line-skill-send-"
STALE_AFTER = 24 * 3600  # seconds; no send takes that long


def _remove_stale_copies() -> None:
    """Delete copies left behind by a run that was killed outright (SIGKILL, power loss)."""
    try:
        with os.scandir(tempfile.gettempdir()) as entries:
            for entry in entries:
                if (
                    entry.name.startswith(STAGING_PREFIX)
                    and entry.is_dir(follow_symlinks=False)
                    and time.time() - entry.stat(follow_symlinks=False).st_mtime > STALE_AFTER
                ):
                    shutil.rmtree(entry.path, ignore_errors=True)
    except OSError:
        pass  # housekeeping only; it must never stop a send


@contextmanager
def _terminate_cleanly() -> Iterator[None]:
    """Let SIGTERM (e.g. an agent's time limit) unwind the stack, so the copy is removed."""

    def stop(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    main = threading.current_thread() is threading.main_thread()
    if not main or signal.getsignal(signal.SIGTERM) != signal.SIG_DFL:
        yield
        return
    signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)


@contextmanager
def staged(attachment: Attachment) -> Iterator[Path]:
    """A private copy of the inspected bytes under the same file name, removed afterwards."""

    def failed(exc: OSError) -> AttachmentError:
        return AttachmentError(
            f"could not write the temporary copy of the attachment; nothing was sent ({exc})",
            kind="attachment_staging_failed",
        )

    _remove_stale_copies()
    try:
        folder = tempfile.TemporaryDirectory(prefix=STAGING_PREFIX, ignore_cleanup_errors=True)
    except OSError as exc:
        raise failed(exc) from exc
    with _terminate_cleanly(), folder:
        copy = Path(folder.name) / attachment.name
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(copy, flags, 0o600), "wb") as handle:
                handle.write(attachment.data)
        except OSError as exc:
            raise failed(exc) from exc
        yield copy
