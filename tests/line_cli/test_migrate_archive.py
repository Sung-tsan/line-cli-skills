"""migrate_archive.py: evidence, dry run, apply, merge, crash recovery, rollback."""

from __future__ import annotations

import json
import os
import stat

import pytest
from linecore import store
from linecore.config import config_path

from .helpers import IS_WINDOWS, load_script, resp, rule
from .sync_helpers import (
    ALICE,
    aged,
    at,
    att,
    base_rules,
    download_error,
    download_rule,
    downloads,
    messages_rule,
    msg,
    page,
    page_args,
    read_jsonl,
    run_sync,
)

migrate = load_script("migrate_archive")

OLD, OLD2 = "c" + "0" * 32, "c" + "9" * 32
NEW, NEW2 = "C" + "N" * 43, "C" + "M" * 43
OLD_ME, NEW_ME = "u" + "e" * 32, "U" + "E" * 43
NEW_ALICE = "U" + "L" * 43
WATCH_FREE = {"checks": [{"id": "watch", "status": "pass", "details": {"lock": "free"}}]}
DAY = 24 * 60


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(migrate, "_sleep", lambda _s: None)
    monkeypatch.setattr(migrate.runner, "_sleep", lambda _s: None)


@pytest.fixture
def root(archive_root):
    archive_root.mkdir()
    return archive_root


def make_folder(root, name="Family", chat_id=OLD, records=(), folder=None, **state):
    path = root / (folder or f"{name}__{chat_id}")
    path.mkdir()
    store.write_jsonl(path / "messages.jsonl", records)
    full = {"schema": 1, "chat_id": chat_id, "name": name, "self_mid": OLD_ME, "gaps": []}
    full["failed_files"] = {}
    store.write_json(path / "state.json", {**full, **state})
    return path


def served(*items):
    """The same messages as LINE serves them on the new channel: other sender IDs."""
    return [{**m, "from": NEW_ALICE, "to": NEW} for m in items]


def search_rules(name="Family", chats=((NEW, "Family"),), contacts=()):
    return [
        rule(
            ["chats", "--search", name, "--json"], stdout=[{"id": i, "name": n} for i, n in chats]
        ),
        rule(
            ["contacts", "--search", name, "--json"],
            stdout=[{"mid": i, "displayName": n} for i, n in contacts],
        ),
    ]


def line_rules(*extra, live=(NEW, NEW2), window=(), doctor=WATCH_FREE):
    """`extra` rules win. `window`: the history LINE serves for NEW (exhausted when short)."""
    return [
        *extra,
        rule(["doctor", "--offline", "--json"], stdout=doctor),
        rule(["whoami", "--json"], stdout={"mid": NEW_ME, "displayName": "Tim"}),
        rule(["chats", "--json"], stdout=[{"id": i} for i in live]),
        *search_rules(),
        messages_rule(list(window), chat=NEW),
    ]


def run(capsys, *argv):
    code = migrate.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def apply(capsys, plan, *argv):
    return run(capsys, "--yes", "--plan", plan, *argv)


def snapshot(root):
    """Every file of the archive outside the migration folder, with its bytes."""
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.relative_to(root).parts[0] != "_id_migration"
    }


def ids(folder):
    return {r["id"] for r in read_jsonl(folder / "messages.jsonl")}


def state_of(folder):
    return json.loads((folder / "state.json").read_text(encoding="utf-8"))


HISTORY = [msg(1, 0, "one"), msg(2, 1, "two"), msg(3, 2, "three", OLD_ME)]


# ---------------------------------------------------------------- proven


def test_missing_files_are_fetched_under_the_new_id(fake_line, root, capsys):
    photo, newest = aged(att(5, 0), 3), aged(msg(6, 0, "newest"), 0)
    pending = {"5": {"reason": "no_download", "at": "x"}}
    make_folder(root, records=[*HISTORY, photo, newest], failed_files=pending)
    window = served(newest)
    fake_line.scenario(line_rules(download_rule(5, chat=NEW), window=window))
    plan = run(capsys)[1]["plan"]
    assert apply(capsys, plan)[0] == 0
    folder = root / f"Family__{NEW}"
    assert state_of(folder)["failed_files"] == pending and downloads(fake_line) == []

    fake_line.scenario(base_rules(*line_rules(download_rule(5, chat=NEW), window=window)))
    _, out = run_sync(capsys, NEW)
    assert [f["message_id"] for f in out["new_files"]] == ["5"]
    assert state_of(folder)["failed_files"] == {}


def test_proven_folder_is_planned_then_applied(fake_line, root, capsys):
    gaps = [{"after_id": "1", "before_id": "2", "detected_at": "x"}]
    make_folder(root, records=HISTORY, gaps=gaps, custom="kept")
    fake_line.scenario(line_rules(window=served(*HISTORY[1:], msg(4, 9, "new"))))
    before = snapshot(root)

    code, out = run(capsys)
    assert code == 0 and out["migrated"] is False
    (row,) = out["ready"]
    assert (row["old_id"], row["new_id"], row["action"]) == (OLD, NEW, "rename")
    assert row["evidence"] == "proven" and row["probe"]["overlap"] == 2
    assert snapshot(root) == before  # the dry run touches no chat folder

    code, out = apply(capsys, out["plan"])
    assert code == 0 and out["migrated"] is True and out["sync_next"] == [NEW]
    folder = root / f"Family__{NEW}"
    assert not (root / f"Family__{OLD}").exists()
    assert (folder / "messages.jsonl").read_bytes() == before[f"Family__{OLD}/messages.jsonl"]
    state = state_of(folder)
    assert state["chat_id"] == NEW and state["custom"] == "kept" and state["gaps"] == gaps
    assert state["self_mid"] == NEW_ME and state["former_self_mids"] == [OLD_ME]
    assert state["id_migrations"][0]["evidence"] == "proven"

    result = out["results"][0]
    backup = json.loads((migrate.Path(result["backup"]) / "source" / "state.json").read_text())
    assert backup["chat_id"] == OLD
    (mapped,) = json.loads((root / "_id_migration" / "id_map.json").read_text())["chats"]
    assert (mapped["old_id"], mapped["new_id"], mapped["evidence"]) == (OLD, NEW, "proven")
    journal = json.loads((root / "_id_migration" / f"run-{out['plan']}.json").read_text())
    assert journal["rows"][OLD]["evidence"] == "proven"


def test_rerun_after_success_is_a_no_op(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    apply(capsys, plan)
    files = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    calls = len(fake_line.calls())

    code, out = apply(capsys, plan)
    assert code == 0 and out["migrated"] is True
    assert out["results"][0]["status"] == "already_done"
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == files
    assert len(fake_line.calls()) == calls

    code, out = run(capsys)  # and a new dry run finds nothing to do
    assert code == 0 and out["current"] == 1 and out["plan"] is None


def test_every_line_call_is_read_only(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    apply(capsys, run(capsys)[1]["plan"])
    calls = fake_line.raw_argv_calls()
    assert calls and all(c[0] == "--read-only" for c in calls)
    assert {c[1] for c in calls} == {"doctor", "whoami", "chats", "contacts", "messages"}


def test_migrate_then_sync_continues_the_same_folder(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    window = served(*HISTORY, msg(4, 9, "new"))
    fake_line.scenario(line_rules(window=window))
    apply(capsys, run(capsys)[1]["plan"])
    fake_line.scenario(base_rules(*line_rules(window=window)))
    code, out = run_sync(capsys, NEW)
    assert code == 0 and out["new_messages"] == 1
    assert out["archive_dir"] == str(root / f"Family__{NEW}")
    assert ids(root / f"Family__{NEW}") == {"1", "2", "3", "4"}


# ---------------------------------------------------------------- name only


def test_name_only_needs_the_flag_on_both_runs(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=[]))
    before = snapshot(root)

    code, out = run(capsys)
    assert code == 3 and out["plan"] is None and out["ready"] == []
    (row,) = out["name_only"]
    assert row["evidence"] == "name_only" and row["reason"] == "no_history_served"

    code, out = run(capsys, "--accept-name-only")
    plan = out["plan"]
    assert code == 0 and out["ready"][0]["evidence"] == "name_only"

    code, out = apply(capsys, plan)  # the flag is missing on the second run
    assert code == 3 and out["error"]["kind"] == "plan_changed"
    assert snapshot(root) == before

    code, out = apply(capsys, plan, "--accept-name-only")
    assert code == 0 and out["results"][0]["evidence"] == "name_only"
    assert state_of(root / f"Family__{NEW}")["id_migrations"][0]["evidence"] == "name_only"
    chats = json.loads((root / "_id_migration" / "id_map.json").read_text())["chats"]
    assert chats[0]["evidence"] == "name_only"


def test_the_flag_cannot_be_added_to_a_plan_made_without_it(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    assert apply(capsys, plan, "--accept-name-only")[0] == 3
    assert (root / f"Family__{OLD}").is_dir()


def test_unknown_history_is_reported_persisted_and_rendered(fake_line, root, capsys):
    """LINE serves only newer messages: sync would call this gap_possible=false."""
    make_folder(root, records=HISTORY, last_sync_at=migrate.iso_utc(at(60)))
    window = served(msg(50, 20 * DAY, "much later"))
    fake_line.scenario(line_rules(window=window))
    unknown = {"from": migrate.iso_utc(at(60)), "to": migrate.iso_utc(at(20 * DAY))}

    row = run(capsys)[1]["name_only"][0]
    assert row["reason"] == "served_history_starts_after_archive"
    assert row["unknown_history"] == unknown

    plan = run(capsys, "--accept-name-only")[1]["plan"]
    code, out = apply(capsys, plan, "--accept-name-only")
    assert code == 0 and out["results"][0]["unknown_history"] == unknown
    folder = root / f"Family__{NEW}"
    (gap,) = state_of(folder)["gaps"]
    assert (gap["after_id"], gap["before_id"]) == ("3", "50")
    assert {k: gap[k] for k in unknown} == unknown

    fake_line.scenario(base_rules(*line_rules(window=window)))
    code, out = run_sync(capsys, NEW)
    assert code == 0 and out["gap_possible"] is False
    assert (folder / "messages.md").read_text(encoding="utf-8").count("Possible gap") == 1
    assert len(state_of(folder)["gaps"]) == 1


def test_unknown_history_without_any_served_message_has_an_open_end(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=[]))
    plan = run(capsys, "--accept-name-only")[1]["plan"]
    out = apply(capsys, plan, "--accept-name-only")[1]
    unknown = {"from": migrate.iso_utc(at(2)), "to": None}
    assert out["results"][0]["unknown_history"] == unknown
    folder = root / f"Family__{NEW}"
    assert state_of(folder)["gaps"][0]["before_id"] is None
    # a later sync and its render accept such a gap
    fake_line.scenario(base_rules(*line_rules(window=served(msg(9, 99, "hi")))))
    code, out = run_sync(capsys, NEW)
    assert code == 0 and out["gap_possible"] is False
    assert len(state_of(folder)["gaps"]) == 1
    # as documented: without a message after it, the hole is never shown in messages.md
    assert "Possible gap" not in (folder / "messages.md").read_text(encoding="utf-8")


def test_name_only_is_looked_up_again_before_applying(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=[]))
    plan = run(capsys, "--accept-name-only")[1]["plan"]
    twins = search_rules(chats=[(NEW, "Family"), (NEW2, "Family")])
    fake_line.scenario(line_rules(*twins, window=[]))
    code, out = apply(capsys, plan, "--accept-name-only")
    assert code == 3 and out["results"][0]["status"] == "unproven"
    assert (root / f"Family__{OLD}").is_dir()


# ---------------------------------------------------------------- contradictions


@pytest.mark.parametrize(
    "window",
    [
        served(msg(3, 77, "three")),  # same ID, another time
        served(msg(2, 1, "two"), msg(3, 2, "something else")),  # one match, one other text
        served(msg(70, 1, "x"), msg(71, 90, "y")),  # same period, nothing shared
    ],
    ids=["time", "text", "period"],
)
def test_contradiction_is_never_applied(fake_line, root, capsys, window):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=window))
    for flags in ([], ["--accept-name-only"], ["--accept-name-only", "--map", f"{OLD}={NEW}"]):
        code, out = run(capsys, *flags)
        assert code == 3 and out["plan"] is None
        assert out["needs_user"][0]["status"] == "contradiction"


def test_contradiction_appearing_after_the_dry_run_stops_the_row(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    before = snapshot(root)
    fake_line.scenario(line_rules(window=served(msg(3, 77))))
    code, out = apply(capsys, plan)
    assert code == 3 and out["results"][0]["status"] == "unproven"
    assert snapshot(root) == before


def test_history_that_cannot_be_read_at_apply_is_a_failure(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    before = snapshot(root)
    fake_line.scenario(line_rules(rule(page_args(NEW), exit=1, stderr="line: boom")))
    code, out = apply(capsys, plan)
    assert code == 1 and out["results"][0]["status"] == "failed"
    assert snapshot(root) == before


def test_undecryptable_copy_and_new_sender_are_no_contradiction():
    old = msg(1, 0, "one")
    assert not migrate.contradicts(old, {**old, "from": NEW_ALICE, "status": "plaintext"})
    assert not migrate.contradicts(old, {**old, "text": "", "status": "decryption_failed"})
    assert migrate.contradicts(old, {**old, "text": "two"})


def test_an_unsent_newest_message_does_not_hide_the_overlap(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY[:2])))
    assert run(capsys)[1]["ready"][0]["evidence"] == "proven"


def test_unfinished_reading_is_neither_proof_nor_name_only(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    first = rule(page_args(NEW), stdout=page(served(msg(9, 99)), NEW, exhausted=False))
    fake_line.scenario(line_rules(first))
    code, out = run(capsys, "--max-pages", "1", "--accept-name-only")
    assert code == 3 and out["needs_user"][0]["status"] == "not_reached"
    code, out = run(capsys, "--accept-name-only")  # the older page fails
    assert code == 1 and out["failed"][0]["status"] == "read_failed" and out["plan"] is None


def test_apply_reads_as_many_pages_as_the_dry_run(fake_line, root, capsys, monkeypatch):
    """The printed command has no --max-pages, so the plan has to carry it."""
    monkeypatch.setattr(migrate, "DEFAULT_MAX_PAGES", 1)
    make_folder(root, records=HISTORY)
    pages = [
        rule(page_args(NEW), stdout=page(served(msg(9, 99)), NEW, exhausted=False)),
        messages_rule(served(*HISTORY), chat=NEW, cursor="cursor:9"),
    ]
    fake_line.scenario(line_rules(*pages))
    assert run(capsys)[1]["needs_user"][0]["status"] == "not_reached"
    code, out = run(capsys, "--max-pages", "2")
    assert code == 0
    code, out = apply(capsys, out["plan"])
    assert code == 0 and out["results"][0]["status"] == "migrated"


# ---------------------------------------------------------------- names


def test_incomplete_lookup_needs_the_user(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    broken = rule(["contacts", "--search", "Family", "--json"], exit=1, stderr="line: boom")
    fake_line.scenario(line_rules(broken, window=served(*HISTORY)))
    code, out = run(capsys, "--accept-name-only")
    assert code == 3 and out["plan"] is None
    assert out["needs_user"][0]["status"] == "incomplete"
    assert not (root / "_id_migration").exists()


def test_ambiguous_name_can_be_mapped_but_still_needs_proof(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    twins = search_rules(chats=[(NEW, "Family"), (NEW2, "Family")])
    fake_line.scenario(line_rules(*twins, window=served(*HISTORY)))
    code, out = run(capsys, "--accept-name-only")
    assert code == 3 and out["needs_user"][0]["status"] == "ambiguous"
    code, out = run(capsys, "--map", f"{OLD}={NEW}")
    assert code == 0 and out["ready"][0]["matched_by"] == "map"
    assert apply(capsys, out["plan"])[0] == 0

    make_folder(root, chat_id=OLD2, records=[msg(80, -9, "old")])
    fake_line.scenario([messages_rule([], chat=NEW2), *line_rules(*twins)])
    code, out = run(capsys, "--accept-name-only", "--map", f"{OLD2}={NEW2}")
    assert code == 3 and out["plan"] is None
    assert out["needs_user"][0]["status"] == "unproven_map"


def test_lookup_failure_is_a_failure_not_a_missing_chat(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    broken = [
        rule(prefix=["chats", "--search"], exit=1, stderr="line: boom"),
        rule(prefix=["contacts", "--search"], exit=1, stderr="line: boom"),
    ]
    fake_line.scenario(line_rules(*broken))
    code, out = run(capsys)
    assert code == 1 and out["failed"][0]["status"] == "lookup_error"


def test_left_chats_are_listed_with_exit_0(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(*search_rules(chats=[])))
    code, out = run(capsys)
    assert code == 0 and out["plan"] is None
    assert [r["folder"] for r in out["not_found"]] == [f"Family__{OLD}"]


def test_another_chat_type_and_shared_targets_are_blocked(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    direct = search_rules(chats=[(NEW_ALICE, "Family")])
    fake_line.scenario(line_rules(*direct))
    assert run(capsys)[1]["needs_user"][0]["status"] == "type_mismatch"
    make_folder(root, chat_id=OLD2, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    code, out = run(capsys)
    assert code == 3 and {r["status"] for r in out["needs_user"]} == {"duplicate_target"}


def test_map_settles_two_folders_with_the_same_name(fake_line, root, capsys):
    mapped = make_folder(root, records=HISTORY)
    other = make_folder(root, chat_id=OLD2, records=[msg(80, -9 * DAY, "another family")])
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    assert len(run(capsys)[1]["needs_user"]) == 2
    code, out = run(capsys, "--map", f"{OLD}={NEW}")
    assert code == 3 and [r["folder"] for r in out["ready"]] == [mapped.name]
    (row,) = out["needs_user"]
    assert (row["folder"], row["status"]) == (other.name, "duplicate_target")
    assert "--map" in row["message"]
    code, out = apply(capsys, out["plan"])
    assert code == 0 and ids(root / f"Family__{NEW}") == {"1", "2", "3"} and other.is_dir()


def test_second_archive_of_the_same_name_is_not_merged_by_name(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    apply(capsys, run(capsys)[1]["plan"])
    make_folder(root, chat_id=OLD2, records=[msg(80, -9 * DAY, "another family")])
    code, out = run(capsys, "--accept-name-only")
    assert code == 3 and out["needs_user"][0]["status"] == "target_taken"


def test_folder_with_a_leading_underscore_is_reported(fake_line, root, capsys):
    make_folder(root, name="?Trip", folder=f"_Trip__{OLD}", records=HISTORY)
    (root / "_line_emoji").mkdir()
    (root / "_notes").mkdir()
    trip = search_rules("?Trip", chats=[(NEW, "?Trip")])
    fake_line.scenario(line_rules(*trip, window=served(*HISTORY)))
    code, out = run(capsys)
    assert code == 0 and out["ready"][0]["folder"] == f"_Trip__{OLD}"
    assert out["ready"][0]["new_folder"] == f"_Trip__{NEW}"
    assert out["unrecognized"] == ["_notes"]


def test_replaced_characters_in_a_folder_name_are_not_a_left_chat(fake_line, root, capsys):
    make_folder(root, name=None, folder=f"_Trip__{OLD}", records=HISTORY)
    fake_line.scenario(line_rules(*search_rules("_Trip", chats=[])))
    code, out = run(capsys)
    assert code == 3 and out["needs_user"][0]["status"] == "no_name"


@pytest.mark.parametrize("label", ["A_B", "x" * store.NAME_LIMIT])
def test_a_name_known_only_from_the_folder_is_never_name_only(fake_line, root, capsys, label):
    """The archive of "A/B" is in "A_B__<old>"; another live chat is really called "A_B"."""
    folder = make_folder(root, name=label, records=HISTORY)
    (folder / "state.json").write_text("{damaged")
    names = search_rules(label, chats=[(NEW, label)])
    fake_line.scenario(line_rules(*names, window=[]))
    code, out = run(capsys, "--accept-name-only")
    assert code == 3 and out["plan"] is None
    assert out["needs_user"][0]["status"] == "no_name"
    fake_line.scenario(line_rules(*names, window=served(*HISTORY)))  # a shared message is enough
    assert run(capsys)[1]["ready"][0]["evidence"] == "proven"


def test_a_plain_folder_name_is_name_only_with_a_warning(fake_line, root, capsys):
    folder = make_folder(root, records=HISTORY)
    (folder / "state.json").unlink()
    fake_line.scenario(line_rules(window=[]))
    (row,) = run(capsys)[1]["name_only"]
    assert row["name_from"] == "folder" and "folder name" in row["warnings"][-1]


# ---------------------------------------------------------------- refusals


def test_changed_archive_refuses_the_plan(fake_line, root, capsys):
    folder = make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    store.append_jsonl(folder / "messages.jsonl", [msg(4, 5)])
    before = snapshot(root)
    code, out = apply(capsys, plan)
    assert code == 3 and out["error"]["kind"] == "plan_changed"
    assert out["results"][0]["status"] == "changed_since_plan"
    assert snapshot(root) == before


def test_edited_or_missing_plan_is_refused(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    path = root / "_id_migration" / f"plan-{plan}.json"
    path.write_text(path.read_text().replace(NEW, NEW2))
    assert apply(capsys, plan)[0] == 3
    code, out = apply(capsys, "0" * 12)
    assert code == 3 and out["error"]["kind"] == "plan_not_found"
    assert (root / f"Family__{OLD}").is_dir()


@pytest.mark.parametrize("argv", [["--yes"], ["--plan", "0" * 12], ["--map", "x"]])
def test_usage_errors(fake_line, root, capsys, argv):
    code, out = run(capsys, *argv)
    assert code == 2 and out["error"]["kind"] == "usage" and fake_line.calls() == []


def test_unreadable_archive_root_is_an_error(fake_line, archive_root, capsys):
    fake_line.scenario(line_rules())
    code, out = run(capsys)  # missing
    assert code == 1 and out["error"]["kind"] == "archive_unreadable"
    archive_root.write_text("not a folder")
    code, out = run(capsys)
    assert code == 1 and out["error"]["kind"] == "archive_unreadable"


def test_broken_config_refuses_to_run(fake_line, root, capsys, isolated_env):
    config = migrate.load_config_safe()[0].config_path
    config.parent.mkdir(parents=True)
    config.write_text("archive_root = [")
    code, out = run(capsys)
    assert code == 2 and out["error"]["kind"] == "config_invalid"


@pytest.mark.parametrize(
    ("lock", "kind"), [("held", "watcher_running"), ("unknown", "watcher_unknown")]
)
def test_running_watch_blocks_both_runs(fake_line, root, capsys, lock, kind):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    before = snapshot(root)
    doctor = {"checks": [{"id": "watch", "status": "pass", "details": {"lock": lock}}]}
    fake_line.scenario(line_rules(window=served(*HISTORY), doctor=doctor))
    for argv in ([], ["--yes", "--plan", plan]):
        code, out = run(capsys, *argv)
        assert code == 3 and out["error"]["kind"] == kind
    assert snapshot(root) == before


def test_failing_or_empty_chat_list_is_an_error(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(rule(["chats", "--json"], exit=1, stderr="line: boom")))
    assert run(capsys)[0] == 1
    fake_line.scenario(line_rules(live=()))
    code, out = run(capsys)
    assert code == 1 and out["error"]["kind"] == "empty_listing"


def test_another_account_is_refused(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    other = rule(["whoami", "--json"], stdout={"mid": "U" + "Z" * 43})
    fake_line.scenario(line_rules(other, window=served(*HISTORY)))
    code, out = apply(capsys, plan)
    assert code == 3 and out["error"]["kind"] == "account_changed"
    assert (root / f"Family__{OLD}").is_dir()


# ---------------------------------------------------------------- merge


def merge_setup(root):
    """A sync already made a folder for the new ID: message 3 is in both."""
    old = make_folder(root, records=HISTORY)
    (old / "files" / "a.jpg.digest").mkdir(parents=True)
    (old / "files" / "a.jpg").write_bytes(b"old photo")
    (old / "files" / "a.jpg.digest" / "digest.md").write_text("digest")
    new = make_folder(
        root, chat_id=NEW, records=served(HISTORY[2], msg(4, 5, "four")), self_mid=NEW_ME
    )
    (new / "files").mkdir()
    (new / "files" / "b.jpg").write_bytes(b"new photo")
    return old, new


WINDOW = served(HISTORY[2], msg(4, 5, "four"))


def test_merge_keeps_every_message_and_file(fake_line, root, capsys):
    old, new = merge_setup(root)
    expected = ids(old) | ids(new)
    fake_line.scenario(line_rules(window=WINDOW))
    code, out = run(capsys)
    assert code == 0 and out["ready"][0]["action"] == "merge"
    code, out = apply(capsys, out["plan"])
    assert code == 0 and not old.exists()
    assert ids(new) == expected == {"1", "2", "3", "4"}
    files = {str(p.relative_to(new)) for p in (new / "files").rglob("*") if p.is_file()}
    assert {migrate.Path(f).name for f in files} == {"a.jpg", "b.jpg", "digest.md"}
    state = state_of(new)
    assert (state["chat_id"], state["self_mid"]) == (NEW, NEW_ME)
    assert state["former_self_mids"] == [OLD_ME] and state["gaps"] == []
    backup = migrate.Path(out["results"][0]["backup"])
    assert ids(backup / "source") | ids(backup / "target") == expected
    assert [p.name for p in migrate.list_dirs(root)] == [new.name]


def test_merge_without_a_shared_message_records_the_hole(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    new = make_folder(root, chat_id=NEW, records=served(msg(9, 99, "nine")), self_mid=NEW_ME)
    window = served(HISTORY[2], msg(5, 50, "five"), msg(9, 99, "nine"))
    fake_line.scenario(line_rules(window=window))  # LINE still has what the folders lack
    out = apply(capsys, run(capsys)[1]["plan"])[1]
    assert out["results"][0]["needs_backfill"] is True
    assert out["results"][0]["evidence"] == "proven"
    (gap,) = state_of(new)["gaps"]
    assert (gap["after_id"], gap["before_id"]) == ("3", "9")


def test_crash_after_the_move_then_a_sync_then_resume(fake_line, root, capsys, monkeypatch):
    """H3: the backup must never replace a folder that has received newer messages."""
    old, new = merge_setup(root)
    fake_line.scenario(line_rules(window=WINDOW))
    plan = run(capsys)[1]["plan"]

    def crash(*_args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(migrate.store, "merge_chat_dirs", crash)
        with pytest.raises(KeyboardInterrupt):
            migrate.main(["--yes", "--plan", plan])
    capsys.readouterr()
    assert not old.exists() and len(migrate.chat_dirs(root, NEW)) == 2

    code, out = run(capsys)  # a new dry run points at the interrupted run
    assert code == 3 and out["unfinished_plans"] == [plan]

    window = [*WINDOW, *served(msg(5, 6, "arrived after the crash"))]
    fake_line.scenario(base_rules(*line_rules(window=window)))
    assert run_sync(capsys, NEW)[0] == 0
    everything = {"1", "2", "3", "4", "5"}
    assert ids(new) == everything

    code, out = apply(capsys, plan)
    assert code == 0 and out["results"][0]["status"] == "migrated"
    assert ids(new) == everything
    assert state_of(new)["former_self_mids"] == [OLD_ME]
    assert run(capsys)[1]["unfinished_plans"] == []


def crash_in_merge(root, capsys, monkeypatch, plan):
    def crash(*_args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(migrate.store, "merge_chat_dirs", crash)
        with pytest.raises(KeyboardInterrupt):
            migrate.main(["--yes", "--plan", plan])
    capsys.readouterr()


@pytest.mark.parametrize("still_full", [False, True], ids=["rolled_back", "rollback_failed"])
def test_rollback_after_crash_and_sync_keeps_newer_state(
    fake_line, root, capsys, monkeypatch, still_full
):
    """M3: a rollback must not put old state keys over what a sync wrote after the crash."""
    old, new = merge_setup(root)
    known = {"after_id": "3", "before_id": "4", "detected_at": "x"}
    store.write_json(new / "state.json", {**state_of(new), "gaps": [known], "custom": "kept"})
    own = {"after_id": "1", "before_id": "2", "detected_at": "y"}
    store.write_json(old / "state.json", {**state_of(old), "gaps": [own]})
    old_state = state_of(old)
    fake_line.scenario(line_rules(window=WINDOW))
    plan = run(capsys)[1]["plan"]
    crash_in_merge(root, capsys, monkeypatch, plan)

    newest = served(att(9, 99))
    pages = rule(page_args(NEW), stdout=page(newest, NEW, exhausted=False))
    broken = download_error(9, "line: boom", chat=NEW)
    fake_line.scenario(base_rules(*line_rules(pages, broken)))
    code, out = run_sync(capsys, NEW, "--max-pages", "1")
    assert out["gap_possible"] is True
    synced = state_of(new)
    assert "9" in synced["failed_files"]

    def no_space(*_args):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        if still_full:
            patch.setattr(migrate.store, "write_json", no_space)
        else:
            patch.setattr(migrate, "write_state", no_space)
        code, out = apply(capsys, plan)
    assert code == 1
    if still_full:  # nothing live may show the old state; the next run repairs it
        assert out["results"][0]["status"] == "rollback_failed" and not new.exists()
        with monkeypatch.context() as patch:
            patch.setattr(migrate, "write_state", no_space)
            code, out = apply(capsys, plan)
    assert out["results"][0]["status"] == "rolled_back"
    assert ids(old) == {"1", "2", "3"} and ids(new) == {"3", "4", "9"}
    state = state_of(new)
    assert [(g["after_id"], g["before_id"]) for g in state["gaps"]] == [("3", "4"), ("4", "9")]
    for key in ("failed_files", "last_sync_at", "newest_message_id", "self_mid"):
        assert state[key] == synced[key]
    assert state["custom"] == "kept" and state_of(old) == old_state

    fake_line.scenario(line_rules(window=[*WINDOW, *newest]))
    assert apply(capsys, plan)[0] == 0
    assert ids(new) == {"1", "2", "3", "4", "9"}
    pairs = {(g["after_id"], g["before_id"]) for g in state_of(new)["gaps"]}
    assert pairs == {("1", "2"), ("3", "4"), ("4", "9")}


@pytest.mark.parametrize("damage", ["gone", "no_ids", "no_backup"])
def test_resume_without_the_list_of_ids_is_not_a_success(
    fake_line, root, capsys, monkeypatch, damage
):
    old, new = merge_setup(root)
    fake_line.scenario(line_rules(window=WINDOW))
    plan = run(capsys)[1]["plan"]
    crash_in_merge(root, capsys, monkeypatch, plan)
    (temp,) = [p for p in migrate.chat_dirs(root, NEW) if p != new]
    migrate.shutil.rmtree(temp)  # messages 1 and 2 are gone
    (id_list,) = (root / "_id_migration").glob("backup-*/*/message_ids.json")
    if damage == "gone":
        id_list.unlink()
    elif damage == "no_ids":
        id_list.write_text("{}")
    else:
        migrate.shutil.rmtree(id_list.parents[1])
    before = snapshot(root)
    code, out = apply(capsys, plan)
    assert code == 1 and out["migrated"] is False
    assert out["results"][0]["status"] == "rollback_failed"
    assert "message_ids.json" in out["results"][0]["error"]["message"]
    assert snapshot(root) == before  # nothing was moved without a usable backup


def test_crash_after_a_rename_then_a_sync_then_resume(fake_line, root, capsys, monkeypatch):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]

    def crash(*_args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "write_state", crash)
        with pytest.raises(KeyboardInterrupt):
            migrate.main(["--yes", "--plan", plan])
    capsys.readouterr()
    folder = root / f"Family__{NEW}"
    assert state_of(folder)["chat_id"] == OLD

    window = served(*HISTORY, msg(5, 6, "later"))
    fake_line.scenario(base_rules(*line_rules(window=window)))
    run_sync(capsys, NEW)
    code, out = apply(capsys, plan)
    assert code == 0 and out["results"][0]["status"] == "migrated"
    assert ids(folder) == {"1", "2", "3", "5"} and state_of(folder)["chat_id"] == NEW


# ---------------------------------------------------------------- rollback


def test_failed_state_write_rolls_a_rename_back(fake_line, root, capsys, monkeypatch):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    before = snapshot(root)
    with monkeypatch.context() as patch:

        def no_space(*_args):
            raise OSError(28, "No space left on device")

        patch.setattr(migrate.store, "write_json", no_space)
        code, out = apply(capsys, plan)
    assert code == 1 and out["results"][0]["status"] == "rolled_back"
    assert snapshot(root) == before
    assert apply(capsys, plan)[0] == 0  # the same plan works once the disk is fine
    assert (root / f"Family__{NEW}").is_dir()


def test_failed_merge_restores_both_folders_and_keeps_newer_messages(
    fake_line, root, capsys, monkeypatch
):
    old, new = merge_setup(root)
    fake_line.scenario(line_rules(window=WINDOW))
    plan = run(capsys)[1]["plan"]
    before = snapshot(root)

    def lossy(_root, _chat_id):  # drops messages, while a newer one arrives
        temp = next(p for p in migrate.chat_dirs(root, NEW) if "__migrating-" in p.name)
        migrate.shutil.rmtree(temp)
        store.append_jsonl(new / "messages.jsonl", served(msg(6, 7, "newer")))
        return new, []

    with monkeypatch.context() as patch:
        patch.setattr(migrate.store, "merge_chat_dirs", lossy)
        code, out = apply(capsys, plan)
    assert code == 1 and out["results"][0]["status"] == "rolled_back"
    assert ids(old) == {"1", "2", "3"} and ids(new) == {"3", "4", "6"}
    after = snapshot(root)
    after.pop(f"Family__{NEW}/messages.jsonl")
    before.pop(f"Family__{NEW}/messages.jsonl")
    assert after == before
    assert ids(migrate.Path(out["results"][0]["moved_aside"]) / new.name) == {"3", "4", "6"}

    assert apply(capsys, plan)[0] == 0
    assert ids(new) == {"1", "2", "3", "4", "6"}


def test_failed_backup_changes_nothing(fake_line, root, capsys, monkeypatch):
    merge_setup(root)
    fake_line.scenario(line_rules(window=WINDOW))
    plan = run(capsys)[1]["plan"]
    before = snapshot(root)

    def no_space(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(migrate.shutil, "copytree", no_space)
    code, out = apply(capsys, plan)
    assert code == 1 and out["results"][0]["status"] == "failed"
    assert snapshot(root) == before


def test_lost_login_stops_the_run(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    make_folder(root, name="Work", chat_id=OLD2, records=[msg(80, 1, "w")])
    work = search_rules("Work", chats=[(NEW2, "Work")])
    both = [*work, messages_rule(served(msg(80, 1, "w")), chat=NEW2)]
    fake_line.scenario(line_rules(*both, window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    gone = rule(page_args(NEW), exit=1, stderr="line: no saved LINE session; run line login")
    fake_line.scenario(line_rules(gone, *both))
    code, out = apply(capsys, plan)
    assert code == 1 and out["error"]["kind"] == "not_logged_in"
    assert {r["status"] for r in out["results"]} == {"not_attempted"}


# ---------------------------------------------------------------- the rest


def test_config_entries_with_old_ids_are_reported_not_edited(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    config = migrate.load_config_safe()[0].config_path
    config.parent.mkdir(parents=True)
    config.write_text(f'[watch]\nvip_chats = ["id:{OLD}", "Alice"]\narchive_chats = ["{OLD}"]\n')
    text = config.read_text()
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    expected = [
        {"key": key, "old_id": OLD, "new_id": NEW}
        for key in ("watch.vip_chats", "watch.archive_chats")
    ]
    out = run(capsys)[1]
    assert out["config_references"] == expected
    assert apply(capsys, out["plan"])[1]["config_references"] == expected
    assert run(capsys)[1]["config_references"] == expected  # still stale after the migration
    assert config.read_text() == text


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX permissions")
def test_private_files_are_readable_by_the_user_only(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    apply(capsys, plan)
    base = root / "_id_migration"
    assert stat.S_IMODE(base.stat().st_mode) == 0o700
    for name in (f"plan-{plan}.json", f"run-{plan}.json", "id_map.json"):
        assert stat.S_IMODE((base / name).stat().st_mode) == 0o600


def test_other_failing_doctor_checks_do_not_block_a_free_watch_lock(fake_line, root, capsys):
    make_folder(root, chat_id=NEW, records=[msg(1, 0, sender=ALICE)])
    doctor = rule(["doctor", "--offline", "--json"], responses=[resp(1, json.dumps(WATCH_FREE))])
    fake_line.scenario(line_rules(doctor))  # doctor exits 1 for another failing check
    code, out = run(capsys)
    assert code == 0 and out["current"] == 1 and not (root / "_id_migration").exists()


# ---------------------------------------------------------------- is it the same chat?

LATER = [msg(50, 6000, "much later")]  # served, and newer than every sync of the archive


def synced_at(minutes):
    return migrate.iso_utc(at(minutes))


def test_a_chat_left_on_the_current_login_is_never_rebound_by_name(fake_line, root, capsys):
    """Its stored own ID is the live one, so no ID changed: the found chat is another one."""
    left = "C" + "Z" * 43
    make_folder(root, chat_id=left, records=HISTORY, self_mid=NEW_ME)
    fake_line.scenario(line_rules(window=served(*LATER)))
    for flags in ([], ["--accept-name-only"]):
        code, out = run(capsys, *flags)
        assert code == 0 and out["plan"] is None and out["name_only"] == []
        assert "did not change" in out["not_found"][0]["message"]
    fake_line.scenario(line_rules(window=served(*HISTORY)))  # a shared message still proves it
    assert run(capsys)[1]["ready"][0]["evidence"] == "proven"


@pytest.mark.parametrize("former", [[OLD_ME], None])  # None: no account ID was stored before
def test_a_folder_synced_under_its_old_id_after_the_login_is_not_a_left_chat(
    fake_line, root, capsys, former
):
    """That sync stored the live account ID and a new last_sync_at, but the chat ID is old."""
    state = {"former_self_mids": former} if former else {}
    make_folder(root, records=HISTORY, self_mid=NEW_ME, last_sync_at=synced_at(9000), **state)
    fake_line.scenario(line_rules(window=served(*LATER)))  # LATER: before that useless sync
    code, out = run(capsys)
    (row,) = out["name_only"]
    assert code == 3 and out["not_found"] == [] and "message" not in row
    assert any("already synced after the login change" in w for w in row["warnings"])
    # that sync could not see the chat's new messages, so the hole starts at the archive's end
    assert row["unknown_history"] == {"from": synced_at(2), "to": synced_at(6000)}

    code, out = run(capsys, "--accept-name-only")
    assert code == 0 and any("already synced" in w for w in out["ready"][0]["warnings"])
    code, out = apply(capsys, out["plan"], "--accept-name-only")
    assert code == 0 and out["migrated"] is True
    state = state_of(root / f"Family__{NEW}")
    assert state["chat_id"] == NEW and state["self_mid"] == NEW_ME


def test_a_former_account_id_leaves_it_to_the_user_whether_a_chat_was_left(
    fake_line, root, capsys
):
    """The IDs look alike, but an account ID did change: no proof either way."""
    make_folder(
        root, chat_id="C" + "Z" * 43, records=HISTORY, self_mid=NEW_ME, former_self_mids=[OLD_ME]
    )
    fake_line.scenario(line_rules(window=served(*LATER)))
    (row,) = run(capsys)[1]["name_only"]
    assert any("already synced after the login change" in w for w in row["warnings"])
    assert run(capsys, "--accept-name-only")[1]["ready"][0]["evidence"] == "name_only"


def test_id_formats_are_compared_not_hard_coded():
    old, new = "C" + "aB3_-" * 8 + "xyz", "c" + "0123456789abcdef" * 2
    assert migrate.same_id_format(old, NEW) and migrate.same_id_format(new, OLD)
    assert not migrate.same_id_format(old, new) and not migrate.same_id_format(new, old)
    assert migrate.same_id_format("X-9" * 9, "X-8" * 9)  # a format nobody has seen yet


def test_a_rolled_back_rename_is_not_mistaken_for_a_left_chat(
    fake_line, root, capsys, monkeypatch
):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*LATER)))
    plan = run(capsys, "--accept-name-only")[1]["plan"]
    write_state = migrate.write_state

    def write_then_fail(*args):
        write_state(*args)
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "write_state", write_then_fail)
        out = apply(capsys, plan, "--accept-name-only")[1]
    assert out["results"][0]["status"] == "rolled_back"
    state = state_of(root / f"Family__{OLD}")
    assert (state["chat_id"], state["self_mid"]) == (OLD, OLD_ME)
    assert len(run(capsys)[1]["name_only"]) == 1


def test_messages_the_last_sync_should_have_saved_speak_against_the_match(
    fake_line, root, capsys
):
    make_folder(root, records=HISTORY, last_sync_at=synced_at(5000))
    window = served(msg(20, 100, "a"), msg(21, 200, "b"))
    fake_line.scenario(line_rules(window=window))
    for flags in ([], ["--accept-name-only"]):
        code, out = run(capsys, *flags)
        assert code == 3 and out["plan"] is None
        assert [r["status"] for r in out["needs_user"]] == ["doubtful_match"]


def test_a_message_right_before_the_last_sync_may_be_a_clock_difference(fake_line, root, capsys):
    make_folder(root, records=HISTORY, last_sync_at=synced_at(5000))
    fake_line.scenario(line_rules(window=served(msg(20, 4999, "a"))))
    (row,) = run(capsys)[1]["name_only"]
    assert any("before the last sync" in w for w in row["warnings"])


def test_a_rejected_pair_can_be_skipped(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    make_folder(root, name="Work", chat_id=OLD2, records=[msg(7, 3, "w")])
    fake_line.scenario(
        line_rules(
            *search_rules("Work", [(NEW2, "Work")]),
            messages_rule([], chat=NEW2),
            window=served(*LATER),
        )
    )
    code, out = run(capsys, "--accept-name-only", "--skip", OLD2)
    assert code == 0 and [r["old_id"] for r in out["ready"]] == [OLD]
    assert [r["status"] for r in out["skipped"]] == ["skipped"]
    before = state_of(root / f"Work__{OLD2}")
    code, out = apply(capsys, out["plan"], "--accept-name-only")
    assert code == 0 and [r["new_id"] for r in out["results"]] == [NEW]
    assert state_of(root / f"Work__{OLD2}") == before
    for bad in (["--skip", "c" + "7" * 32], ["--skip", OLD2, "--map", f"{OLD2}={NEW2}"]):
        assert run(capsys, *bad)[0] == 2
    assert apply(capsys, "0" * 12, "--skip", OLD2)[0] == 2


def test_name_only_is_refused_when_its_basis_changed_since_the_yes(fake_line, root, capsys):
    make_folder(root, records=HISTORY, last_sync_at=synced_at(3))
    fake_line.scenario(line_rules(window=[]))
    out = run(capsys, "--accept-name-only")[1]
    assert out["ready"][0]["reason"] == "no_history_served"
    before = snapshot(root)
    fake_line.scenario(line_rules(window=served(*LATER)))
    code, out = apply(capsys, out["plan"], "--accept-name-only")
    assert code == 3 and out["results"][0]["status"] == "unproven" and snapshot(root) == before


def test_messages_shared_with_the_new_folder_are_evidence(fake_line, root, capsys):
    """A second old folder of a chat that is already migrated, and LINE serves nothing."""
    make_folder(root, records=HISTORY)
    new = make_folder(
        root,
        chat_id=NEW,
        records=served(*HISTORY, *LATER),
        self_mid=NEW_ME,
        id_migrations=[{"old_id": OLD2, "evidence": "proven"}],
    )
    fake_line.scenario(line_rules(window=[]))
    (row,) = run(capsys)[1]["ready"]
    assert row["evidence"] == "proven" and row["probe"]["overlap_in_target"] == 3
    # a folder that was itself bound by name proves nothing about LINE's chat
    store.write_json(
        new / "state.json",
        {**state_of(new), "id_migrations": [{"old_id": OLD2, "evidence": "name_only"}]},
    )
    (row,) = run(capsys)[1]["name_only"]
    assert row["reason"] == "shares_messages_with_a_name_only_archive"


# ---------------------------------------------------------------- honest results


def test_a_damaged_line_survives_in_the_backup_of_a_rename(fake_line, root, capsys):
    folder = make_folder(root, records=HISTORY)
    with (folder / "messages.jsonl").open("a", encoding="utf-8") as handle:
        handle.write('{"id": "4", "text": "trunc')
    raw = (folder / "messages.jsonl").read_bytes()
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    out = apply(capsys, run(capsys)[1]["plan"])[1]
    (result,) = out["results"]
    assert result["status"] == "migrated" and result["warnings"]
    assert (migrate.Path(result["backup"]) / "source" / "messages.jsonl").read_bytes() == raw


def test_a_folder_moved_back_by_hand_is_migrated_again(fake_line, root, capsys):
    old = make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    apply(capsys, plan)
    (root / f"Family__{NEW}").rename(old)
    assert run(capsys)[1]["plan"] == plan
    code, out = apply(capsys, plan)
    assert code == 0 and out["results"][0]["status"] == "migrated"
    assert not old.exists() and ids(root / f"Family__{NEW}") == {"1", "2", "3"}


def test_a_name_guessed_from_the_folder_is_not_stored(fake_line, root, capsys):
    folder = make_folder(root, name="A_B", records=HISTORY)
    (folder / "state.json").unlink()
    fake_line.scenario(
        line_rules(*search_rules("A_B", [(NEW, "A_B")]), window=served(*HISTORY))
    )
    apply(capsys, run(capsys)[1]["plan"])
    assert not state_of(root / f"A_B__{NEW}").get("name")


def test_a_row_finished_before_a_crash_is_still_synced_next(fake_line, root, capsys):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    apply(capsys, plan)
    assert apply(capsys, plan)[1]["sync_next"] == [NEW]


@pytest.mark.parametrize("moment", ["before_the_move", "during_the_move"])
def test_a_folder_a_sync_creates_meanwhile_leaves_the_source_in_place(
    fake_line, root, capsys, monkeypatch, moment
):
    old = make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    plan = run(capsys)[1]["plan"]
    before = snapshot(root)

    def sync_in_between(function):
        def wrapped(*args):
            if not (root / f"Family 2027__{NEW}").exists():
                make_folder(root, name="Family 2027", chat_id=NEW)
            return function(*args)

        return wrapped

    name = {"before_the_move": "make_backup", "during_the_move": "finish"}[moment]
    monkeypatch.setattr(migrate, name, sync_in_between(getattr(migrate, name)))
    code, out = apply(capsys, plan)
    status = out["results"][0]["status"]
    assert (code, status) == {
        "before_the_move": (3, "changed_since_plan"),
        "during_the_move": (1, "rolled_back"),
    }[moment]
    after = snapshot(root)
    assert old.is_dir() and before.items() <= after.items()
    assert run(capsys)[1]["unfinished_plans"] == []


def test_the_printed_recovery_command_carries_the_flag(fake_line, root, capsys, monkeypatch):
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*LATER)))
    plan = run(capsys, "--accept-name-only")[1]["plan"]

    def crash(*_args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "finish", crash)
        with pytest.raises(KeyboardInterrupt):
            migrate.main(["--yes", "--plan", plan, "--accept-name-only"])
    capsys.readouterr()
    assert f"--yes --plan {plan} --accept-name-only" in run(capsys)[1]["message"]


def test_ignored_settings_are_reported_and_a_misspelt_archive_root_refuses(
    fake_line, root, capsys, isolated_env, monkeypatch
):
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    make_folder(root, records=HISTORY)
    fake_line.scenario(line_rules(window=served(*HISTORY)))
    path.write_text("sending = 1\n", encoding="utf-8")
    code, out = run(capsys)
    assert code == 0 and any("`sending`" in w for w in out["warnings"])
    code, out = apply(capsys, out["plan"])
    assert code == 0 and any("`sending`" in w for w in out["warnings"])

    path.write_text('archive_rot = "/x"\n', encoding="utf-8")
    monkeypatch.delenv("LINE_SKILL_ARCHIVE", raising=False)
    calls = len(fake_line.calls())
    code, out = run(capsys)
    assert code == 2 and out["error"]["kind"] == "config_invalid"
    assert "archive_rot" in out["error"]["message"] and len(fake_line.calls()) == calls


# ---------------------------------------------------------------- a crash at every step


class Crash(BaseException):
    """Like a power cut: no handler of the script may treat it as an ordinary failure."""


STEPS = ("rename", "replace", "unlink", "rmdir", "mkdir")


def crash_at(patch, root, number):
    """Raise before the ``number``-th change to the archive. Returns the list of changes made."""
    done = []

    def wrap(name):
        real = getattr(os, name)

        def step(path, *args, **kw):
            if str(root) in str(path):
                if len(done) == number:
                    raise Crash
                done.append(name)
            return real(path, *args, **kw)

        return step

    for name in STEPS:
        patch.setattr(os, name, wrap(name))
    return done


@pytest.mark.parametrize("kind", ["rename", "merge"])
def test_a_crash_at_any_step_is_finished_by_the_same_command(
    fake_line, tmp_path, capsys, monkeypatch, kind
):
    gap = {"after_id": "1", "before_id": "2", "detected_at": "y"}
    failed = {"2": {"reason": "x"}}
    number = crashed = 0
    answers = {}
    ask = migrate.runner.run_line

    def ask_once(argv, **kw):  # LINE's answers are the same in every round
        key = tuple(argv)
        if key not in answers:
            answers[key] = ask(argv, **kw)
        return answers[key]

    monkeypatch.setattr(migrate.runner, "run_line", ask_once)
    while True:
        root = tmp_path / f"{kind}-{number}"
        root.mkdir()
        monkeypatch.setenv("LINE_SKILL_ARCHIVE", str(root))
        if kind == "merge":
            old, new = merge_setup(root)
            expected, window = {"1", "2", "3", "4"}, WINDOW
        else:
            old, new = make_folder(root, records=HISTORY), root / f"Family__{NEW}"
            (old / "files").mkdir()
            (old / "files" / "a.jpg").write_bytes(b"a")
            expected, window = {"1", "2", "3"}, served(*HISTORY)
        state = {**state_of(old), "gaps": [gap], "failed_files": failed}
        store.write_json(old / "state.json", state)
        files = {p.read_bytes() for f in (old, new) for p in f.glob("files/**/*") if p.is_file()}
        fake_line.scenario(line_rules(window=window))
        plan = run(capsys)[1]["plan"]
        with monkeypatch.context() as patch:
            done = crash_at(patch, root, number)
            try:
                migrate.main(["--yes", "--plan", plan])
                finished = True
            except Crash:
                finished = False
        capsys.readouterr()
        if not finished:
            crashed += 1
            code, out = apply(capsys, plan)
            where = f"{kind}, crash before change {number} (after {done[-3:]})"
            assert code == 0 and out["migrated"] is True, (where, out)
            assert ids(new) == expected and not old.exists(), where
            state = state_of(new)
            assert gap in state["gaps"] and state["failed_files"] == failed, where
            assert (state["chat_id"], state["self_mid"]) == (NEW, NEW_ME), where
            kept = {p.read_bytes() for p in (new / "files").rglob("*") if p.is_file()}
            assert kept == files, where
            assert [p.name for p in migrate.list_dirs(root)] == [new.name], where
        if finished:
            break
        number += 1
    assert crashed > 5
