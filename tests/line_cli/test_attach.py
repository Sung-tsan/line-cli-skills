"""linecore/attach.py: which files may be sent, and that only the inspected bytes are."""

from __future__ import annotations

import hashlib
import os
import signal
import stat
import tempfile
import time
from dataclasses import replace
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
from linecore import attach
from linecore import config as cfg
from linecore.config import config_dir, default_archive_dir, defaults, load_config


@pytest.fixture
def home(isolated_env):
    return isolated_env / "home"


def put(path: Path, data: bytes = b"%PDF-1.7\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def inspect(path, config=None, config_error=None):
    return attach.inspect(path, config or load_config(), config_error=config_error)


def refused(path, config=None, config_error=None) -> attach.AttachmentError:
    with pytest.raises(attach.AttachmentError) as caught:
        inspect(path, config, config_error)
    return caught.value


def reason(path, config=None) -> str:
    error = refused(path, config)
    assert error.kind == "attachment_blocked", str(error)
    out = error.to_dict()
    assert out["retryable"] is False and out["reason"] == error.reason and out["path"]
    assert "Do not copy" in out["hint"]
    return error.reason


def symlink(link: Path, target: Path) -> Path:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    return link


def test_plain_pdf_in_downloads_is_allowed_without_config(home):
    path = put(home / "Downloads" / "a.pdf")
    got = inspect(path)
    assert got.to_dict() == {
        "path": os.path.realpath(path),
        "name": "a.pdf",
        "bytes": 9,
        "sha256": hashlib.sha256(b"%PDF-1.7\n").hexdigest(),
    }
    assert got.data == b"%PDF-1.7\n" and "data" not in repr(got)


def test_dot_and_dotdot_in_the_typed_path_are_not_hidden_folders(home, monkeypatch):
    put(home / "Downloads" / "a.pdf")
    (home / "proj").mkdir()
    monkeypatch.chdir(home / "proj")
    assert inspect("../Downloads/a.pdf").name == "a.pdf"
    assert inspect("./../Downloads/./a.pdf").name == "a.pdf"
    assert inspect("~/proj/../Downloads/a.pdf").name == "a.pdf"


@pytest.mark.parametrize(
    "relative", [".ssh/id_ed25519", ".env", ".aws/credentials", "proj/.env.local", ".notes.txt"]
)
def test_hidden_paths_are_blocked(home, relative):
    assert reason(put(home / relative)) == "hidden_path"


def test_google_drive_shortcut_folder_is_not_hidden(home):
    assert inspect(put(home / "Drive" / ".shortcut-targets-by-id" / "x" / "a.pdf")).name == "a.pdf"


def test_a_hidden_folder_that_is_a_link_stays_hidden(home):
    put(home / "dotfiles" / "notes.txt")
    symlink(home / ".conf", home / "dotfiles")
    assert reason(home / ".conf" / "notes.txt") == "hidden_path"


def test_final_symlink_is_blocked_even_to_a_harmless_file(home):
    link = symlink(home / "link.pdf", put(home / "real.pdf"))
    assert reason(link) == "symlink"


def test_symlinked_folder_is_judged_by_its_target(home):
    put(home / ".secret" / "a.pdf")
    symlink(home / "plain", home / ".secret")
    assert reason(home / "plain" / "a.pdf") == "hidden_path"


def test_hardlinked_file_is_blocked(home):
    original = put(home / "a.pdf")
    try:
        os.link(original, home / "b.pdf")
    except (OSError, NotImplementedError):
        pytest.skip("hard links are not available here")
    assert reason(home / "b.pdf") == "hardlink"


@pytest.mark.parametrize(
    "content",
    [
        b"-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n",
        b"-----BEGIN RSA PRIVATE KEY-----\n",
        b"note\n-----BEGIN PGP PRIVATE KEY BLOCK-----\n",
        b"PuTTY-User-Key-File-3: ssh-ed25519\n",
        b"\xef\xbb\xbfAGE-SECRET-KEY-1QQQ\n",
        # what `age-keygen` writes: two comment lines come first
        b"# created: 2026-12-31T12:00:00+08:00\n# public key: age1qqq\nAGE-SECRET-KEY-1QQQ\n",
        b"# created: 2026-12-31T12:00:00+08:00\r\n# public key: age1qqq\r\nAGE-SECRET-KEY-1QQQ\r\n",
        # a certificate chain first, the key far into the file
        b"-----BEGIN CERTIFICATE-----\n" + b"A" * 9000 + b"\n-----BEGIN PRIVATE KEY-----\nMII\n",
        b"x" * 9000 + b"\nAGE-SECRET-KEY-1QQQ\n",
    ],
)
def test_private_key_content_is_blocked_after_a_rename(home, content):
    assert reason(put(home / "holiday.txt", content)) == "private_key"


def test_text_that_only_mentions_age_keys_is_allowed(home):
    text = b"Never share a line that starts with AGE-SECRET-KEY-1.\n"
    assert inspect(put(home / "howto.txt", text)).name == "howto.txt"


@pytest.mark.skipif(not os.path.isdir("/dev/fd"), reason="no /dev/fd on this OS")
def test_an_open_descriptor_cannot_hide_the_real_path(isolated_env):
    # Linux: /dev/fd/N is a link. macOS: it looks like a regular file with no trace of its source.
    with put(isolated_env / "a.pdf").open("rb") as handle:
        assert reason(f"/dev/fd/{handle.fileno()}") in ("symlink", "sensitive_location")


@pytest.mark.parametrize(
    "name",
    [
        *("ID_RSA", "server.PEM", "Prod.env", "Token.json", "Login Data", "vault.kdbx"),
        *("passwords.txt", "Chrome Passwords.csv", "1password-export.csv", "htpasswd", "passwd"),
        *("recovery-codes.txt", "github-recovery-codes.txt", "Backup-codes-tim.txt"),
        *("My Passwords.txt", "export.1pux", "bitwarden_export_2026.json"),
    ],
)
def test_sensitive_names_ignore_case(home, name):
    assert reason(put(home / name, b"x")) == "sensitive_name"


@pytest.mark.parametrize(
    "name", ["password-reset-guide.pdf", "Password policy.docx", "recovery plan.pdf", "backup.zip"]
)
def test_documents_about_passwords_are_not_password_files(home, name):
    assert inspect(put(home / name, b"x")).name == name


def test_keynote_zip_key_is_allowed_but_another_key_file_is_not(home):
    assert inspect(put(home / "deck.key", b"PK\x03\x04rest")).name == "deck.key"
    assert reason(put(home / "server.key", b"MIIB")) == "sensitive_name"


def test_archive_settings_data_and_cli_state_are_blocked(isolated_env, home, monkeypatch):
    cfg = config_dir() / "config.toml"
    custom = isolated_env / "custom-archive"
    put(cfg, f"archive_root = '{custom.as_posix()}'\n".encode())
    config = load_config()
    targets = [
        custom / "Alice__U1" / "files" / "photo.jpg",
        cfg,
        default_archive_dir() / "x" / "photo.jpg",
        default_archive_dir().parent / "other.bin",
        isolated_env / "anywhere" / "messages.jsonl",
    ]
    for target in targets:
        if target != cfg:
            put(target)
        assert reason(target, config) == "line_data", target
    # LINE_SKILL_ARCHIVE moves the archive; the folder named in config.toml stays refused.
    monkeypatch.setenv("LINE_SKILL_ARCHIVE", str(isolated_env / "env-archive"))
    config = load_config()
    assert reason(put(isolated_env / "env-archive" / "f.jpg"), config) == "line_data"
    assert reason(custom / "Alice__U1" / "files" / "photo.jpg", config) == "line_data"


def test_missing_directory_oversized_and_long_names_are_usage_errors(home, monkeypatch):
    monkeypatch.setattr(attach, "MAX_FILE_BYTES", 4)
    for target, needle in [
        (home / "nope.bin", "not a file"),
        (home, "not a file"),
        (put(home / "big.bin", b"12345"), "larger than 20 MiB"),
        (home / ("あ" * 86), "255 UTF-8 bytes"),  # 258 bytes
        ("", "empty"),
        ("a\0b", "cannot read"),
    ]:
        error = refused(target)
        assert error.kind == "usage" and needle in str(error), (target, error)
        assert set(error.to_dict()) == {"kind", "message"}
    assert inspect(put(home / "ok.bin", b"1234")).size == 4


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs on this OS")
def test_fifo_is_refused_without_hanging(home):
    os.mkfifo(home / "pipe")
    error = refused(home / "pipe")
    assert error.kind == "usage" and "not a file" in str(error)


def test_unreadable_file_is_an_error_not_an_empty_attachment(home, monkeypatch):
    path = put(home / "a.pdf")

    def deny(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(attach.os, "open", deny)
    error = refused(path)
    assert error.kind == "usage" and "cannot read" in str(error)


def test_allowed_dirs_restrict_and_the_deny_list_still_wins(home):
    inside = put(home / "Outbox" / "sub" / "a.pdf")
    outside = put(home / "Downloads" / "a.pdf")
    near = put(home / "Outbox-old" / "a.pdf")
    config = replace(load_config(), attachment_allowed_dirs=(home / "Outbox",))
    assert inspect(inside, config).name == "a.pdf"
    assert reason(outside, config) == "outside_allowed_dirs"
    assert reason(near, config) == "outside_allowed_dirs"
    assert reason(put(home / "Outbox" / "id_rsa"), config) == "sensitive_name"
    assert reason(put(home / "Outbox" / ".env"), config) == "hidden_path"
    nothing = replace(config, attachment_allowed_dirs=())
    assert reason(inside, nothing) == "outside_allowed_dirs"


def test_unusable_settings_block_every_attachment(home):
    path = put(home / "a.pdf")
    assert refused(path, defaults(), "config.toml is not valid TOML").reason == "config_invalid"
    broken = replace(defaults(), attachments_error="attachments must be a table")
    assert reason(path, broken) == "config_invalid"


def test_staged_copy_keeps_name_and_bytes_after_the_source_changes(home):
    source = put(home / "report.pdf", b"approved")
    got = inspect(source)
    source.write_bytes(b"swapped!")
    with attach.staged(got) as copy:
        assert copy.name == "report.pdf" and copy != got.path
        assert copy.read_bytes() == b"approved"
        if os.name == "posix":
            assert stat.S_IMODE(copy.stat().st_mode) == 0o600
            assert stat.S_IMODE(copy.parent.stat().st_mode) == 0o700
    assert not copy.parent.exists()


def test_staged_copy_is_removed_when_the_send_raises(home):
    got = inspect(put(home / "a.pdf"))
    with pytest.raises(RuntimeError), attach.staged(got) as copy:
        raise RuntimeError("boom")
    assert not copy.parent.exists()


def test_staged_copy_is_removed_when_the_script_is_terminated(home):
    got = inspect(put(home / "Downloads" / "a.pdf"))
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as caught, attach.staged(got) as copy:
        signal.raise_signal(signal.SIGTERM)
    assert caught.value.code == 143 and not copy.parent.exists()
    assert signal.getsignal(signal.SIGTERM) == before


def test_copies_left_by_a_killed_run_are_removed_after_a_day(home, tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    old, fresh, other = (
        put(tmp_path / "tmp" / name / "a.pdf").parent
        for name in ("line-skill-send-old", "line-skill-send-new", "somebody-else")
    )
    for folder in (old, other):
        os.utime(folder, (time.time() - 2 * 86400,) * 2)
    with attach.staged(inspect(put(home / "Downloads" / "a.pdf"))) as copy:
        assert copy.exists() and not old.exists() and fresh.exists() and other.exists()


def test_failure_to_stage_is_reported(home, monkeypatch):
    got = inspect(put(home / "a.pdf"))

    def full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(attach.tempfile, "TemporaryDirectory", full)
    with pytest.raises(attach.AttachmentError) as caught, attach.staged(got):
        pytest.fail("must not get a path")
    assert caught.value.kind == "attachment_staging_failed"


# ---------------------------------------------------------------- the three deny lists

POSIX_HOME = "/home/u"
MAC_HOME = "/Users/u"
WIN_HOME = "C:\\Users\\u"
ENV = {
    "linux": {"HOME": POSIX_HOME},
    "macos": {"HOME": MAC_HOME},
    "windows": {"USERPROFILE": WIN_HOME, "COMPUTERNAME": "MYPC"},
}
ARCHIVE = {"linux": "/data/arch", "macos": "/data/arch", "windows": "D:\\arch"}


def judge(os_name, path, env=None, archive_type=Path):
    config = replace(defaults(), archive_root=archive_type(ARCHIVE[os_name]))
    flavour = PureWindowsPath if os_name == "windows" else PurePosixPath
    return attach.denied_reason(flavour(path), config, env=env or ENV[os_name], os_name=os_name)


DENY_CASES = pytest.mark.parametrize(
    "os_name, path, expected",
    [
        ("macos", "/Users/u/Downloads/a.pdf", None),
        ("macos", "/Users/u/Library/CloudStorage/GoogleDrive-x/a.pdf", None),
        ("macos", "/Users/u/Library/Mobile Documents/com~apple~CloudDocs/a.pdf", None),
        ("macos", "/private/var/folders/ab/T/a.pdf", None),
        ("macos", "/private/tmp/a.pdf", None),
        ("macos", "/Users/u/Library/Messages/chat.db", "sensitive_location"),
        ("macos", "/users/U/LIBRARY/Safari/History.db", "sensitive_location"),
        ("macos", "/System/Volumes/Data/Users/u/Library/Safari/x", "sensitive_location"),
        ("macos", "/Library/Preferences/x.plist", "sensitive_location"),
        ("macos", "/etc/hosts", "sensitive_location"),
        ("macos", "/private/etc/hosts", "sensitive_location"),
        ("macos", "/dev/fd/3", "sensitive_location"),
        ("macos", "/private/var/db/x", "sensitive_location"),
        ("macos", "/private/var/root/x", "sensitive_location"),
        ("macos", "/Users/u/Library/CloudStorage/d/.hidden/a", "hidden_path"),
        ("macos", "/Users/u/Library/Application Support/line-cli/x", "line_data"),
        ("macos", "/Users/u/Library/Caches/line-cli/x", "line_data"),
        ("macos", "/Users/u/Library/Application Support/line-skill/archive/c/a.jpg", "line_data"),
        ("macos", "/data/arch/chat/a.jpg", "line_data"),
        ("linux", "/home/u/Downloads/a.pdf", None),
        ("linux", "/run/media/u/stick/a.pdf", None),
        ("linux", "/etc/passwd", "sensitive_location"),
        ("linux", "/proc/1/environ", "sensitive_location"),
        ("linux", "/sys/x", "sensitive_location"),
        ("linux", "/dev/sda", "sensitive_location"),
        ("linux", "/run/secrets/x", "sensitive_location"),
        ("linux", "/run/user/1000/x", "sensitive_location"),
        ("linux", "/var/lib/x", "sensitive_location"),
        ("linux", "/var/log/syslog", "sensitive_location"),
        ("linux", "/root/a.pdf", "sensitive_location"),
        ("linux", "/home/u/.config/line-cli/session.enc", "line_data"),
        ("linux", "/home/u/.cache/line-cli/x", "line_data"),
        ("linux", "/home/u/.local/share/line-skill/archive/c/a.jpg", "line_data"),
        ("linux", "/data/arch/chat/a.jpg", "line_data"),
        ("linux", "/home/u/.gnupg/x", "hidden_path"),
        ("windows", "C:\\Users\\u\\Downloads\\a.pdf", None),
        ("windows", "\\\\fileserver\\team\\a.pdf", None),
        ("windows", "C:\\Users\\u\\AppData\\Local\\Temp\\a.pdf", None),
        ("windows", "C:\\Users\\u\\AppData\\Roaming\\x\\a.db", "sensitive_location"),
        ("windows", "c:\\users\\U\\appdata\\LocalLow\\a", "sensitive_location"),
        ("windows", "\\\\?\\C:\\Users\\u\\AppData\\Local\\x", "sensitive_location"),
        ("windows", "C:\\ProgramData\\x", "sensitive_location"),
        ("windows", "C:\\Windows\\System32\\config\\SAM", "sensitive_location"),
        ("windows", "\\\\.\\C:\\x", "sensitive_location"),
        ("windows", "\\\\localhost\\share\\a.pdf", "network_path"),
        ("windows", "\\\\127.0.0.1\\share\\a.pdf", "network_path"),
        ("windows", "\\\\mypc\\share\\a.pdf", "network_path"),
        ("windows", "\\\\fileserver\\C$\\a.pdf", "network_path"),
        ("windows", "\\\\?\\UNC\\localhost\\share\\a.pdf", "network_path"),
        ("windows", "C:\\Users\\u\\a.txt:secret", "sensitive_name"),
        ("windows", "C:\\Users\\u\\AppData\\Local\\line-cli\\session.dpapi", "line_data"),
        ("windows", "C:\\Users\\u\\AppData\\Local\\Temp\\..hidden\\a", "hidden_path"),
        ("windows", "C:\\Users\\u\\AppData\\Roaming\\line-cli\\x", "line_data"),
        ("windows", "C:\\Users\\u\\AppData\\Roaming\\line-skill\\config.toml", "line_data"),
        ("windows", "C:\\Users\\u\\AppData\\Local\\line-skill\\archive\\c\\a.jpg", "line_data"),
        ("windows", "D:\\ARCH\\chat\\a.jpg", "line_data"),
    ],
)


@DENY_CASES
def test_deny_list_per_os(os_name, path, expected):
    assert judge(os_name, path) == expected


@DENY_CASES
def test_deny_list_per_os_on_a_windows_host(monkeypatch, os_name, path, expected):
    """There the skill's own folders are Windows paths: `/data/arch` prints as `\\data\\arch`."""
    monkeypatch.setattr(cfg, "Path", PureWindowsPath)
    monkeypatch.setattr(attach, "current_os", lambda: "windows")
    monkeypatch.setattr(attach.os.path, "realpath", str)  # no Windows path resolution here
    assert "\\" in str(config_dir(ENV[os_name], os_name))  # the emulation is in effect
    assert judge(os_name, path, archive_type=PureWindowsPath) == expected


def test_xdg_folders_of_the_cli_and_a_home_under_root():
    env = {"HOME": "/root", "XDG_CONFIG_HOME": "/cfg", "XDG_CACHE_HOME": "/cache"}
    assert judge("linux", "/root/a.pdf", env) is None
    assert judge("linux", "/cfg/line-cli/session.enc", env) == "line_data"
    assert judge("linux", "/cache/line-cli/x", env) == "line_data"
