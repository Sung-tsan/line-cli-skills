"""--all, archive location warnings, file-name safety, CLI argument handling."""

from __future__ import annotations

from pathlib import Path

import pytest
from linecore import store
from linecore.config import config_path

from .helpers import GID, WHOAMI_OK, resp, rule
from .sync_helpers import (
    ALICE,
    CHAT,
    ME,
    aged,
    att,
    base_rules,
    download_error,
    download_rule,
    downloads,
    messages_rule,
    msg,
    run_sync,
    sync,
)

OTHER = "C" + "E" * 43
BROKEN = "C" + "F" * 43


def chats_listing(*ids):
    return rule(
        ["chats", "--json"],
        stdout=[{"id": cid, "type": 0, "unread_count": 0} for cid in ids],
    )


def test_all_continues_after_a_chat_fails(fake_line, archive_root, capsys):
    fake_line.scenario(
        base_rules(
            chats_listing(CHAT, BROKEN, OTHER),
            messages_rule([msg(1, 0, "in the first chat")], chat=CHAT),
            rule(
                ["messages", BROKEN, "--page", "--json", "--limit", "100"],
                responses=[resp(1, "", "line: LINE request failed: dial tcp: i/o timeout")],
            ),
            messages_rule([msg(2, 1, "in the third chat")], chat=OTHER),
        )
    )
    code, out = run_sync(capsys, "--all")
    assert code == 1  # at least one chat failed, but everything else was synced
    assert out["all"] is True and out["total"] == 3
    assert [c["chat_id"] for c in out["chats"]] == [CHAT, OTHER]
    assert [f["chat_id"] for f in out["failed"]] == [BROKEN]
    assert out["failed"][0]["error"]["kind"] == "network"
    ids = {p.name.rsplit("__", 1)[-1] for p in archive_root.iterdir() if p.is_dir()}
    assert ids == {CHAT, OTHER}

    # chats were processed one after another, in listing order
    asked = [a[1] for a in fake_line.argv_calls() if a[:1] == ["messages"]]
    assert asked == [CHAT, BROKEN, OTHER]


def test_all_succeeds_with_exit_zero(fake_line, archive_root, capsys):
    fake_line.scenario(base_rules(chats_listing(CHAT), messages_rule([msg(1, 0, "hello", ALICE)])))
    code, out = run_sync(capsys, "--all", "--no-download")
    assert code == 0 and out["failed"] == [] and out["chats"][0]["new_messages"] == 1


def test_all_when_listing_chats_fails(fake_line, archive_root, capsys):
    fake_line.scenario(
        base_rules(
            rule(["chats", "--json"], exit=1, stderr="line: no saved LINE session; run line login")
        )
    )
    code, out = run_sync(capsys, "--all")
    assert code == 1 and out["error"]["kind"] == "not_logged_in" and out["chats"] == []


# ------------------------------------------------------------------ archive location


def test_warns_when_archive_is_inside_a_git_repo(fake_line, isolated_env, monkeypatch, capsys):
    repo = isolated_env / "my-project"
    (repo / ".git").mkdir(parents=True)
    root = repo / "notes" / "line"
    monkeypatch.setenv("LINE_SKILL_ARCHIVE", str(root))
    fake_line.scenario(base_rules(messages_rule([msg(1, 0, "x")])))
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert code == 0
    assert any("git repository" in w and "never commit" in w for w in out["warnings"])
    assert (root / f"G__{CHAT}" / "messages.md").is_file()  # still works, just warns


def test_no_git_warning_outside_a_repo(fake_line, archive_root, capsys):
    fake_line.scenario(base_rules(messages_rule([msg(1, 0, "x")])))
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert not any("git" in w for w in out["warnings"])


def test_archive_root_from_config_file(fake_line, isolated_env, capsys):
    cfg = config_path()
    cfg.parent.mkdir(parents=True)
    target = isolated_env / "from-config"
    cfg.write_text(f'archive_root = "{target.as_posix()}"\n', encoding="utf-8")
    fake_line.scenario(base_rules(messages_rule([msg(1, 0, "x")])))
    code, out = run_sync(capsys, CHAT, "--name", "G")
    assert code == 0 and out["archive_dir"].startswith(str(target))


def test_unwritable_archive_root_is_an_error(fake_line, isolated_env, monkeypatch, capsys):
    blocker = isolated_env / "a-file"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("LINE_SKILL_ARCHIVE", str(blocker / "archive"))
    fake_line.scenario(base_rules(messages_rule([msg(1, 0, "x")])))
    code, out = run_sync(capsys, CHAT)
    assert code == 1 and out["error"]["kind"] == "archive_unwritable"


# ------------------------------------------------------------------ names and arguments


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Family", "Family"),
        ('a<b>c:d"e/f\\g|h?i*j', "a_b_c_d_e_f_g_h_i_j"),
        ("CON", "_CON"),
        ("nul.txt", "_nul.txt"),
        ("lpt1", "_lpt1"),
        ("trailing dots...", "trailing dots"),
        ("  spaced   out  ", "spaced out"),
        ("tab\tand\nnewline", "tab and newline"),
        ("", "unnamed"),
        ("???", "unnamed"),
        ("家族 👨‍👩‍👧 グループ", "家族 👨‍👩‍👧 グループ"),
    ],
)
def test_safe_name(raw, expected):
    assert store.safe_name(raw) == expected


def test_safe_name_limits_length_and_keeps_windows_happy():
    long = store.safe_name("x" * 500)
    assert len(long) <= store.NAME_LIMIT
    assert store.safe_name("y" * (store.NAME_LIMIT - 1) + ". ") == "y" * (store.NAME_LIMIT - 1)


def test_folder_name_is_name_first_and_keeps_the_id_intact():
    assert store.folder_name(GID, "Family") == f"Family__{GID}"
    assert store.folder_name(GID, None) == GID
    assert store.folder_name(GID, "???") == GID
    long = store.folder_name(GID, "n" * 200)
    assert long == "n" * store.NAME_LIMIT + f"__{GID}"
    assert store.folder_name(GID, "a:b/c?") == f"a_b_c___{GID}"
    assert store.folder_name(GID, "CON") == f"_CON__{GID}"
    assert store.folder_name(GID, "name. ") == f"name__{GID}"


def test_find_chat_dir_matches_new_old_and_bare_layouts(tmp_path):
    other = "C" + "Z" * 43
    (tmp_path / f"{GID}X__other").mkdir()
    (tmp_path / f"Other__{GID}X").mkdir()
    (tmp_path / "contacts.json").write_text("{}", encoding="utf-8")
    assert store.find_chat_dir(tmp_path, GID) is None
    for name in (f"{GID}__Old Name", f"New Name__{GID}", GID):
        (tmp_path / name).mkdir()
        found = store.find_chat_dir(tmp_path, GID)
        assert found is not None and found.name == name
        (tmp_path / name).rmdir()
    assert store.find_chat_dir(tmp_path, other) is None


def test_folder_label_reads_new_old_and_bare(tmp_path):
    assert store.folder_label(tmp_path / f"New__{GID}", GID) == "New"
    assert store.folder_label(tmp_path / f"{GID}__Old", GID) == "Old"
    assert store.folder_label(tmp_path / GID, GID) is None


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--all", CHAT],
        [CHAT, "--types", "gif"],
        [CHAT, "--max-bytes", "0"],
        ["--all", "--name", "X"],
    ],
)
def test_bad_arguments_exit_2(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        sync.main(argv)
    assert exc.value.code == 2


def test_atomic_state_write_leaves_no_temp_files(tmp_path):
    target = tmp_path / "dir"
    store.write_json(target / "state.json", {"a": 1})
    store.write_json(target / "state.json", {"a": 2})
    assert [p.name for p in target.iterdir()] == ["state.json"]
    assert store.read_json(target / "state.json", None) == {"a": 2}


# ------------------------------------------------------------------ duplicate folder merge


def _seed(folder, records, *, state=None, files=None):
    folder.mkdir(parents=True)
    store.write_jsonl(folder / "messages.jsonl", records)
    if state:
        store.write_json(folder / "state.json", {**store.new_state(GID), **state})
    for name, data in (files or {}).items():
        (folder / "files").mkdir(exist_ok=True)
        (folder / "files" / name).write_bytes(data)


def _rec(mid, text="hi", **extra):
    return {"id": mid, "created_time": 1_760_000_000_000 + int(mid), "text": text, **extra}


def test_merge_old_and_new_layout_duplicates(tmp_path):
    new, old = tmp_path / f"Family__{GID}", tmp_path / f"{GID}__Family"
    broken = _rec("2", "", status="decryption_failed", error="no keys")
    reaction = {"fromUserMid": "u1", "reactionType": {"predefinedReactionType": 3}}
    _seed(
        new,
        [_rec("1"), broken],
        state={"last_sync_at": "2026-10-01T00:00:00Z", "failed_files": {"1": {"reason": "x"}}},
        files={"20251009-100000_1.jpg": b"same"},
    )
    _seed(
        old,
        [_rec("2", "readable", status="decrypted", reactions=[reaction]), _rec("3")],
        state={"last_sync_at": "2026-10-05T00:00:00Z", "failed_files": {"3": {"reason": "y"}}},
        files={"20251009-100000_1.jpg": b"same", "20251009-110000_3.jpg": b"three"},
    )
    kept, warnings = store.merge_chat_dirs(tmp_path, GID)
    assert kept == new and warnings == []
    assert not old.exists()
    records = {r["id"]: r for r in store.read_jsonl(new / "messages.jsonl")[0]}
    assert sorted(records) == ["1", "2", "3"]
    assert records["2"]["text"] == "readable" and records["2"]["reactions"] == [reaction]
    state = store.read_state(new / "state.json", GID)
    assert state["last_sync_at"] == "2026-10-05T00:00:00Z"
    assert state["newest_message_id"] == "3" and set(state["failed_files"]) == {"1", "3"}
    assert sorted(p.name for p in (new / "files").iterdir()) == [
        "20251009-100000_1.jpg",
        "20251009-110000_3.jpg",
    ]
    again, warnings = store.merge_chat_dirs(tmp_path, GID)  # idempotent
    assert again == new and warnings == []
    assert len(store.read_jsonl(new / "messages.jsonl")[0]) == 3


def test_merge_prefers_what_happened_over_not_tried(tmp_path):
    new, old = tmp_path / f"Family__{GID}", tmp_path / f"{GID}__Family"
    ours = {"1": "no_download", "2": "expired", "3": "queued"}
    theirs = {"1": "expired", "2": "no_download", "4": "stopped"}
    for folder, reasons in ((new, ours), (old, theirs)):
        failed = {k: {"reason": v} for k, v in reasons.items()}
        _seed(folder, [_rec(i) for i in "1234"], state={"failed_files": failed})
    store.merge_chat_dirs(tmp_path, GID)
    merged = store.read_state(new / "state.json", GID)["failed_files"]
    assert {k: v["reason"] for k, v in merged.items()} == {
        "1": "expired",
        "2": "expired",
        "3": "queued",
        "4": "stopped",
    }


def test_all_bounds_the_catch_up_over_all_chats(fake_line, archive_root, capsys, monkeypatch):
    monkeypatch.setattr(sync, "CATCH_UP_TOTAL", 3)
    rules = []
    for n, chat in enumerate((CHAT, OTHER)):
        mids = [100 * n + i for i in (1, 2)]
        _seed(archive_root / f"N{n}__{chat}", [aged(att(m, 0), 9 - m % 10) for m in mids])
        rules += [download_rule(m, chat=chat) for m in mids]
        rules.append(messages_rule([aged(msg(900 + n, 0), 0)], chat=chat))
    fake_line.scenario(base_rules(chats_listing(CHAT, OTHER), *rules))
    code, out = run_sync(capsys, "--all")
    assert code == 0 and downloads(fake_line) == ["1", "101", "2"]
    assert [c["missing_files"]["count"] for c in out["chats"]] == [0, 1]
    assert out["chats"][0]["warnings"] == [] and len(out["chats"][1]["warnings"]) == 1
    code, out = run_sync(capsys, "--all")
    assert downloads(fake_line)[3:] == ["102"]
    assert [c["missing_files"]["count"] for c in out["chats"]] == [0, 0]


def test_merge_bare_into_new_keeps_conflicting_files_and_unsent_marks(tmp_path):
    new, bare = tmp_path / f"Family__{GID}", tmp_path / GID
    _seed(new, [_rec("1")], files={"20251009-100000_1.jpg": b"AAAA"})
    _seed(
        bare,
        [_rec("1", possibly_unsent_at="2026-10-02T00:00:00Z")],
        files={"20251009-100000_1.jpg": b"BBBB"},
    )
    kept, warnings = store.merge_chat_dirs(tmp_path, GID)
    assert kept == new and warnings == [] and not bare.exists()
    assert store.read_jsonl(new / "messages.jsonl")[0][0]["possibly_unsent_at"] == (
        "2026-10-02T00:00:00Z"
    )
    files = {p.name: p.read_bytes() for p in (new / "files").iterdir()}
    assert files == {"20251009-100000_1.jpg": b"AAAA", "20251009-100000_1-1.jpg": b"BBBB"}
    assert store.merge_chat_dirs(tmp_path, GID)[1] == []


def test_merge_never_deletes_a_folder_with_leftovers(tmp_path):
    new, old = tmp_path / f"Family__{GID}", tmp_path / f"{GID}__Family"
    _seed(new, [_rec("1")])
    _seed(old, [_rec("2")])
    (old / "notes.txt").write_text("keep me", encoding="utf-8")
    kept, warnings = store.merge_chat_dirs(tmp_path, GID)
    assert kept == new and any("still has content" in w for w in warnings)
    assert (old / "notes.txt").read_text(encoding="utf-8") == "keep me"
    assert len(store.read_jsonl(new / "messages.jsonl")[0]) == 2


def test_sync_merges_duplicates_and_stops_warning(fake_line, archive_root, capsys):
    _seed(archive_root / f"Family__{GID}", [msg(1, 0, "one")])
    _seed(archive_root / f"{GID}__Family", [msg(2, 1, "two")])
    fake_line.scenario(base_rules(messages_rule([msg(1, 0, "one"), msg(2, 1, "two")])))
    code, out = run_sync(capsys, CHAT, "--name", "Family")
    assert code == 0 and out["warnings"] == [] and out["new_messages"] == 0
    assert [p.name for p in archive_root.iterdir() if p.is_dir()] == [f"Family__{GID}"]
    folder = archive_root / f"Family__{GID}"
    assert "**Alice**: two" in (folder / "messages.md").read_text(encoding="utf-8")


# ------------------------------------------------------------------ folder matching is by whole ID


OWN = "C" + "Q" * 43  # an unrelated chat whose NAME is chosen to look like GID


def test_parse_folder_reads_the_three_layouts_and_rejects_the_rest():
    assert store.parse_folder(f"New Name__{GID}") == (GID, "New Name")
    assert store.parse_folder(GID) == (GID, None)
    assert store.parse_folder(f"{GID}__Old Name") == (GID, "Old Name")
    assert store.parse_folder("_line_emoji") is None
    assert store.parse_folder("notes") is None
    assert store.parse_folder(f"{GID}X") is None  # not a whole ID
    assert store.parse_folder(f"X{GID}") is None


def test_a_chat_named_like_another_chats_id_never_matches_that_chat(tmp_path):
    attacker = tmp_path / store.folder_name(OWN, GID)  # "<GID>__<OWN>": name = the victim's ID
    attacker.mkdir()
    (attacker / "messages.jsonl").write_text('{"id":"1"}\n', encoding="utf-8")
    assert store.parse_folder(attacker.name) == (OWN, GID)  # the LAST segment is the chat ID
    assert store.find_chat_dirs(tmp_path, GID) == []
    assert store.find_chat_dir(tmp_path, GID) is None
    assert store.find_chat_dir(tmp_path, OWN) == attacker
    assert store.folder_label(attacker, GID) is None
    assert store.folder_label(attacker, OWN) == GID

    # a name that merely ENDS with the victim's ID is no better
    sneaky = tmp_path / store.folder_name("C" + "R" * 43, f"x__{GID}")
    sneaky.mkdir()
    assert store.find_chat_dirs(tmp_path, GID) == []
    assert store.find_chat_dir(tmp_path, "C" + "R" * 43) == sneaky


def test_merge_never_folds_another_chats_folder_into_the_victim(tmp_path):
    victim = tmp_path / f"Victim__{GID}"
    victim.mkdir()
    (victim / "messages.jsonl").write_text('{"id":"v1","created_time":1}\n', encoding="utf-8")
    attacker = tmp_path / store.folder_name(OWN, GID)
    attacker.mkdir()
    (attacker / "messages.jsonl").write_text('{"id":"a1","created_time":2}\n', encoding="utf-8")

    kept, warnings = store.merge_chat_dirs(tmp_path, GID)
    assert kept == victim and warnings == []
    assert attacker.is_dir() and (attacker / "messages.jsonl").is_file()  # untouched, not deleted
    assert [r["id"] for r in store.read_jsonl(victim / "messages.jsonl")[0]] == ["v1"]
    # and the other way round: syncing the attacker chat leaves the victim alone
    kept, _ = store.merge_chat_dirs(tmp_path, OWN)
    assert kept == attacker and victim.is_dir()


def test_non_standard_ids_only_match_exactly(tmp_path):
    (tmp_path / "Name__abc").mkdir()
    (tmp_path / "abc__Old").mkdir()
    (tmp_path / "xabc").mkdir()
    (tmp_path / "abc").mkdir()
    found = sorted(p.name for p in store.find_chat_dirs(tmp_path, "abc"))
    assert found == ["Name__abc", "abc"]  # no prefix match, no partial-ID match


@pytest.mark.parametrize("listing_fails", [False, True])
def test_all_reports_an_unreadable_config(fake_line, archive_root, capsys, listing_fails):
    """The fallback settings may point at another archive, so the JSON has to say so."""
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not toml [", encoding="utf-8")
    listing = rule(["chats", "--json"], exit=1, stderr="line: boom")
    if not listing_fails:
        listing = chats_listing(CHAT)
    fake_line.scenario(base_rules(listing, messages_rule([msg(1, 0, "hello")])))
    _, out = run_sync(capsys, "--all")
    (warning,) = out["warnings"]
    assert "not valid TOML" in warning


def test_a_failed_whoami_is_asked_again_for_the_next_chat(fake_line, archive_root, capsys):
    whoami = rule(
        ["whoami", "--json"],
        responses=[resp(1, "", "line: dial tcp: i/o timeout"), resp(0, WHOAMI_OK)],
    )
    fake_line.scenario(
        [
            whoami,
            *base_rules(
                chats_listing(CHAT, OTHER),
                messages_rule([msg(1, 0, "mine", ME)], chat=CHAT),
                messages_rule([msg(2, 1, "mine", ME)], chat=OTHER),
            ),
        ]
    )
    code, out = run_sync(capsys, "--all")
    first, second = out["chats"]
    assert code == 0 and any('"Me"' in w and "network" in w for w in first["warnings"])
    assert second["warnings"] == []
    assert "**Me**: mine" in Path(second["messages_md"]).read_text(encoding="utf-8")
    assert sum(a[:1] == ["whoami"] for a in fake_line.argv_calls()) == 2


def test_all_fetches_the_first_to_expire_first_whatever_the_order_of_the_chats(
    fake_line, archive_root, capsys, monkeypatch
):
    monkeypatch.setattr(sync, "CATCH_UP_TOTAL", 2)
    _seed(archive_root / f"A__{CHAT}", [aged(att(i, 0), 2) for i in (1, 2, 3)])
    _seed(archive_root / f"B__{OTHER}", [aged(att(9, 0), 13.9)])
    rules = [download_rule(i) for i in (1, 2, 3)] + [download_rule(9, chat=OTHER)]
    rules += [
        messages_rule([aged(msg(90, 0), 0)]),
        messages_rule([aged(msg(91, 0), 0)], chat=OTHER),
    ]
    fake_line.scenario(base_rules(chats_listing(CHAT, OTHER), *rules))
    _, out = run_sync(capsys, "--all")
    assert downloads(fake_line)[0] == "9" and len(downloads(fake_line)) == 2
    assert [len(c["new_files"]) for c in out["chats"]] == [1, 1]
    assert [c["new_messages"] for c in out["chats"]] == [1, 1]
    for folder in archive_root.iterdir():
        assert store.UNREPORTED not in store.read_state(folder / "state.json", GID)


def test_all_puts_an_expiring_file_before_older_photos_of_another_chat(
    fake_line, archive_root, capsys, monkeypatch
):
    monkeypatch.setattr(sync, "CATCH_UP_TOTAL", 2)
    _seed(archive_root / f"A__{CHAT}", [aged(att(i, 0), 14 - i) for i in (2, 3)])
    _seed(archive_root / f"B__{OTHER}", [aged(att(9, 0, 14, file_name="a.pdf"), 6.5)])
    rules = [download_rule(i) for i in (2, 3)] + [download_rule(9, chat=OTHER)]
    rules += [messages_rule([aged(msg(90 + i, 0), 0)], chat=c) for i, c in enumerate((CHAT, OTHER))]
    fake_line.scenario(base_rules(chats_listing(CHAT, OTHER), *rules))
    run_sync(capsys, "--all")
    assert downloads(fake_line) == ["9", "2"]


def test_the_documented_limits():
    limits = (sync.CATCH_UP_LIMIT, sync.CATCH_UP_SECONDS)
    totals = (sync.CATCH_UP_TOTAL, sync.CATCH_UP_TOTAL_SECONDS)
    assert limits == (20, 60) and totals == (100, 300)


@pytest.mark.parametrize(
    ("per_chat", "total", "expected"), [(25, 1000, [3, 3, 3]), (1000, 45, [5, 0, 0])]
)
def test_the_time_limits_per_chat_and_per_run(
    fake_line, archive_root, capsys, monkeypatch, per_chat, total, expected
):
    now = [0.0]
    monkeypatch.setattr(sync, "_clock", lambda: now[0])
    monkeypatch.setattr(sync, "CATCH_UP_SECONDS", per_chat)
    monkeypatch.setattr(sync, "CATCH_UP_TOTAL_SECONDS", total)
    real = sync.media.download_attachment

    def slow(*args, **kwargs):
        now[0] += 10
        return real(*args, **kwargs)

    monkeypatch.setattr(sync.media, "download_attachment", slow)
    third = "C" + "G" * 43
    rules = []
    for n, chat in enumerate((CHAT, OTHER, third)):
        mids = [100 * n + i for i in range(6)]
        _seed(archive_root / f"N{n}__{chat}", [aged(att(m, 0), 9 - n) for m in mids])
        rules += [download_rule(m, chat=chat) for m in mids]
        rules.append(messages_rule([aged(msg(900 + n, 0), 0)], chat=chat))
    fake_line.scenario(base_rules(chats_listing(CHAT, OTHER, third), *rules))
    _, out = run_sync(capsys, "--all")
    assert [len(c["new_files"]) for c in out["chats"]] == expected


def test_a_disk_error_in_the_catch_up_keeps_the_summaries(
    fake_line, archive_root, capsys, monkeypatch
):
    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(sync.media, "download_attachment", broken)
    rules = [chats_listing(CHAT, OTHER)]
    for n, chat in enumerate((CHAT, OTHER)):
        _seed(archive_root / f"N{n}__{chat}", [aged(att(n + 1, 0), 2)])
        rules.append(messages_rule([aged(msg(90 + n, 0), 0)], chat=chat))
    fake_line.scenario(base_rules(*rules))
    for expected in (1, 0):  # reported once, not again by the next run
        code, out = run_sync(capsys, "--all")
        assert code == 0 and [c["new_messages"] for c in out["chats"]] == [expected] * 2
        for chat in out["chats"]:
            assert any("disk full" in w for w in chat["warnings"])


def test_a_catch_up_that_breaks_keeps_the_summaries(fake_line, archive_root, capsys, monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("a bug")

    monkeypatch.setattr(sync.media, "download_attachment", broken)
    _seed(archive_root / f"A__{CHAT}", [aged(att(1, 0), 2)])
    fake_line.scenario(base_rules(chats_listing(CHAT), messages_rule([aged(msg(90, 0), 0)])))
    for expected in (1, 0):
        code, out = run_sync(capsys, "--all")
        assert code == 0 and out["chats"][0]["new_messages"] == expected
        assert any("a bug" in w for w in out["warnings"])


BUSY = "line: another line command is using the session"
NO_LOGIN = "line: no saved LINE session; run line login"


@pytest.mark.parametrize(("stderr", "later"), [(BUSY, ["2"]), (NO_LOGIN, ["1", "2"])])
def test_an_outage_that_is_over_does_not_cancel_the_catch_up_of_all_chats(
    fake_line, archive_root, capsys, stderr, later
):
    _seed(archive_root / f"B__{OTHER}", [aged(att(9, 0), 13.5)])
    broken = download_error(1, stderr)
    if stderr == NO_LOGIN:  # signed in again meanwhile; a `busy` one waits for the next run
        answers = [resp(1, "", stderr), *download_rule(1)["responses"]]
        broken = rule(prefix=["download", CHAT, "--message", "1"], responses=answers)
    fake_line.scenario(
        base_rules(
            chats_listing(CHAT, OTHER),
            broken,
            download_rule(2),
            download_rule(9, chat=OTHER),
            messages_rule([aged(att(1, 0), 0.2), aged(att(2, 0), 0.1)]),
            messages_rule([aged(msg(91, 0), 0)], chat=OTHER),
        )
    )
    _, out = run_sync(capsys, "--all")
    assert [f["message_id"] for f in out["chats"][1]["new_files"]] == ["9"]
    assert [f["message_id"] for f in out["chats"][0]["new_files"]] == later


def test_every_stopped_chat_names_the_error(fake_line, archive_root, capsys):
    _seed(archive_root / f"A__{CHAT}", [aged(att(1, 0), 9)])
    _seed(archive_root / f"B__{OTHER}", [aged(att(9, 0), 5)])
    fake_line.scenario(
        base_rules(
            chats_listing(CHAT, OTHER),
            download_error(1, NO_LOGIN),
            messages_rule([aged(msg(90, 0), 0)]),
            messages_rule([aged(msg(91, 0), 0)], chat=OTHER),
        )
    )
    _, out = run_sync(capsys, "--all")
    assert downloads(fake_line) == ["1"]
    for chat in out["chats"]:
        assert chat["missing_files"]["reasons"] == {"stopped": 1}
        (error, left) = chat["warnings"]
        assert "not_logged_in" in error and "error named in these warnings" in left
