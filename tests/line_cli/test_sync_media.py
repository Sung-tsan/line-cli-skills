"""Attachment downloads: names, magic bytes, failures, filters."""

from __future__ import annotations

import json
import os
import time

import pytest
from linecore import media, store
from linecore.config import config_path
from linecore.render import failure_text

from .helpers import rule
from .sync_helpers import (
    CHAT,
    JPEG,
    M4A,
    MP4,
    PDF,
    PNG,
    Seq,
    aged,
    archive_dir,
    at,
    att,
    base_rules,
    count_calls,
    download_error,
    download_rule,
    downloads,
    messages_rule,
    msg,
    run_sync,
    sync,
)


def files_of(folder):
    directory = folder / "files"
    return sorted(p.name for p in directory.iterdir()) if directory.is_dir() else []


def test_download_names_files_by_time_and_id(fake_line, archive_root, capsys):
    window = [
        msg(1, 0, "see attached"),
        att(11, 1, 1),
        att(12, 2, 2),
        att(13, 3, 3),
        att(14, 4, 14, file_name="Quarterly Report.pdf"),
    ]
    fake_line.scenario(
        base_rules(
            download_rule(11, JPEG),
            download_rule(12, MP4),
            download_rule(13, M4A),
            download_rule(14, PDF),
            messages_rule(window),
        )
    )
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert code == 0 and out["failed_files"] == []

    folder = archive_dir(archive_root)
    expected = {
        f"{media.stamp(at(1))}_11.jpg",
        f"{media.stamp(at(2))}_12.mp4",
        f"{media.stamp(at(3))}_13.m4a",
        f"{media.stamp(at(4))}_14.pdf",
    }
    assert set(files_of(folder)) == expected
    assert {f["message_id"]: f["type"] for f in out["new_files"]} == {
        "11": "image",
        "12": "video",
        "13": "audio",
        "14": "file",
    }
    first = out["new_files"][0]
    assert first["file"] == f"files/{media.stamp(at(1))}_11.jpg" and first["bytes"] == len(JPEG)
    assert (folder / first["file"]).is_file() and first["path"] == str(folder / first["file"])

    md = (folder / "messages.md").read_text(encoding="utf-8")
    assert f"[Image](files/{media.stamp(at(1))}_11.jpg)" in md
    assert f"[File: Quarterly Report.pdf](files/{media.stamp(at(4))}_14.pdf)" in md

    # no temp files are left behind; the CLI is asked to write a fresh, non-existing path
    assert not [n for n in files_of(folder) if n.endswith(".part")]

    # a second sync downloads nothing again
    before = count_calls(fake_line, "download")
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert out["new_files"] == [] and count_calls(fake_line, "download") == before


@pytest.mark.parametrize(
    ("content_type", "file_name", "payload", "expected"),
    [
        (1, None, JPEG, ".jpg"),
        (1, None, PNG, ".png"),  # declared jpg, really a png
        (1, None, b"GIF89a" + b"\0" * 20, ".gif"),
        (1, None, b"RIFF\x10\0\0\0WEBPVP8 " + b"\0" * 8, ".webp"),
        (2, None, MP4, ".mp4"),
        (2, None, M4A, ".m4a"),  # an audio container sent as a video
        (3, None, M4A, ".m4a"),
        (3, None, MP4, ".m4a"),  # voice messages in an mp4 container stay .m4a
        (14, "report", PDF, ".pdf"),  # no extension, but the bytes say pdf
        (14, "Report.PDF", PDF, ".pdf"),
        (14, "photo.jpeg", JPEG, ".jpeg"),  # equivalent spelling is kept
        (14, "data.xlsx", b"PK\x03\x04" + b"\0" * 20, ".xlsx"),  # unknown magic: trust the name
        (14, "weird.ex/e?", b"abc", ".bin"),
        (14, None, b"abc", ".bin"),
    ],
)
def test_extension_follows_magic_bytes(content_type, file_name, payload, expected):
    record = att(5, 0, content_type, file_name=file_name)
    assert media.final_ext(record, payload[:32]) == expected


def test_sniff_covers_documented_formats():
    assert media.sniff_ext(JPEG) == ".jpg"
    assert media.sniff_ext(PNG) == ".png"
    assert media.sniff_ext(PDF) == ".pdf"
    assert media.sniff_ext(M4A) == ".m4a"
    assert media.sniff_ext(MP4) == ".mp4"
    assert media.sniff_ext(b"") is None and media.sniff_ext(b"hello world!") is None


def test_corrected_extension_in_a_real_sync(fake_line, archive_root, capsys):
    fake_line.scenario(base_rules(download_rule(11, PNG), messages_rule([att(11, 1, 1)])))
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert out["new_files"][0]["file"].endswith("_11.png")


def test_expired_attachment_is_marked_and_not_retried(fake_line, archive_root, capsys):
    window = [att(11, 1, 1), att(12, 2, 2)]
    fake_line.scenario(
        base_rules(
            download_error(11, "line: attachment is no longer available from LINE"),
            download_rule(12, MP4),
            messages_rule(Seq(window, window)),
        )
    )
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert code == 0
    assert [f["message_id"] for f in out["new_files"]] == [
        "12"
    ]  # one failure does not stop the rest
    assert out["failed_files"][0]["message_id"] == "11"
    assert out["failed_files"][0]["reason"] == "expired"

    folder = archive_dir(archive_root)
    md = (folder / "messages.md").read_text(encoding="utf-8")
    assert "[Image] expired" in md
    state = store.read_state(folder / "state.json", CHAT)
    assert state["failed_files"]["11"]["reason"] == "expired"

    run_sync(capsys, CHAT, "--name", "G")
    assert count_calls(fake_line, "download") == 2  # 11 and 12 once each, nothing retried


def test_attachment_over_the_cli_limit(fake_line, archive_root, capsys):
    fake_line.scenario(
        base_rules(
            download_error(11, "line: attachment exceeds the CLI limit of 20 MiB"),
            messages_rule([att(11, 1, 2)]),
        )
    )
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert out["failed_files"][0]["reason"] == "too_large"
    md = (archive_dir(archive_root) / "messages.md").read_text(encoding="utf-8")
    assert "[Video] over 20 MiB, not downloaded" in md


def test_v092_oversize_message_is_permanent(fake_line, archive_root, capsys):
    stderr = (
        "line: This attachment is 31457280 bytes (30 MiB), larger than the limit of "
        "20971520 bytes (20 MiB). Use --output PATH with --max-size to allow up to 1 GiB."
    )
    window = [att(11, 1, 2)]
    fake_line.scenario(base_rules(download_error(11, stderr), messages_rule(Seq(window, window))))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert out["failed_files"][0]["reason"] == "too_large"
    folder = archive_dir(archive_root)
    md = (folder / "messages.md").read_text(encoding="utf-8")
    assert "[Video] over 20 MiB, not downloaded" in md

    run_sync(capsys, CHAT, "--name", "G")
    assert count_calls(fake_line, "download") == 1  # not asked for again
    assert not any("--max-size" in argv for argv in fake_line.argv_calls())


def test_configured_max_bytes_discards_the_download(fake_line, archive_root, capsys):
    window = [att(11, 1, 14, file_name="big.pdf")]
    fake_line.scenario(
        base_rules(download_rule(11, PDF, pad=500), messages_rule(Seq(window, window, window)))
    )
    code, out = run_sync(capsys, CHAT, "--name", "G", "--max-bytes", "100")
    assert out["new_files"] == [] and out["failed_files"][0]["reason"] == "too_large"
    folder = archive_dir(archive_root)
    assert files_of(folder) == []  # the oversized file and its temp file are gone
    assert "[File: big.pdf] over 100 B, not downloaded" in (folder / "messages.md").read_text(
        "utf-8"
    )

    # same limit: not retried
    run_sync(capsys, CHAT, "--name", "G", "--max-bytes", "100")
    assert count_calls(fake_line, "download") == 1

    # a higher limit makes it worth another try
    code, out = run_sync(capsys, CHAT, "--name", "G", "--max-bytes", "10000")
    assert [f["message_id"] for f in out["new_files"]] == ["11"]
    assert count_calls(fake_line, "download") == 2


def test_transient_failures_are_retried_next_sync(fake_line, archive_root, capsys):
    window = [att(11, 1, 1)]
    processing = {
        "exit": 1,
        "stdout": "",
        "stderr": "line: LINE is still processing this attachment; try again later",
    }
    ok = {
        "exit": 0,
        "stdout": {"path": "x", "bytes": 1, "message_id": "11"},
        "write": {"b64": "/9j/4A==", "pad": 10},
    }
    fake_line.scenario(
        base_rules(
            rule(prefix=["download", CHAT, "--message", "11"], responses=[processing, ok]),
            messages_rule(Seq(window, window)),
        )
    )
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert out["failed_files"][0]["reason"] == "processing"
    folder = archive_dir(archive_root)
    assert "still processing" in (folder / "messages.md").read_text(encoding="utf-8")

    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert [f["message_id"] for f in out["new_files"]] == ["11"] and out["failed_files"] == []
    assert store.read_state(folder / "state.json", CHAT)["failed_files"] == {}
    assert "still processing" not in (folder / "messages.md").read_text(encoding="utf-8")


def test_types_filter_and_no_download(fake_line, archive_root, capsys):
    window = [att(11, 1, 1), att(12, 2, 2)]
    fake_line.scenario(
        base_rules(
            download_rule(11, JPEG),
            download_rule(12, MP4),
            messages_rule(Seq(window, window, window)),
        )
    )
    code, out = run_sync(capsys, CHAT, "--name", "G", "--no-download")
    assert out["new_files"] == [] and count_calls(fake_line, "download") == 0
    folder = archive_dir(archive_root)
    md = (folder / "messages.md").read_text(encoding="utf-8")
    assert "[Image] not downloaded" in md and "[Video] not downloaded" in md

    code, out = run_sync(capsys, CHAT, "--name", "G", "--types", "image")
    assert [f["message_id"] for f in out["new_files"]] == ["11"]
    assert count_calls(fake_line, "download") == 1

    # widening the filter later picks up what was skipped (it is still in the window)
    code, out = run_sync(capsys, CHAT, "--name", "G", "--types", "image,video")
    assert [f["message_id"] for f in out["new_files"]] == ["12"]


def test_config_download_settings_apply(fake_line, archive_root, capsys):
    cfg = config_path()
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[download]\ntypes = ["video"]\nmax_bytes = 1000\n', encoding="utf-8")
    window = [att(11, 1, 1), att(12, 2, 2)]
    fake_line.scenario(
        base_rules(download_rule(11, JPEG), download_rule(12, MP4), messages_rule(window))
    )
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert [f["message_id"] for f in out["new_files"]] == ["12"]


@pytest.mark.parametrize(
    ("stderr", "kind"),
    [
        ("line: no saved LINE session; run line login", "not_logged_in"),
        (
            "line: LINE rejected the token refresh; run line login to sign in again",
            "authentication_failed",
        ),
    ],
)
def test_login_problem_stops_downloading_without_marking_attachments(
    fake_line, archive_root, capsys, stderr, kind
):
    window = [att(11, 1, 1), att(12, 2, 1)]
    fake_line.scenario(
        base_rules(
            rule(
                prefix=["download", CHAT],
                exit=1,
                stderr=stderr,
            ),
            messages_rule(window),
        )
    )
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert code == 0 and count_calls(fake_line, "download") == 1  # gave up after the first
    assert out["failed_files"][0]["kind"] == kind
    assert any("stopped downloading" in w for w in out["warnings"])
    state = store.read_state(archive_dir(archive_root) / "state.json", CHAT)
    # the attachments themselves are fine: noted as not tried, so the next sync fetches them
    assert {k: v["reason"] for k, v in state["failed_files"].items()} == {
        "11": "stopped",
        "12": "stopped",
    }
    assert out["missing_files"]["count"] == 2 and out["missing_files"]["reasons"] == {"stopped": 2}
    assert any("not saved yet" in w for w in out["warnings"])


def test_download_never_overwrites(tmp_path, fake_line, monkeypatch):
    record = att(11, 1, 1)
    fake_line.scenario([download_rule(11, JPEG)])
    files = tmp_path / "files"
    files.mkdir()
    taken = files / f"{media.stamp(at(1))}_11.jpg"
    taken.write_bytes(b"precious")
    result = media.download_attachment(CHAT, record, files, max_bytes=10_000)
    assert result.ok and result.path != taken
    assert result.path.name == f"{media.stamp(at(1))}_11-1.jpg"
    assert taken.read_bytes() == b"precious"


def test_index_files_ignores_partial_downloads(tmp_path):
    (tmp_path / "20251009-000100_11.jpg").write_bytes(b"x")
    (tmp_path / "20251009-000200_12.part").write_bytes(b"x")
    (tmp_path / "notes.txt").write_bytes(b"x")
    assert media.index_files(tmp_path) == {"11": "20251009-000100_11.jpg"}


def test_download_json_shape_is_documented_not_trusted(fake_line, archive_root, capsys):
    """The real file size wins over whatever `bytes` the CLI printed."""
    response = {
        "exit": 0,
        "stdout": json.dumps({"path": "x", "bytes": 999999, "message_id": "11"}),
        "write": {"b64": "/9j/4A==", "pad": 0},
    }
    fake_line.scenario(
        base_rules(
            rule(prefix=["download", CHAT, "--message", "11"], responses=[response]),
            messages_rule([att(11, 1, 1)]),
        )
    )
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert out["new_files"][0]["bytes"] == 4


# ------------------------------------------------------------------ catching up on missing files

NEWEST = aged(msg(900, 0, "newest"), 0)


def seed(archive_root, *records, failed=None, name="G"):
    """An archive as some earlier sync (any version) left it: messages, no files."""
    folder = archive_root / f"{name}__{CHAT}"
    folder.mkdir(parents=True)
    store.write_jsonl(folder / "messages.jsonl", records)
    if failed:
        store.write_json(
            folder / "state.json", {**store.new_state(CHAT), "name": name, "failed_files": failed}
        )
    return folder


def state_reasons(folder):
    state = store.read_state(folder / "state.json", CHAT)
    return {k: v["reason"] for k, v in state["failed_files"].items()}


def test_no_download_is_recorded_and_caught_up_outside_the_newest_page(
    fake_line, archive_root, capsys
):
    photo = aged(att(11, 0), 2)
    fake_line.scenario(
        base_rules(download_rule(11, JPEG), messages_rule(Seq([photo], [NEWEST], [NEWEST])))
    )
    code, out = run_sync(capsys, CHAT, "--name", "G", "--no-download")
    assert code == 0 and downloads(fake_line) == [] and out["failed_files"] == []
    missing = out["missing_files"]
    assert (missing["count"], missing["reasons"], missing["lost"]) == (1, {"no_download": 1}, 0)
    assert missing["oldest"] == sync.iso_utc(photo["created_time"])
    (warning,) = out["warnings"]
    assert "1 attachment(s)" in warning and "--no-download" in warning
    assert media.RETENTION in warning
    folder = archive_dir(archive_root)
    assert state_reasons(folder) == {"11": "no_download"}
    assert "[Image] not downloaded yet" in (folder / "messages.md").read_text(encoding="utf-8")

    code, out = run_sync(capsys, CHAT, "--name", "G")  # 11 is not in the page any more
    assert [f["message_id"] for f in out["new_files"]] == ["11"]
    assert out["missing_files"] == {"count": 0, "reasons": {}, "oldest": None, "lost": 0}
    assert out["warnings"] == [] and state_reasons(folder) == {}
    assert "[Image](files/" in (folder / "messages.md").read_text(encoding="utf-8")

    run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11"]


def test_rows_of_older_versions_without_a_record(fake_line, archive_root, capsys):
    folder = seed(archive_root, aged(att(10, 0), 40), aged(att(11, 0), 13))
    fake_line.scenario(base_rules(download_rule(11, JPEG), messages_rule([NEWEST])))
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert code == 0 and downloads(fake_line) == ["11"]
    assert out["failed_files"] == [] and out["warnings"] == []  # the lost one is only counted
    assert out["missing_files"] == {"count": 0, "reasons": {}, "oldest": None, "lost": 1}
    assert state_reasons(folder) == {"10": "aged_out"}
    assert "[Image] not saved in time" in (folder / "messages.md").read_text(encoding="utf-8")


def test_hundreds_of_old_missing_rows_cost_nothing(fake_line, archive_root, capsys):
    seed(archive_root, *[aged(att(1000 + i, 0), 20 + i) for i in range(300)])
    fake_line.scenario(base_rules(messages_rule([NEWEST])))
    for _ in range(2):
        code, out = run_sync(capsys, CHAT, "--name", "G")
        assert code == 0 and out["warnings"] == [] and out["failed_files"] == []
        assert out["missing_files"]["count"] == 0 and out["missing_files"]["lost"] == 300
    assert downloads(fake_line) == []


def test_catch_up_is_bounded_oldest_first_after_the_new_messages(
    fake_line, archive_root, capsys, monkeypatch
):
    monkeypatch.setattr(sync, "CATCH_UP_LIMIT", 2)
    seed(archive_root, *[aged(att(mid, 0), days) for mid, days in ((23, 3), (21, 9), (22, 6))])
    window = [aged(att(31, 0), 0)]
    rules = [download_rule(mid, JPEG) for mid in (21, 22, 23, 31)]
    fake_line.scenario(base_rules(*rules, messages_rule(window)))
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["31", "21", "22"]
    assert out["missing_files"]["count"] == 1
    assert out["missing_files"]["reasons"] == {"queued": 1}
    assert any("1 attachment(s)" in w for w in out["warnings"])
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line)[3:] == ["23"] and out["missing_files"]["count"] == 0


def test_catch_up_stops_when_its_time_is_used_up(fake_line, archive_root, capsys, monkeypatch):
    monkeypatch.setattr(sync, "CATCH_UP_SECONDS", 0)
    seed(archive_root, aged(att(11, 0), 3))
    fake_line.scenario(base_rules(download_rule(11, JPEG), messages_rule([NEWEST])))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == [] and out["missing_files"]["reasons"] == {"queued": 1}


def test_a_login_problem_stops_the_catch_up(fake_line, archive_root, capsys):
    folder = seed(archive_root, aged(att(11, 0), 5), aged(att(12, 0), 4))
    gone = download_error(11, "line: no saved LINE session; run line login")
    fake_line.scenario(base_rules(gone, download_rule(12, JPEG), messages_rule([NEWEST])))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11"]
    assert state_reasons(folder) == {"11": "stopped", "12": "stopped"}
    assert out["missing_files"]["reasons"] == {"stopped": 2}

    # a login problem with a new message's own attachment: no catch-up at all
    window = [aged(att(31, 0), 0)]
    gone = download_error(31, "line: no saved LINE session; run line login")
    fake_line.scenario(base_rules(gone, download_rule(11, JPEG), messages_rule(window)))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["31"] and out["missing_files"]["reasons"] == {"stopped": 3}

    # logged in again: all of them are fetched, though the page has moved on
    rules = [download_rule(mid, JPEG) for mid in (11, 12, 31)]
    fake_line.scenario(base_rules(*rules, messages_rule([NEWEST])))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11", "12", "31"] and state_reasons(folder) == {}


def test_a_failure_that_is_not_about_the_file_ends_the_catch_up_and_waits_its_turn(
    fake_line, archive_root, capsys
):
    folder = seed(archive_root, aged(att(11, 0), 5), aged(att(12, 0), 4))
    offline = download_error(11, "line: dial tcp: i/o timeout")
    fake_line.scenario(base_rules(offline, download_rule(12, JPEG), messages_rule([NEWEST])))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11"]
    assert out["missing_files"]["reasons"] == {"network": 1, "queued": 1}
    assert state_reasons(folder) == {"11": "network", "12": "queued"}
    run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11", "12", "11"]  # the one that failed never blocks the rest


def test_catch_up_respects_types_and_limits(fake_line, archive_root, capsys):
    folder = seed(
        archive_root,
        aged(att(11, 0, 2), 5),
        aged(att(12, 0, 1), 4),
        aged(att(13, 0, 1), 3),
        failed={"13": {"reason": "too_large", "limit": 100, "at": "x"}},
    )
    rules = [download_rule(11, MP4), download_rule(12, JPEG, pad=500), download_rule(13, JPEG)]
    fake_line.scenario(base_rules(*rules, messages_rule([NEWEST])))
    _, out = run_sync(capsys, CHAT, "--name", "G", "--types", "image", "--max-bytes", "100")
    assert downloads(fake_line) == ["12"] and out["new_files"] == []
    assert out["failed_files"][0]["reason"] == "too_large"
    assert state_reasons(folder) == {"11": "type_excluded", "12": "too_large", "13": "too_large"}
    assert out["missing_files"]["reasons"] == {"type_excluded": 1}
    assert any("not saved yet" in w for w in out["warnings"])  # only this run left videos out

    _, out = run_sync(capsys, CHAT, "--name", "G", "--types", "image", "--max-bytes", "100")
    assert downloads(fake_line) == ["12"]  # final for this limit

    _, out = run_sync(capsys, CHAT, "--name", "G", "--no-download")
    assert downloads(fake_line) == ["12"]
    assert out["missing_files"]["reasons"] == {"no_download": 1, "too_large": 2}

    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert sorted(downloads(fake_line)[1:]) == ["11", "12", "13"]
    assert out["missing_files"]["count"] == 0


def test_types_excluded_by_the_config_are_counted_without_a_warning(
    fake_line, archive_root, capsys
):
    cfg = config_path()
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[download]\ntypes = ["image"]\n', encoding="utf-8")
    folder = seed(archive_root, aged(att(11, 0, 2), 5))
    fake_line.scenario(base_rules(messages_rule([NEWEST, aged(att(31, 0, 2), 1)])))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert out["missing_files"]["reasons"] == {"type_excluded": 2} and out["warnings"] == []
    assert state_reasons(folder) == {"11": "type_excluded", "31": "type_excluded"}


@pytest.mark.parametrize(
    ("stderr", "reason"),
    [
        (
            "line: Message was not found in available history of the selected chat (300 messages "
            "checked); older history may be unavailable.",
            "message_not_found",
        ),
        (
            "line: Message was not found within the lookup budget (10 pages, 1000 messages "
            "checked; stopped at count_limit).",
            "lookup_incomplete",
        ),
        ("line: attachment is no longer available from LINE", "expired"),
    ],
)
def test_a_message_line_no_longer_has_is_asked_for_once(
    fake_line, archive_root, capsys, stderr, reason
):
    folder = seed(archive_root, aged(att(11, 0), 13.9), aged(att(12, 0), 4))
    fake_line.scenario(
        base_rules(download_error(11, stderr), download_rule(12, JPEG), messages_rule([NEWEST]))
    )
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11", "12"]  # it does not end the catch-up
    assert out["failed_files"][0]["reason"] == reason and state_reasons(folder) == {"11": reason}
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11", "12"]
    assert out["missing_files"] == {"count": 0, "reasons": {}, "oldest": None, "lost": 1}
    assert out["warnings"] == [] and out["failed_files"] == []


def test_a_message_served_again_is_tried_again():
    gone = {"reason": "message_not_found"}
    assert media.should_retry(gone, 1) and not media.should_retry(gone, 1, served=False)
    slow = {"reason": "lookup_incomplete", "message": "History lookup deadline expired after 30s"}
    assert media.should_retry(slow, 1, served=False)  # the network was slow; it may be there


def test_messages_behind_the_lookup_budget_are_not_tried(
    fake_line, archive_root, capsys, monkeypatch
):
    monkeypatch.setattr(media, "LOOKUP_DEPTH", 3)
    newer = [aged(msg(50 + i, 0), 2) for i in range(2)]
    folder = seed(archive_root, aged(att(11, 0), 5), aged(att(12, 0), 4), *newer)
    fake_line.scenario(base_rules(download_rule(12, JPEG), messages_rule([NEWEST])))
    run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == []  # 12 has three newer messages, 11 has four
    assert state_reasons(folder) == {"11": "lookup_incomplete", "12": "lookup_incomplete"}


def test_a_failed_attachment_that_ages_out_keeps_its_first_reason(fake_line, archive_root, capsys):
    failed = {"11": {"reason": "processing", "at": "x"}}
    folder = seed(archive_root, aged(att(11, 0), 30), failed=failed)
    fake_line.scenario(base_rules(messages_rule([NEWEST])))
    run_sync(capsys, CHAT, "--name", "G")
    record = store.read_state(folder / "state.json", CHAT)["failed_files"]["11"]
    assert (record["reason"], record["was"]) == ("aged_out", "processing")
    assert downloads(fake_line) == []


def test_a_wrong_clock_does_not_give_up_attachments_for_good(fake_line, archive_root, capsys):
    folder = seed(archive_root, aged(att(11, 0), 3), failed={"11": {"reason": "aged_out"}})
    fake_line.scenario(base_rules(download_rule(11, JPEG), messages_rule([NEWEST])))
    run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11"] and state_reasons(folder) == {}


def test_nothing_is_asked_for_when_line_serves_no_history(fake_line, archive_root, capsys):
    """An old chat ID after a login change: "not found" there says nothing about the new ID."""
    folder = seed(archive_root, aged(att(11, 0), 3))
    fake_line.scenario(base_rules(download_rule(11, JPEG), messages_rule([])))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == [] and state_reasons(folder) == {"11": "queued"}


UNDECRYPTABLE = "line: Could not decrypt the attachment metadata."
SLOW_LOOKUP = (
    "line: History lookup deadline expired after 4 completed pages and 400 messages; the target's "
    "absence is not established."
)
PROCESSING = "line: LINE is still processing this attachment; try again later"
NOT_FOUND = "line: Message was not found in available history of the selected chat (300 messages)."


def failed_record(folder, mid):
    return store.read_state(folder / "state.json", CHAT)["failed_files"][str(mid)]


def hours_later(folder, hours):
    """Make the recorded attempts look `hours` older."""
    state = store.read_state(folder / "state.json", CHAT)
    stamp = sync.iso_utc(int((time.time() - hours * 3600) * 1000))
    for record in state["failed_files"].values():
        record["at"] = stamp
    store.write_json(folder / "state.json", state)


@pytest.mark.parametrize("stderr", [UNDECRYPTABLE, SLOW_LOOKUP, PROCESSING, NOT_FOUND])
def test_a_fault_of_one_file_does_not_end_the_catch_up(fake_line, archive_root, capsys, stderr):
    bad = [aged(att(10 + i, 0), 9 - i / 10) for i in range(6)]
    seed(archive_root, *bad, aged(att(50, 0), 8))
    rules = [download_error(r["id"], stderr) for r in bad]
    fake_line.scenario(base_rules(*rules, download_rule(50), messages_rule([NEWEST])))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert [f["message_id"] for f in out["new_files"]] == ["50"]


def test_undecryptable_attachments_get_a_second_try_and_are_then_final_unless_served(
    fake_line, archive_root, capsys
):
    bad = aged(att(11, 0), 5)
    folder = seed(archive_root, bad)
    window = Seq([NEWEST], [NEWEST], [NEWEST], [bad, NEWEST])
    fake_line.scenario(base_rules(download_error(11, UNDECRYPTABLE), messages_rule(window)))
    for tries, count, lost in ((1, 1, 0), (2, 0, 1), (2, 0, 1)):
        _, out = run_sync(capsys, CHAT, "--name", "G")
        assert downloads(fake_line) == ["11"] * tries
        assert state_reasons(folder) == {"11": "undecryptable"}
        assert (out["missing_files"]["count"], out["missing_files"]["lost"]) == (count, lost)
        assert out["warnings"] == []
    assert "cannot decrypt" in (folder / "messages.md").read_text(encoding="utf-8")
    hours_later(folder, 7)
    run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11"] * 3


def test_unexplained_failures_in_a_row_end_the_catch_up(fake_line, archive_root, capsys):
    seed(archive_root, *[aged(att(11 + i, 0), 9 - i) for i in range(5)])
    text = "line: LINE request failed; check your connection and LINE account settings"
    odd = rule(prefix=["download", CHAT], exit=1, stderr=text)
    fake_line.scenario(base_rules(odd, messages_rule([NEWEST])))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11", "12", "13"]
    assert out["missing_files"]["reasons"] == {"error": 3, "queued": 2}


@pytest.mark.parametrize("stderr", [PROCESSING, "line: LINE command deadline exceeded"])
def test_a_file_that_keeps_failing_is_tried_less_and_less(fake_line, archive_root, capsys, stderr):
    folder = seed(archive_root, aged(att(11, 0), 3))
    fake_line.scenario(base_rules(download_error(11, stderr), messages_rule([NEWEST])))
    for _ in range(4):
        _, out = run_sync(capsys, CHAT, "--name", "G")
        assert out["missing_files"]["count"] == 1
    assert len(downloads(fake_line)) == 2  # one free retry, then it waits
    assert out["warnings"] == [] and failed_record(folder, 11)["tries"] == 2
    hours_later(folder, 7)
    for _ in range(2):
        run_sync(capsys, CHAT, "--name", "G")
    assert len(downloads(fake_line)) == 3 and failed_record(folder, 11)["tries"] == 3
    hours_later(folder, 7)
    run_sync(capsys, CHAT, "--name", "G")
    assert len(downloads(fake_line)) == 3  # 12 hours now


def test_pauses_ignore_network_errors_and_unreadable_times():
    now = int(time.time() * 1000)
    record = {"reason": "error", "tries": 5, "at": sync.iso_utc(now)}
    assert media.paused(record, now + 47 * 3_600_000)
    assert not media.paused(record, now + 49 * 3_600_000)
    assert not media.paused({**record, "reason": "network"}, now + 1000)
    assert not media.paused({**record, "at": "x"}, now + 1000)
    assert not media.paused({"reason": "error", "at": sync.iso_utc(now)}, now + 1000)  # no count
    assert not media.paused({"reason": "queued", "at": sync.iso_utc(now)}, now + 1000)


def test_probably_expired_files_never_starve_the_living(
    fake_line, archive_root, capsys, monkeypatch
):
    monkeypatch.setattr(sync, "CATCH_UP_LIMIT", 3)
    dead = [aged(att(10 + i, 0), 14.9 - i / 10) for i in range(4)]
    alive = [aged(att(20 + i, 0), 13.5 - i) for i in range(2)]
    seed(archive_root, *dead, *alive, aged(att(30, 0), 16))
    rules = [download_error(r["id"], NOT_FOUND) for r in dead] + [download_rule(20)]
    fake_line.scenario(base_rules(*rules, download_rule(21), messages_rule([NEWEST])))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["20", "21", "10"]
    assert out["missing_files"]["lost"] == 2  # 10, and 30 that was not even tried


EXPIRED = "line: attachment is no longer available from LINE"


def pdf(mid, days):
    return aged(att(mid, 0, 14, file_name="a.pdf"), days)


@pytest.mark.parametrize("new", [False, True])
def test_a_file_that_expires_soon_comes_before_older_photos(fake_line, archive_root, capsys, new):
    """LINE keeps generic files for about 7 days only, also when it still serves the message."""
    rows = [pdf(10, 9), aged(att(11, 0), 13.2), aged(att(12, 0, 2), 9), pdf(13, 6.5), pdf(14, 1)]
    folder = seed(archive_root, *([] if new else rows))
    rules = [download_rule(r["id"]) for r in rows[1:]] + [download_error(10, EXPIRED)]
    window = Seq([*rows, NEWEST], [NEWEST]) if new else [NEWEST]
    fake_line.scenario(base_rules(*rules, messages_rule(window)))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    # 10 has probably expired: last, but that is an observation, so it gets its one attempt
    assert downloads(fake_line) == ["13", "11", "12", "14", "10"]
    assert (out["missing_files"]["count"], out["missing_files"]["lost"]) == (0, 1)
    run_sync(capsys, CHAT, "--name", "G")
    assert len(downloads(fake_line)) == 5 and state_reasons(folder) == {"10": "expired"}


def test_probably_expired_files_wait_behind_the_living_and_are_not_skipped(
    fake_line, archive_root, capsys, monkeypatch
):
    monkeypatch.setattr(sync, "CATCH_UP_LIMIT", 2)
    seed(archive_root, *[pdf(10 + i, 13 - i) for i in range(3)], aged(att(20, 0), 1))
    rules = [download_error(10, EXPIRED), download_rule(11, PDF), download_rule(12, PDF)]
    fake_line.scenario(base_rules(*rules, download_rule(20), messages_rule([NEWEST])))
    for expected in (["20", "10"], ["20", "10", "11", "12"]):
        _, out = run_sync(capsys, CHAT, "--name", "G")
        assert downloads(fake_line) == expected
    assert out["missing_files"]["count"] == 0  # LINE still had two of them after all


class Killed(BaseException):
    pass


def test_a_sync_killed_during_the_catch_up_loses_nothing(
    fake_line, archive_root, capsys, monkeypatch
):
    folder = seed(archive_root, aged(att(11, 0), 3))
    window = [aged(msg(80, 0, "brand new"), 0.01)]
    fake_line.scenario(base_rules(download_rule(11), messages_rule(window)))

    def killed(*args, **kwargs):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(media, "download_attachment", killed)
        with pytest.raises(Killed):
            sync.main([CHAT, "--name", "G"])
    assert "brand new" in (folder / "messages.md").read_text(encoding="utf-8")
    assert state_reasons(folder) == {"11": "interrupted"}

    _, out = run_sync(capsys, CHAT, "--name", "G")  # its summary never came: report it now
    assert out["new_messages"] == 1 and out["new_messages_from_line"]
    assert [f["message_id"] for f in out["new_files"]] == ["11"]
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert out["new_messages"] == 0
    assert store.UNREPORTED not in store.read_state(folder / "state.json", CHAT)


def kill_on(monkeypatch, message_id):
    """The process is killed whenever it downloads this attachment. Returns the attempts."""
    real, asked = media.download_attachment, []

    def download(chat_id, record, *args, **kwargs):
        asked.append(record["id"])
        if record["id"] == message_id:
            raise Killed
        return real(chat_id, record, *args, **kwargs)

    monkeypatch.setattr(media, "download_attachment", download)
    return asked


@pytest.mark.parametrize("new", [False, True])
def test_a_download_that_gets_the_sync_killed_does_not_block_the_others(
    fake_line, archive_root, capsys, monkeypatch, new
):
    photos = [aged(att(11, 0), 3), aged(att(12, 0), 2)]
    folder = seed(archive_root, *([] if new else photos))
    window = [*photos, NEWEST] if new else [NEWEST]
    fake_line.scenario(base_rules(download_rule(12), messages_rule(window)))
    asked = kill_on(monkeypatch, "11")
    with pytest.raises(Killed):
        sync.main([CHAT, "--name", "G"])
    record = failed_record(folder, 11)
    assert (record["reason"], record["tries"]) == ("interrupted", 1)
    with pytest.raises(Killed):
        sync.main([CHAT, "--name", "G"])
    assert asked == ["11", "12", "11"]
    _, out = run_sync(capsys, CHAT, "--name", "G")  # now the slow one waits, and a sync finishes
    assert asked == ["11", "12", "11"] and out["new_messages"] == (3 if new else 1)
    assert out["missing_files"]["reasons"] == {"interrupted": 1} and out["warnings"] == []
    assert "interrupted" in (folder / "messages.md").read_text(encoding="utf-8")
    hours_later(folder, 7)
    with pytest.raises(Killed):
        sync.main([CHAT, "--name", "G"])
    assert failed_record(folder, 11)["tries"] == 3


def test_an_interrupted_attempt_is_no_undecryptable_answer(
    fake_line, archive_root, capsys, monkeypatch
):
    folder = seed(archive_root, aged(att(11, 0), 3))
    fake_line.scenario(base_rules(download_error(11, UNDECRYPTABLE), messages_rule([NEWEST])))

    def killed_sync():
        with monkeypatch.context() as patch:
            kill_on(patch, "11")
            with pytest.raises(Killed):
                sync.main([CHAT, "--name", "G"])
        hours_later(folder, 50)

    for answers, count in ((1, 1), (2, 0)):  # final after two answers, however often it was killed
        killed_sync()
        _, out = run_sync(capsys, CHAT, "--name", "G")
        hours_later(folder, 50)
        assert downloads(fake_line) == ["11"] * answers
        assert out["missing_files"]["count"] == count
    run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11"] * 2


def test_a_sync_killed_during_its_first_download_reports_the_messages_later(
    fake_line, archive_root, capsys, monkeypatch
):
    window = [aged(att(11, 0), 0.2), aged(msg(12, 0, "brand new"), 0.1)]
    fake_line.scenario(base_rules(download_rule(11), messages_rule(window)))
    with monkeypatch.context() as patch:
        kill_on(patch, "11")
        with pytest.raises(Killed):
            sync.main([CHAT, "--name", "G"])
    folder = archive_dir(archive_root)
    text = (folder / "messages.md").read_text(encoding="utf-8")
    assert "brand new" in text and "[Image] not downloaded yet" in text
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert out["new_messages"] == 2 and out["new_messages_from_line"]
    assert [f["message_id"] for f in out["new_files"]] == ["11"]


@pytest.mark.parametrize("where", ["whoami", "emoji"])
def test_a_sync_killed_before_its_first_save_reports_the_messages_later(
    fake_line, archive_root, capsys, monkeypatch, where
):
    fake_line.scenario(base_rules(messages_rule([NEWEST])))

    def killed(*args, **kwargs):
        raise Killed

    with monkeypatch.context() as patch:
        if where == "whoami":
            patch.setattr(sync.Syncer, "self_mid", killed)
        else:
            patch.setattr(sync.emoji, "ensure", killed)
        with pytest.raises(Killed):
            sync.main([CHAT, "--name", "G"])
    assert (archive_dir(archive_root) / "messages.jsonl").is_file()
    for expected in (1, 0):
        _, out = run_sync(capsys, CHAT, "--name", "G")
        assert out["new_messages"] == expected


@pytest.mark.parametrize("new", [False, True])
def test_a_disk_error_during_a_download_is_reported_and_loses_nothing(
    fake_line, archive_root, capsys, monkeypatch, new
):
    photos = [aged(att(11, 0), 3), aged(att(12, 0), 2)]
    folder = seed(archive_root, *([] if new else photos))
    window = [*photos, NEWEST] if new else [NEWEST]
    rules = [download_rule(11), download_rule(12)]
    fake_line.scenario(base_rules(*rules, messages_rule(window)))

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    real = os.replace  # not os.rename: on Windows that refuses an existing target
    with monkeypatch.context() as patch:
        patch.setattr(media.os, "replace", full, raising=True)
        # only the attachments: the text files of the archive can still be written
        patch.setattr(store, "_replace", lambda src, dst: real(src, dst))
        code, out = run_sync(capsys, CHAT, "--name", "G")
    assert code == 0 and out["new_messages"] == (3 if new else 1)
    assert [f["kind"] for f in out["failed_files"]] == ["archive_unwritable"]
    assert any("No space left" in w for w in out["warnings"])
    assert out["missing_files"]["reasons"] == {"archive_unwritable": 1, "stopped": 1}
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert out["new_messages"] == 0
    assert [f["message_id"] for f in out["new_files"]] == ["12", "11"]  # the failed one waits
    assert state_reasons(folder) == {}


def test_a_disk_that_fills_up_during_the_downloads_still_gives_a_summary(
    fake_line, archive_root, capsys, monkeypatch
):
    seed(archive_root, aged(att(11, 0), 3))
    fake_line.scenario(base_rules(download_rule(11), messages_rule([NEWEST])))
    real, full = media.download_attachment, []

    def download(*args, **kwargs):
        full.append(True)
        return real(*args, **kwargs)

    write = store.atomic_write_text

    def atomic_write_text(path, text):
        if full:
            raise OSError(28, "No space left on device")
        write(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(media, "download_attachment", download)
        patch.setattr(store, "atomic_write_text", atomic_write_text)
        code, out = run_sync(capsys, CHAT, "--name", "G")
    assert code == 0 and out["new_messages"] == 1 and len(out["new_files"]) == 1
    assert any("No space left" in w for w in out["warnings"])


def test_a_file_named_part_is_saved_once(fake_line, archive_root, capsys):
    folder = seed(archive_root, aged(att(11, 0, 14, file_name="movie.PART"), 3))
    fake_line.scenario(base_rules(download_rule(11, b"data"), messages_rule([NEWEST])))
    for _ in range(2):
        _, out = run_sync(capsys, CHAT, "--name", "G")
        assert out["missing_files"]["count"] == 0
    (name,) = files_of(folder)
    assert name.endswith("_11.bin") and downloads(fake_line) == ["11"]


def test_an_old_copy_goes_only_after_the_new_one_is_saved(tmp_path, fake_line):
    record = att(11, 1, 14, file_name="movie.part")
    old = tmp_path / f"{media.stamp(at(1))}_11.part"  # saved by an older version of the skill
    old.write_bytes(b"data")
    os.utime(old, (1, 1))
    fake_line.scenario([download_error(11, "line: dial tcp: i/o timeout")])
    assert not media.download_attachment(CHAT, record, tmp_path, max_bytes=10_000).ok
    assert old.exists()


def test_messages_that_arrive_during_the_downloads_are_rendered(
    fake_line, archive_root, capsys, monkeypatch
):
    folder = seed(archive_root, aged(att(11, 0), 3))
    fake_line.scenario(base_rules(download_rule(11), messages_rule([NEWEST])))
    real = media.download_attachment

    def meanwhile(*args, **kwargs):  # what watch.py does
        store.append_jsonl(folder / "messages.jsonl", [aged(msg(950, 0, "just in"), -0.01)])
        return real(*args, **kwargs)

    monkeypatch.setattr(media, "download_attachment", meanwhile)
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert "just in" in (folder / "messages.md").read_text(encoding="utf-8")
    state = store.read_state(folder / "state.json", CHAT)
    assert state["newest_message_id"] == "950" and state["failed_files"] == {}
    assert out["total_messages"] == 3


def test_a_file_another_sync_saved_meanwhile_is_not_loaded_again(
    fake_line, archive_root, capsys, monkeypatch
):
    folder = seed(archive_root, *[aged(att(11 + i, 0), 5 - i) for i in range(3)])
    rules = [download_rule(11 + i) for i in range(3)]
    fake_line.scenario(base_rules(*rules, messages_rule([NEWEST])))
    real, nested = media.download_attachment, []

    def overlap(*args, **kwargs):
        if not nested:
            nested.append(True)
            sync.main([CHAT, "--name", "G"])
        return real(*args, **kwargs)

    monkeypatch.setattr(media, "download_attachment", overlap)
    sync.main([CHAT, "--name", "G"])
    names = [name.split("_")[1] for name in files_of(folder)]
    # only the one that was already being loaded came twice
    assert sorted(names) == ["11-1.jpg", "11.jpg", "12.jpg", "13.jpg"]


def test_temp_files_are_per_process_and_old_ones_are_removed(tmp_path, fake_line):
    record = att(11, 1, 1)
    fake_line.scenario([download_rule(11)])
    stem = f"{media.stamp(at(1))}_11"
    crashed, running = tmp_path / f"{stem}.part", tmp_path / f"{stem}.999999.part"
    for part in (crashed, running):
        part.write_bytes(b"x")
    os.utime(crashed, (1, 1))
    assert media.download_attachment(CHAT, record, tmp_path, max_bytes=10_000).ok
    assert not crashed.exists() and running.exists()
    assert f"{stem}.{os.getpid()}.part" in fake_line.argv_calls()[-1][5]


def test_archived_attachments_in_the_page_are_bounded_too(
    fake_line, archive_root, capsys, monkeypatch
):
    monkeypatch.setattr(sync, "CATCH_UP_LIMIT", 2)
    photos = [aged(att(11 + i, 0), 5 - i) for i in range(4)]
    fresh = [aged(att(31 + i, 0), 0.5 - i / 10) for i in range(3)]
    rules = [download_rule(r["id"]) for r in photos + fresh]
    fake_line.scenario(base_rules(*rules, messages_rule(Seq(photos, photos + fresh))))
    run_sync(capsys, CHAT, "--name", "G", "--no-download")
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["31", "32", "33", "11", "12"]  # the new ones have no limit
    assert out["missing_files"]["reasons"] == {"queued": 2}


@pytest.mark.parametrize(
    ("stderr", "tried"),
    [("line: dial tcp: i/o timeout", 1), ("line: LINE command deadline exceeded", 3)],
)
def test_an_outage_stops_the_new_attachments_and_the_catch_up(
    fake_line, archive_root, capsys, stderr, tried
):
    seed(archive_root, aged(att(11, 0), 3))
    window = [aged(att(31 + i, 0), 0.5 - i / 10) for i in range(5)]
    broken = rule(prefix=["download", CHAT], exit=1, stderr=stderr)
    fake_line.scenario(base_rules(broken, messages_rule(window)))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["31", "32", "33"][:tried]
    assert out["missing_files"]["reasons"]["queued"] == 6 - tried


def test_the_reason_survives_when_an_attachment_ages_out(fake_line, archive_root, capsys):
    cfg = config_path()
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[download]\ntypes = ["image"]\n', encoding="utf-8")
    failed = {
        "11": {"reason": "type_excluded", "at": "x"},
        "12": {"reason": "no_download", "at": "x"},
        "13": {"reason": "queued", "was": "processing", "at": "x"},
    }
    rows = [aged(att(11, 0, 2), 20), aged(att(12, 0), 20), aged(att(13, 0), 20)]
    folder = seed(archive_root, *rows, failed=failed)
    fake_line.scenario(base_rules(messages_rule([NEWEST])))
    for _ in range(2):
        _, out = run_sync(capsys, CHAT, "--name", "G")
        assert (out["missing_files"]["count"], out["missing_files"]["lost"]) == (0, 2)
        assert failed_record(folder, 11)["reason"] == "type_excluded"
        for mid, was in ((12, "no_download"), (13, "processing")):
            record = failed_record(folder, mid)
            assert (record["reason"], record["was"]) == ("aged_out", was)
    cfg.unlink()  # videos wanted again: now it is a loss
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert out["missing_files"]["lost"] == 3 and failed_record(folder, 11)["was"] == "type_excluded"


def test_an_attachment_without_a_time_is_tried(fake_line, archive_root, capsys):
    timeless = {**att(11, 0), "created_time": 0}
    folder = seed(archive_root, timeless, aged(att(12, 0), 3))
    fake_line.scenario(
        base_rules(download_error(11, PROCESSING), download_rule(12), messages_rule([NEWEST]))
    )
    _, out = run_sync(capsys, CHAT, "--name", "G", "--no-download")
    assert out["missing_files"]["count"] == 2 and "None" not in out["warnings"][0]
    _, out = run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["12", "11"]
    assert out["missing_files"]["count"] == 1 and out["missing_files"]["oldest"] is None
    for _ in range(8):  # it cannot age out, so its attempts are limited
        hours_later(folder, 50)
        run_sync(capsys, CHAT, "--name", "G")
    assert len(downloads(fake_line)) == 1 + len(media.RETRY_PAUSES)
    assert state_reasons(folder) == {"11": "aged_out"}


def test_the_warning_is_about_the_ones_it_counts(fake_line, archive_root, capsys):
    cfg = config_path()
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[download]\ntypes = ["image"]\n', encoding="utf-8")
    video, photo = aged(att(11, 0, 2), 12), aged(att(12, 0), 1)
    seed(archive_root, video, photo)
    fake_line.scenario(base_rules(messages_rule([NEWEST])))
    _, out = run_sync(capsys, CHAT, "--name", "G", "--no-download")
    (warning,) = out["warnings"]
    assert warning.startswith("1 attachment(s)") and "without --no-download" in warning
    assert sync.iso_utc(photo["created_time"]) in warning and "--types" not in warning
    assert out["missing_files"]["oldest"] == sync.iso_utc(video["created_time"])


def test_the_advice_fits_the_reason(fake_line, archive_root, capsys, monkeypatch):
    seed(archive_root, aged(att(11, 0, 1), 5), aged(att(12, 0, 2), 4))
    fake_line.scenario(base_rules(download_rule(11), messages_rule([NEWEST])))
    _, out = run_sync(capsys, CHAT, "--name", "G", "--types", "image")
    (warning,) = out["warnings"]
    assert "without --types" in warning and "--no-download" not in warning

    monkeypatch.setattr(sync, "CATCH_UP_LIMIT", 0)
    _, out = run_sync(capsys, CHAT, "--name", "G")
    (warning,) = out["warnings"]
    assert "to fetch more" in warning and "without" not in warning

    fake_line.scenario(base_rules(messages_rule([])))
    _, out = run_sync(capsys, CHAT, "--name", "G")
    (warning,) = out["warnings"]
    assert "migrate_archive.py" in warning and "without" not in warning


def test_the_lookup_budget_applies_to_served_messages_too(
    fake_line, archive_root, capsys, monkeypatch
):
    monkeypatch.setattr(media, "LOOKUP_DEPTH", 3)
    window = [aged(att(11, 0), 5), *[aged(msg(50 + i, 0), 2) for i in range(3)]]
    fake_line.scenario(base_rules(messages_rule(window)))
    for flags in (["--no-download"], []):
        _, out = run_sync(capsys, CHAT, "--name", "G", *flags)
        assert (out["missing_files"]["count"], out["missing_files"]["lost"]) == (0, 1)
        assert out["warnings"] == []
    assert downloads(fake_line) == []


def test_unsent_messages_do_not_count_for_the_lookup_budget(
    fake_line, archive_root, capsys, monkeypatch
):
    monkeypatch.setattr(media, "LOOKUP_DEPTH", 3)
    gone = [{**aged(msg(50 + i, 0), 2), "possibly_unsent_at": "x"} for i in range(5)]
    seed(archive_root, aged(att(11, 0), 5), *gone)
    fake_line.scenario(base_rules(download_rule(11), messages_rule([NEWEST])))
    run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == ["11"]


def test_a_record_goes_when_the_message_is_no_attachment_any_more(fake_line, archive_root, capsys):
    photo = aged(att(11, 0), 1)
    text = {**photo, "content_type": 0, "status": "decrypted", "text": "now a text"}
    fake_line.scenario(base_rules(messages_rule(Seq([photo], [text]))))
    run_sync(capsys, CHAT, "--name", "G", "--no-download")
    folder = archive_dir(archive_root)
    assert state_reasons(folder) == {"11": "no_download"}
    run_sync(capsys, CHAT, "--name", "G", "--no-download")
    assert state_reasons(folder) == {}


def test_an_unsent_attachment_is_neither_promised_nor_asked_for(fake_line, archive_root, capsys):
    old, photo, new = aged(msg(10, 0), 3), aged(att(11, 0), 2), aged(msg(12, 0), 1)
    fake_line.scenario(base_rules(messages_rule(Seq([old, photo, new], [old, new], [old, new]))))
    run_sync(capsys, CHAT, "--name", "G", "--no-download")
    folder = archive_dir(archive_root)
    _, out = run_sync(capsys, CHAT, "--name", "G", "--no-download")
    assert out["warnings"] == [] and out["missing_files"]["count"] == 0
    record = failed_record(folder, 11)
    assert (record["reason"], record["was"]) == ("message_not_found", "no_download")
    run_sync(capsys, CHAT, "--name", "G")
    assert downloads(fake_line) == []


def test_oldest_is_the_first_to_be_lost_and_16_days_is_too_old(fake_line, archive_root, capsys):
    rows = [aged(att(12, 0), 2), aged(att(11, 0), 6), aged(att(10, 0), 16)]
    folder = seed(archive_root, *rows)
    fake_line.scenario(base_rules(messages_rule([NEWEST])))
    _, out = run_sync(capsys, CHAT, "--name", "G", "--no-download")
    assert out["missing_files"]["oldest"] == sync.iso_utc(rows[1]["created_time"])
    run_sync(capsys, CHAT, "--name", "G")
    assert "10" not in downloads(fake_line) and state_reasons(folder)["10"] == "aged_out"


def test_a_message_served_again_is_described_as_pending(fake_line, archive_root, capsys):
    photo = aged(att(11, 0), 2)
    folder = seed(archive_root, photo, failed={"11": {"reason": "message_not_found", "at": "x"}})
    fake_line.scenario(base_rules(messages_rule([photo])))
    _, out = run_sync(capsys, CHAT, "--name", "G", "--no-download")
    assert out["missing_files"]["reasons"] == {"no_download": 1}
    assert failed_record(folder, 11)["was"] == "message_not_found"


def test_a_type_left_out_of_one_run_is_not_called_switched_off(fake_line, archive_root, capsys):
    folder = seed(archive_root, aged(att(11, 0, 2), 2))
    fake_line.scenario(base_rules(messages_rule([NEWEST])))
    run_sync(capsys, CHAT, "--name", "G", "--types", "image")
    md = (folder / "messages.md").read_text(encoding="utf-8")
    assert "[Video] not downloaded yet (this type was left out)" in md

    cfg = config_path()
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[download]\ntypes = ["image"]\n', encoding="utf-8")
    run_sync(capsys, CHAT, "--name", "G")
    md = (folder / "messages.md").read_text(encoding="utf-8")
    assert "[Video] not downloaded (this type is switched off)" in md


@pytest.mark.parametrize(
    ("record", "text"),
    [
        ({"reason": "no_download"}, "not downloaded yet"),
        ({"reason": "queued"}, "not downloaded yet"),
        ({"reason": "stopped"}, "not downloaded yet (an error"),
        ({"reason": "aged_out"}, "not saved in time"),
        ({"reason": "message_not_found"}, "not saved, the message is no longer"),
        ({"reason": "lookup_incomplete", "message": "within the lookup budget"}, "too far back"),
        ({"reason": "lookup_incomplete", "message": SLOW_LOOKUP}, "not downloaded yet"),
        ({"reason": "undecryptable"}, "cannot decrypt"),
    ],
)
def test_failure_texts(record, text):
    assert text in failure_text(record)


def test_how_long_line_keeps_attachments_is_said_per_type():
    assert "files" in media.RETENTION and "photos and videos" in media.RETENTION
    assert media.RETENTION.index("7 days") < media.RETENTION.index("14")
    assert media.RETENTION in failure_text({"reason": "aged_out"})
