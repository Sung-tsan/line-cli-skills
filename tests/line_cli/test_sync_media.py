"""Attachment downloads: names, magic bytes, failures, filters."""

from __future__ import annotations

import json

import pytest
from linecore import media, store
from linecore.config import config_path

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
    assert "1 attachment(s)" in warning and "14 days" in warning and "--no-download" in warning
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
    folder = seed(archive_root, aged(att(11, 0), 14), aged(att(12, 0), 4))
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
