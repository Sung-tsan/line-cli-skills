"""watch.py: event handling, de-duplication, resync, restart/backoff decisions, VIP filtering."""

from __future__ import annotations

import io
import json
import shutil
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from linecore import media, store
from linecore.config import config_path, load_config_safe

from .helpers import load_script, resp, rule
from .sync_helpers import (
    ALICE,
    BOB,
    CHAT,
    ME,
    aged,
    archive_dir,
    at,
    att,
    base_rules,
    download_rule,
    downloads,
    messages_rule,
    msg,
    read_jsonl,
)

watch = load_script("watch")
SyncError = watch.SyncError

OTHER = "C" + "E" * 43
WATCHER_RUNNING = "line: another line watch is already running"


def event(message, chat_id=CHAT, type_=26, revision="10"):
    return {
        "event": "message",
        "revision": revision,
        "type": type_,
        "chat_id": chat_id,
        "message": message,
    }


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeSyncer:
    def __init__(self, fail=None):
        self.calls: list[str] = []
        self.fail = fail or {}
        self.live_mid: str | None = None
        self.self_error: str | None = None  # like Syncer: why the last `whoami` gave no answer
        self.asked = 0
        self.later = []

    def catch_up(self, *, files, seconds, pause):
        return ""

    def self_mid(self):
        self.asked += 1
        return self.live_mid

    def sync_chat(self, chat_id, name_hint=None):
        self.calls.append(chat_id)
        if chat_id in self.fail:
            raise SyncError({"kind": "network", "message": "offline"})
        return {"chat_id": chat_id, "new_messages": 1, "new_files": [], "gap": None}


class RecordingNotifier:
    def __init__(self):
        self.shown: list[tuple[str, str]] = []
        self.fallbacks: list[str | None] = []

    def notify(self, title, body, *, fallback=None, prefix="[VIP] "):
        self.shown.append((title, body))
        self.fallbacks.append(fallback)
        return True


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    pauses = []
    monkeypatch.setattr(watch, "_sleep", pauses.append)
    return pauses


def make_loop(archive_root, *, syncer=None, vip=None, notifier=None, clock=None, **kw):
    config, _ = load_config_safe()
    syncer = syncer or FakeSyncer()
    clock = clock or Clock()
    loop = watch.WatchLoop(
        config=config,
        make_syncer=lambda: syncer,
        archiver=watch.Archiver(config.archive_root),
        vip=vip or {},
        notifier=notifier,
        self_mid=kw.pop("self_mid", ME),
        initial_sync=kw.pop("initial_sync", False),
        archive_all=kw.pop("archive_all", True),  # mechanics tests; privacy tests turn it off
        download_types=kw.pop("download_types", ("image", "video", "audio", "file")),
        clock=clock,
        wall_ms=lambda: at(5),
        emit=lambda _m: None,
        **kw,
    )
    loop.test_syncer, loop.test_clock = syncer, clock
    return loop


# ------------------------------------------------------------------ pure decisions


def test_plan_restart_backs_off_exponentially_up_to_the_cap():
    delay, delays = watch.BACKOFF_START, []
    for _ in range(10):
        plan = watch.plan_restart("network", 1.0, delay, cap=30.0)
        assert not plan.fatal
        delays.append(plan.delay)
        delay = plan.next_backoff
    assert delays == [2, 4, 8, 16, 30, 30, 30, 30, 30, 30]


def test_plan_restart_resets_after_a_stable_run_and_stops_on_fatal_errors():
    assert watch.plan_restart("error", watch.STABLE_AFTER, 64.0).delay == watch.BACKOFF_START
    assert watch.plan_restart(None, 5.0, 8.0).delay == 8.0  # a clean exit is restarted too
    for kind in ("watcher_running", "not_logged_in", "binary_missing", "storage_invalid",
                 "authentication_failed"):  # fmt: skip
        assert watch.plan_restart(kind, 1.0, 2.0).fatal


def test_should_notify_only_for_fresh_incoming_vip_messages():
    vip = {CHAT: "Team"}
    ok = event(msg(1, 4, "hi", ALICE))
    now = at(5)
    assert watch.should_notify(ok, vip, ME, now_ms=now)
    assert not watch.should_notify(ok, {OTHER: "x"}, ME, now_ms=now)  # not a VIP chat
    assert not watch.should_notify(event(msg(2, 4, "mine", ME)), vip, ME, now_ms=now)
    assert not watch.should_notify(event(msg(3, 4, "sent", ALICE), type_=25), vip, ME, now_ms=now)
    old = event(msg(4, 0, "backlog", ALICE))
    assert not watch.should_notify(old, vip, ME, now_ms=at(0) + 3_600_000)
    assert not watch.should_notify({"event": "operation", "revision": "1"}, vip, ME, now_ms=now)


def test_preview_text_attachments_and_truncation():
    assert watch.preview({"text": "a  b\nc"}) == "a b c"
    assert watch.preview({"text": "x" * 200}).endswith("…")
    assert len(watch.preview({"text": "x" * 200})) == watch.PREVIEW_CHARS
    assert watch.preview({"status": "attachment", "content_type": 1}) == "[Image]"
    assert watch.preview({"status": "decryption_failed"}) == "[could not be decrypted]"
    assert watch.preview({"content_type": 7}) == "[message]"


def test_archived_chat_ids_reads_every_folder_layout(archive_root):
    for name in (f"Family__{CHAT}", OTHER, f"{'U' + 'A' * 43}__Old name", "_line_emoji", "notes"):
        (archive_root / name).mkdir(parents=True)
    (archive_root / "contacts.json").write_text("{}", encoding="utf-8")
    assert sorted(watch.archived_chat_ids(archive_root)) == sorted([CHAT, OTHER, "U" + "A" * 43])


def test_a_chat_whose_folder_starts_with_an_underscore_is_archived(archive_root):
    folder = archive_root / store.folder_name(CHAT, "*Team*")
    assert folder.name.startswith("_")
    folder.mkdir(parents=True)
    for name in ("_line_emoji", "_id_migration"):
        (archive_root / name).mkdir()
    assert watch.archived_chat_ids(archive_root) == [CHAT]


def test_parse_event_ignores_garbage():
    assert watch.parse_event(b'{"event":"operation","revision":"1"}')["event"] == "operation"
    assert watch.parse_event(b"") is None
    assert watch.parse_event(b"not json") is None
    assert watch.parse_event(b"[1]") is None


# ------------------------------------------------------------------ archive writes


def test_archiver_appends_dedupes_and_uses_an_existing_named_folder(archive_root):
    archiver = watch.Archiver(archive_root)
    assert archiver.add(CHAT, msg(1, 0, "first"), create=True) is True
    assert archiver.add(CHAT, msg(1, 0, "first"), create=True) is False  # same ID: ignored
    assert archiver.add(CHAT, msg(2, 1, "second"), create=True) is True
    folder = archive_dir(archive_root)
    assert folder.name == CHAT  # no name known yet: bare ID, like sync.py
    assert [r["id"] for r in read_jsonl(folder / "messages.jsonl")] == ["1", "2"]

    folder.rename(archive_root / f"Family__{CHAT}")  # a later sync names the folder
    fresh = watch.Archiver(archive_root)
    assert fresh.add(CHAT, msg(2, 1, "second"), create=False) is False  # known from the file
    assert fresh.add(CHAT, msg(3, 2, "third"), create=False) is True
    assert [p.name for p in archive_root.iterdir()] == [f"Family__{CHAT}"]
    assert len(read_jsonl(archive_root / f"Family__{CHAT}" / "messages.jsonl")) == 3


# ------------------------------------------------------------------ events


def test_message_events_are_archived_once_and_mark_the_chat(archive_root):
    loop = make_loop(archive_root)
    first = event(msg(1, 4, "hello", ALICE))
    loop.handle_event(first)
    loop.handle_event(first)  # the CLI may replay an event after a restart
    loop.handle_event({"event": "operation", "revision": "11", "type": 5})
    assert loop.stats.messages_archived == 1 and loop.stats.duplicates == 1
    assert loop.stats.events == 3
    assert list(loop.dirty) == [CHAT]
    assert [r["id"] for r in read_jsonl(archive_dir(archive_root) / "messages.jsonl")] == ["1"]


def test_malformed_message_events_are_ignored(archive_root):
    loop = make_loop(archive_root)
    for bad in (
        {"event": "message", "chat_id": CHAT},
        {"event": "message", "message": {"id": "1"}},
        {"event": "message", "chat_id": CHAT, "message": {"text": "no id"}},
    ):
        loop.handle_event(bad)
    assert loop.stats.messages_archived == 0 and not loop.pending()


def test_chat_is_synced_after_it_settles_not_before(archive_root):
    clock = Clock()
    loop = make_loop(archive_root, clock=clock, settle=5.0, max_hold=60.0)
    loop.handle_event(event(msg(1, 4, "a", ALICE)))
    assert not loop.flush_due()
    clock.now += 4
    loop.handle_event(event(msg(2, 4, "b", ALICE)))  # still chatty: the quiet timer restarts
    clock.now += 4
    assert not loop.flush_due()
    clock.now += 2
    assert loop.flush_due()
    loop.flush()
    assert loop.test_syncer.calls == [CHAT] and not loop.pending()
    assert loop.stats.chats_synced == 1


def test_a_constantly_busy_chat_is_still_synced_after_max_hold(archive_root):
    clock = Clock()
    loop = make_loop(archive_root, clock=clock, settle=5.0, max_hold=60.0)
    for i in range(40):
        loop.handle_event(event(msg(i + 1, 4, "x", ALICE)))
        clock.now += 2
    assert loop.flush_due()


def test_resync_required_syncs_every_archived_chat(archive_root):
    (archive_root / f"Family__{CHAT}").mkdir(parents=True)
    (archive_root / OTHER).mkdir()
    (archive_root / "_line_emoji").mkdir()
    loop = make_loop(archive_root, settle=0.0)
    loop.handle_event({"event": "resync_required", "revision": "99"})
    assert loop.stats.resyncs == 1 and loop.flush_due()
    loop.flush()
    assert sorted(loop.test_syncer.calls) == sorted([CHAT, OTHER])
    assert not loop.pending()


def test_initial_sync_catches_up_all_archived_chats(archive_root):
    (archive_root / CHAT).mkdir(parents=True)
    loop = make_loop(archive_root, initial_sync=True, settle=0.0)
    assert loop.flush_due()
    loop.flush()
    assert loop.test_syncer.calls == [CHAT]


def test_failed_sync_is_retried_later_then_given_up(archive_root):
    clock = Clock()
    syncer = FakeSyncer(fail={CHAT: True})
    loop = make_loop(archive_root, syncer=syncer, clock=clock, settle=0.0)
    loop.handle_event(event(msg(1, 4, "a", ALICE)))
    for attempt in range(1, watch.MAX_SYNC_ATTEMPTS + 1):
        assert loop.flush_due()
        loop.flush()
        assert loop.stats.sync_failures == attempt
        assert not loop.flush_due()  # waits SYNC_RETRY_DELAY before the next attempt
        clock.now += watch.SYNC_RETRY_DELAY + 1
    assert not loop.pending()  # given up; the message is still safe in messages.jsonl
    assert len(syncer.calls) == watch.MAX_SYNC_ATTEMPTS
    assert read_jsonl(archive_dir(archive_root) / "messages.jsonl")[0]["id"] == "1"


def test_gap_reported_by_sync_is_collected(archive_root):
    class GapSyncer(FakeSyncer):
        def sync_chat(self, chat_id, name_hint=None):
            summary = super().sync_chat(chat_id)
            summary["gap"] = {"after_id": "1", "before_id": "9", "from": "A", "to": "B"}
            return summary

    loop = make_loop(archive_root, syncer=GapSyncer(), settle=0.0)
    loop.handle_event(event(msg(1, 4, "a", ALICE)))
    loop.flush()
    assert loop.stats.gaps == [
        {"chat_id": CHAT, "after_id": "1", "before_id": "9", "from": "A", "to": "B"}
    ]


# ------------------------------------------------------------------ VIP notifications


def test_vip_message_notifies_with_chat_sender_and_preview(archive_root):
    store.write_json(
        archive_root / "contacts.json",
        {"schema": 1, "names": {ALICE: {"name": "Alice", "ts": 4_000_000_000_000}}},
    )
    notifier = RecordingNotifier()
    loop = make_loop(archive_root, vip={CHAT: "Project Team"}, notifier=notifier)
    loop.handle_event(event(msg(1, 4, "Lunch at noon?\nBring Bob", ALICE)))
    assert notifier.shown == [("Project Team", "Alice: Lunch at noon? Bring Bob")]
    assert notifier.fallbacks == ["new message in Project Team from Alice"]  # no message text
    assert loop.stats.notifications == 1


def test_non_vip_own_and_replayed_messages_do_not_notify(archive_root):
    notifier = RecordingNotifier()
    loop = make_loop(archive_root, vip={CHAT: "Team"}, notifier=notifier)
    loop.handle_event(event(msg(1, 4, "elsewhere", ALICE), chat_id=OTHER))
    loop.handle_event(event(msg(2, 4, "I wrote this", ME)))
    loop.handle_event(event(msg(3, 4, "echo of my phone", ALICE), type_=25))
    assert notifier.shown == []
    real = event(msg(4, 4, "real", ALICE))
    loop.handle_event(real)
    loop.handle_event(real)  # replayed after a restart: no second toast
    assert len(notifier.shown) == 1


def test_no_notifier_means_no_lookups(archive_root, fake_line):
    fake_line.scenario([])
    loop = make_loop(archive_root, vip={CHAT: "Team"}, notifier=None)
    loop.handle_event(event(msg(1, 4, "hi", ALICE)))
    assert fake_line.calls() == []


def test_chat_label_falls_back_to_state_name_then_short_id(archive_root):
    folder = archive_root / f"Family__{CHAT}"
    folder.mkdir(parents=True)
    store.write_json(folder / "state.json", {**store.new_state(CHAT), "name": "Family"})
    loop = make_loop(archive_root)
    assert loop.chat_label(CHAT) == "Family"
    assert loop.chat_label(OTHER).startswith("chat ")


def test_vip_config_and_cli_resolution(fake_line, archive_root):
    config, _ = load_config_safe()
    fake_line.scenario(
        [
            rule(
                ["chats", "--search", "Team", "--json"],
                stdout=[
                    {"id": CHAT, "type": 0, "unread_count": 0, "name": "Team", "updated_at": 1}
                ],
            ),
            rule(["contacts", "--search", "Team", "--json"], stdout=[]),
            rule(["chats", "--search", "Nobody", "--json"], stdout=[]),
            rule(["contacts", "--search", "Nobody", "--json"], stdout=[]),
        ]
    )
    messages = []
    vip = watch.resolve_vip(["Team", "Nobody", OTHER, "Team"], config, messages.append)
    assert vip == {CHAT: "Team", OTHER: ""}
    assert any("Nobody" in m and "ignored" in m for m in messages)


def incomplete_team_rules():
    """ "Team" has one exact hit but the contacts search fails."""
    return [
        rule(
            ["chats", "--search", "Team", "--json"],
            stdout=[{"id": CHAT, "type": 0, "unread_count": 0, "name": "Team"}],
        ),
        rule(["contacts", "--search", "Team", "--json"], exit=1, stderr="line: boom"),
    ]


def test_resolve_vip_skips_incomplete_entry(fake_line, archive_root):
    config, _ = load_config_safe()
    fake_line.scenario(incomplete_team_rules())
    for what in ("VIP", "archive"):
        messages, skipped = [], []
        vip = watch.resolve_vip(["Team", OTHER], config, messages.append, what, skipped)
        assert vip == {OTHER: ""}
        assert "incomplete" in messages[0] and "full chat ID" in messages[0]
        assert skipped == [{"list": what, "entry": "Team"}]


def test_resolve_vip_records_a_lookup_that_failed_completely(fake_line, archive_root):
    config, _ = load_config_safe()
    fail = resp(1, "", "line: boom")
    fake_line.scenario(
        [rule(prefix=["chats"], responses=[fail]), rule(prefix=["contacts"], responses=[fail])]
    )
    skipped = []
    assert watch.resolve_vip(["Team"], config, lambda _m: None, skipped=skipped) == {}
    assert skipped == [{"list": "VIP", "entry": "Team"}]


@pytest.mark.parametrize("option", ["--vip", "--archive"])
def test_main_notifies_about_entries_skipped_by_an_incomplete_lookup(
    fake_line, archive_root, capsys, monkeypatch, option
):
    notifier = RecordingNotifier()
    monkeypatch.setattr(watch, "Notifier", lambda: notifier)  # never a real toast in tests
    fake_line.scenario(incomplete_team_rules() + watch_rules(stdout=""))
    watch.main(["--max-restarts", "0", "--no-initial-sync", option, "Team"])
    out = json.loads(capsys.readouterr().out)
    what = "VIP" if option == "--vip" else "archive"
    assert out["skipped_entries"] == [{"list": what, "entry": "Team"}]
    ((_title, body),) = notifier.shown
    assert f"{what} 'Team'" in body and f"{what} 'Team'" in notifier.fallbacks[0]


def test_skipped_entries_log_line_is_not_labelled_as_a_vip_message():
    logs = []
    notifier = watch.Notifier(windows=False, emit=logs.append)
    watch.notify_skipped(notifier, [{"list": "archive", "entry": "Team"}])
    (line,) = logs
    assert line.startswith("warning: not watching by name") and "archive 'Team'" in line
    assert "[VIP]" not in line


def test_main_no_notify_still_reports_skipped_entries(fake_line, archive_root, capsys, monkeypatch):
    monkeypatch.setattr(watch, "Notifier", lambda: pytest.fail("--no-notify must not notify"))
    fake_line.scenario(incomplete_team_rules() + watch_rules(stdout=""))
    watch.main(["--max-restarts", "0", "--no-initial-sync", "--no-notify", "--archive", "Team"])
    out = json.loads(capsys.readouterr().out)
    assert out["skipped_entries"] == [{"list": "archive", "entry": "Team"}]


# ------------------------------------------------------------------ notifier


class Completed:
    def __init__(self, code=0):
        self.returncode = code


def test_notifier_uses_powershell_toast_with_text_in_env_not_in_script():
    calls, logs = [], []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return Completed(0)

    notifier = watch.Notifier(windows=True, run=run, emit=logs.append)
    assert notifier.notify("Team <&>", 'Alice: \'"hi"\x07') is True
    ((cmd, kwargs),) = calls
    assert "-EncodedCommand" in cmd and "Team" not in " ".join(cmd)
    assert kwargs["env"]["LINE_SKILL_TOAST_TITLE"] == "Team <&>"
    assert kwargs["env"]["LINE_SKILL_TOAST_BODY"] == 'Alice: \'"hi" '  # control char removed
    assert logs == []


def test_notifier_falls_back_to_a_log_line():
    logs = []

    def boom(cmd, **kwargs):
        raise FileNotFoundError("powershell")

    assert watch.Notifier(windows=True, run=boom, emit=logs.append).notify("T", "B") is False
    assert logs[-1] == "[VIP] T" and "failed" in logs[0]  # the body (preview) is never logged

    logs.clear()
    bad = watch.Notifier(windows=True, run=lambda *a, **k: Completed(1), emit=logs.append)
    assert bad.notify("T", "secret text", fallback="new message in T from A") is False
    assert logs[-1] == "[VIP] new message in T from A" and "secret" not in " ".join(logs)

    logs.clear()

    def never(*a, **k):
        raise AssertionError("must not run PowerShell off Windows")

    assert watch.Notifier(windows=False, run=never, emit=logs.append).notify("T", "B") is False
    assert logs == ["[VIP] T"]


# ------------------------------------------------------------------ process loop


class FakeProc:
    """Stands in for the `line watch` Popen: scripted stdout lines, stderr and exit code."""

    def __init__(self, lines=(), stderr="", code=0, hang=False):
        self.stdout = self._stream(lines, hang)
        self.stderr = io.BytesIO(stderr.encode())
        self.code = code
        self.terminated = False
        self._release = threading.Event()
        self.hang = hang

    def _stream(self, lines, hang):
        proc = self

        def gen():
            for line in lines:
                yield (json.dumps(line) + "\n").encode() if isinstance(line, dict) else line
            if hang:
                proc._release.wait(10)

        return gen()

    def poll(self):
        return None if self.hang and not self.terminated else self.code

    def terminate(self):
        self.terminated = True
        self._release.set()

    def kill(self):
        self.terminate()

    def wait(self, timeout=None):
        return self.code


def proc_factory(*procs):
    queue = list(procs)

    def start():
        return queue.pop(0)

    start.remaining = queue
    return start


def test_run_archives_events_and_restarts_with_backoff(archive_root, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(watch, "_sleep", clock.sleep)
    loop = make_loop(archive_root, clock=clock, settle=0.0)
    start = proc_factory(
        FakeProc([event(msg(1, 4, "one", ALICE))], "line: dial tcp: i/o timeout", 1),
        FakeProc([event(msg(2, 5, "two", ALICE))], "line: dial tcp: i/o timeout", 1),
        FakeProc([], "", 0),
    )
    reason, error = loop.run(start, max_restarts=2)
    assert reason == "gave_up" and loop.stats.restarts == 2
    assert loop.stats.messages_archived == 2
    # waited 2s then 4s before the restarts (the fake clock only moves in the backoff waits)
    assert clock.now == 1000.0 + 2 + 4
    assert [r["id"] for r in read_jsonl(archive_dir(archive_root) / "messages.jsonl")] == ["1", "2"]
    assert loop.test_syncer.calls  # synced while running


def test_another_watcher_is_fatal_and_not_restarted(archive_root, monkeypatch):
    monkeypatch.setattr(watch, "_sleep", lambda s: pytest.fail("must not wait to restart"))
    loop = make_loop(archive_root)
    start = proc_factory(FakeProc([], WATCHER_RUNNING, 1), FakeProc([], "", 0))
    reason, error = loop.run(start)
    assert reason == "fatal" and error["kind"] == "watcher_running"
    assert len(start.remaining) == 1 and loop.stats.restarts == 0


def test_login_loss_is_fatal(archive_root):
    loop = make_loop(archive_root)
    gone = "line: no saved LINE session; run line login"
    reason, error = loop.run(proc_factory(FakeProc([], gone, 1)))
    assert reason == "fatal" and error["kind"] == "not_logged_in"


def test_missing_binary_is_fatal(archive_root):
    loop = make_loop(archive_root)

    def start():
        raise FileNotFoundError(2, "No such file")

    reason, error = loop.run(start)
    assert reason == "fatal" and error["kind"] == "exec_failed"


def test_duration_stops_a_running_watcher(archive_root):
    proc = FakeProc([event(msg(1, 4, "x", ALICE))], hang=True)
    loop = make_loop(archive_root, clock=time.monotonic)
    reason, error = loop.run(proc_factory(proc), duration=0.3)
    assert reason == "duration" and proc.terminated and error is None
    assert loop.stats.messages_archived == 1


def test_ctrl_c_stops_cleanly_and_saves_pending_chats(archive_root):
    proc = FakeProc([event(msg(1, 4, "x", ALICE)), event(msg(2, 5, "y", ALICE))], hang=True)
    loop = make_loop(archive_root, settle=1000.0)
    original = loop.handle_line
    seen = []

    def interrupt(raw):
        original(raw)
        seen.append(raw)
        if len(seen) == 2:
            raise KeyboardInterrupt

    loop.handle_line = interrupt
    reason, error = loop.run(proc_factory(proc))
    assert reason == "interrupted" and proc.terminated
    assert loop.test_syncer.calls == [CHAT]  # pending chat flushed on the way out
    assert loop.stats.messages_archived == 2


# ------------------------------------------------------------------ main() with a fake `line`


def watch_rules(*extra, stdout="", exit=0, stderr=""):
    return base_rules(
        *extra,
        rule(["watch", "--json"], stdout=stdout, exit=exit, stderr=stderr),
        names={ALICE: "Alice", BOB: "Bob"},
    )


def test_main_archives_events_from_the_subprocess_and_syncs(fake_line, archive_root, capsys):
    events = "\n".join(
        json.dumps(e)
        for e in (
            event(msg(1, 0, "hello", ALICE)),
            {"event": "operation", "revision": "11", "type": 5},
            event(msg(1, 0, "hello", ALICE)),
            event(msg(2, 1, "again", BOB)),
        )
    )
    fake_line.scenario(
        watch_rules(
            messages_rule([msg(1, 0, "hello", ALICE), msg(2, 1, "again", BOB)]),
            stdout=events + "\n",
        )
    )
    code = watch.main(
        ["--archive", CHAT, "--max-restarts", "0", "--settle", "0", "--no-initial-sync"]
        + ["--no-notify"]
    )
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["stopped"] == "gave_up"  # the fake `line watch` simply ends
    # the first event is archived, the sync then fetches message 2, so later events are duplicates
    assert out["messages_archived"] + out["duplicate_messages"] == 3
    assert out["chats_synced"] >= 1
    folder = archive_dir(archive_root)
    assert [r["id"] for r in read_jsonl(folder / "messages.jsonl")] == ["1", "2"]
    assert "again" in (folder / "messages.md").read_text(encoding="utf-8")  # the sync rendered it
    assert ["watch", "--json"] in fake_line.argv_calls()
    # watch only reads: it runs under the global --read-only and always asks for NDJSON
    assert ["--read-only", "watch", "--json"] in fake_line.raw_argv_calls()


def test_main_exits_3_when_another_watcher_runs(fake_line, archive_root, capsys):
    fake_line.scenario(watch_rules(exit=1, stderr=WATCHER_RUNNING))
    code = watch.main(["--no-initial-sync"])
    out = json.loads(capsys.readouterr().out)
    assert code == 3 and out["stopped"] == "fatal"
    assert out["error"]["kind"] == "watcher_running" and "already running" in out["message"]
    assert [a for a in fake_line.argv_calls() if a[:1] == ["watch"]] == [["watch", "--json"]]


def test_main_without_line_binary_fails_with_a_clear_error(archive_root, capsys):
    code = watch.main([])
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["error"]["kind"] == "binary_missing"


def test_main_vip_from_config_notifies_for_a_fresh_incoming_message(
    fake_line, archive_root, capsys, monkeypatch
):
    cfg = config_path()
    cfg.parent.mkdir(parents=True)
    cfg.write_text(f'[watch]\nvip_chats = ["{CHAT}"]\n', encoding="utf-8")
    notifier = RecordingNotifier()
    monkeypatch.setattr(watch, "Notifier", lambda: notifier)  # never a real toast in tests
    fresh = msg(7, 0, "urgent", ALICE, created_time=int(time.time() * 1000))
    fake_line.scenario(
        watch_rules(
            messages_rule([fresh]),
            stdout=json.dumps(event(fresh, revision="1")) + "\n",
        )
    )
    code = watch.main(["--max-restarts", "0", "--settle", "0", "--no-initial-sync"])
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["notifications"] == 1
    assert [body for _title, body in notifier.shown] == ["Alice: urgent"]


def test_main_no_notify_skips_vip_resolution(fake_line, archive_root, capsys):
    fake_line.scenario(watch_rules(stdout=""))
    watch.main(["--max-restarts", "0", "--no-initial-sync", "--no-notify", "--vip", "Anyone"])
    capsys.readouterr()
    assert not any(a[:1] in (["chats"], ["contacts"]) for a in fake_line.argv_calls())


def test_help_lists_the_options(capsys):
    with pytest.raises(SystemExit) as exc:
        watch.main(["--help"])
    assert exc.value.code == 0
    text = capsys.readouterr().out
    for flag in ("--vip", "--duration", "--no-notify", "--max-restarts", "--log"):
        assert flag in text


def test_watch_config_default_is_empty(archive_root):
    config, _ = load_config_safe()
    assert config.to_dict()["watch"] == {"vip_chats": [], "archive_chats": []}


# ------------------------------------------------------------------ privacy: only chosen chats


def test_unarchived_chats_are_ignored_nothing_written(archive_root):
    loop = make_loop(archive_root, archive_all=False)
    logs = []
    loop.emit = logs.append
    loop.handle_event(event(msg(1, 4, "private words", ALICE), chat_id=OTHER))
    assert loop.stats.ignored == 1 and loop.stats.messages_archived == 0
    assert not loop.pending() and not archive_root.exists()  # no folder, no file, no cache
    assert logs == []  # not logged either


def test_chats_with_an_archive_folder_are_archived(archive_root):
    (archive_root / f"Family__{CHAT}").mkdir(parents=True)
    loop = make_loop(archive_root, archive_all=False)
    loop.handle_event(event(msg(1, 4, "hello", ALICE)))
    loop.handle_event(event(msg(2, 4, "elsewhere", ALICE), chat_id=OTHER))
    assert loop.stats.messages_archived == 1 and loop.stats.ignored == 1
    saved = read_jsonl(archive_root / f"Family__{CHAT}" / "messages.jsonl")
    assert [r["id"] for r in saved] == ["1"]
    assert [p.name for p in archive_root.iterdir()] == [f"Family__{CHAT}"]


def test_allowlisted_chat_is_archived_without_a_folder(archive_root):
    loop = make_loop(archive_root, archive_all=False, archive_chats={CHAT: "Family"})
    loop.handle_event(event(msg(1, 4, "hello", ALICE)))
    loop.handle_event(event(msg(2, 4, "private", ALICE), chat_id=OTHER))
    assert loop.stats.messages_archived == 1 and loop.stats.ignored == 1
    assert [p.name for p in archive_root.iterdir()] == [CHAT]


def test_resync_and_initial_sync_only_touch_archived_or_allowed_chats(archive_root):
    (archive_root / f"Family__{CHAT}").mkdir(parents=True)
    third = "R" + "F" * 43
    loop = make_loop(
        archive_root,
        archive_all=False,
        archive_chats={third: "", CHAT: "Family"},
        initial_sync=True,
        settle=0.0,
    )
    loop.handle_event({"event": "resync_required", "revision": "9"})
    loop.flush()
    assert loop.test_syncer.calls == [CHAT, third]  # never OTHER or any unknown chat


def test_a_pause_separates_chats_in_one_sync_run(archive_root, no_waiting):
    (archive_root / CHAT).mkdir(parents=True)
    (archive_root / OTHER).mkdir()
    loop = make_loop(archive_root, archive_all=False, initial_sync=True, settle=0.0)
    loop.flush()
    assert len(loop.test_syncer.calls) == 2 and no_waiting == [watch.CHAT_PAUSE]


def test_vip_notifies_for_an_unarchived_chat_without_touching_the_disk(archive_root, fake_line):
    fake_line.scenario(
        [
            rule(
                prefix=["contacts", "--mid"],
                stdout=[
                    {
                        "mid": ALICE,
                        "effectiveDisplayName": "Alice",
                        "displayName": "Alice",
                        "status": "resolved",
                    }
                ],
            )
        ]
    )
    notifier = RecordingNotifier()
    loop = make_loop(archive_root, archive_all=False, vip={CHAT: "Team"}, notifier=notifier)
    loop.handle_event(event(msg(1, 4, "ping", ALICE)))
    assert notifier.shown == [("Team", "Alice: ping")]
    assert "ping" not in notifier.fallbacks[0]
    assert loop.stats.ignored == 1 and not loop.pending()
    assert not archive_root.exists()  # no archive folder and no name cache were written


def test_default_settle_is_relaxed_to_free_the_session():
    assert watch.SETTLE >= 15 and watch.MAX_HOLD > watch.SETTLE and watch.CHAT_PAUSE > 0


def test_main_ignores_unarchived_chats_by_default(fake_line, archive_root, capsys):
    fake_line.scenario(watch_rules(stdout=json.dumps(event(msg(1, 0, "secret", ALICE))) + "\n"))
    code = watch.main(["--max-restarts", "0", "--settle", "0", "--no-notify"])
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["ignored_messages"] == 1 and out["messages_archived"] == 0
    assert not archive_root.exists()
    assert not any(a[:1] == ["messages"] for a in fake_line.argv_calls())


def test_main_archive_all_is_an_explicit_opt_in(fake_line, archive_root, capsys):
    fake_line.scenario(
        watch_rules(
            messages_rule([msg(1, 0, "x", ALICE)]),
            stdout=json.dumps(event(msg(1, 0, "x", ALICE))) + "\n",
        )
    )
    watch.main(
        [
            "--archive-all",
            "--max-restarts",
            "0",
            "--settle",
            "0",
            "--no-initial-sync",
            "--no-notify",
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert out["messages_archived"] == 1 and archive_dir(archive_root)


# ------------------------------------------------------------------ review fixes


def test_vip_and_archive_entries_reject_a_partial_name_match(fake_line, archive_root):
    config, _ = load_config_safe()
    fake_line.scenario(
        [
            rule(
                ["chats", "--search", "Tea", "--json"],
                stdout=[{"id": CHAT, "type": 0, "unread_count": 0, "name": "Team"}],
            ),
            rule(["contacts", "--search", "Tea", "--json"], stdout=[]),
        ]
    )
    messages = []
    for what in ("VIP", "archive"):
        assert watch.resolve_vip(["Tea"], config, messages.append, what=what) == {}
    assert all("only part of the name" in m and "full chat ID" in m for m in messages)


def test_deleted_archive_folder_is_not_recreated_by_the_next_message(archive_root):
    folder = archive_root / f"Family__{CHAT}"
    folder.mkdir(parents=True)
    clock = Clock()
    loop = make_loop(archive_root, archive_all=False, clock=clock)
    loop.handle_event(event(msg(1, 4, "kept", ALICE)))
    assert loop.stats.messages_archived == 1
    shutil.rmtree(folder)  # the user deletes the archive while watch.py runs
    loop.handle_event(event(msg(2, 4, "after delete", ALICE)))  # still inside the folder TTL
    assert not archive_root.exists() or not list(archive_root.iterdir())  # nothing recreated
    assert loop.stats.ignored == 1
    clock.now += watch.FOLDER_TTL + 1
    loop.handle_event(event(msg(3, 4, "later", ALICE)))
    assert loop.stats.ignored == 2 and loop.stats.messages_archived == 1
    assert not archive_root.exists() or not list(archive_root.iterdir())


def test_allowlisted_chat_is_recreated_after_deletion(archive_root):
    archiver = watch.Archiver(archive_root)
    assert archiver.add(CHAT, msg(1, 0, "a"), create=True) is True
    shutil.rmtree(archive_root / CHAT)
    assert archiver.add(CHAT, msg(1, 0, "a"), create=False) is None  # not allowed to recreate
    assert archiver.add(CHAT, msg(1, 0, "a"), create=True) is True  # stale ID cache was dropped


def test_folder_set_is_scanned_at_most_once_per_ttl(archive_root, monkeypatch):
    scans = []
    real = watch.archived_chat_ids
    monkeypatch.setattr(watch, "archived_chat_ids", lambda root: scans.append(1) or real(root))
    clock = Clock()
    loop = make_loop(archive_root, archive_all=False, clock=clock)
    for i in range(20):  # a chatty private chat that is not archived
        loop.handle_event(event(msg(i + 1, 4, "x", ALICE), chat_id=OTHER))
    assert len(scans) == 1 and loop.stats.ignored == 20
    clock.now += watch.FOLDER_TTL + 1
    (archive_root / f"New__{OTHER}").mkdir(parents=True)  # archived meanwhile: noticed after TTL
    loop.handle_event(event(msg(99, 4, "y", ALICE), chat_id=OTHER))
    assert len(scans) == 2 and loop.stats.messages_archived == 1


def test_sender_name_lookup_is_remembered_for_the_process(archive_root, fake_line):
    fake_line.scenario(
        [
            rule(
                prefix=["contacts", "--mid"],
                stdout=[
                    {
                        "mid": ALICE,
                        "effectiveDisplayName": "Alice",
                        "displayName": "Alice",
                        "status": "resolved",
                    }
                ],
            )
        ]
    )
    notifier = RecordingNotifier()
    loop = make_loop(archive_root, archive_all=False, vip={CHAT: "Team"}, notifier=notifier)
    for i in range(3):  # three messages from one sender in an unarchived VIP chat
        loop.handle_event(event(msg(i + 1, 4, f"m{i}", ALICE)))
    assert [b for _t, b in notifier.shown] == ["Alice: m0", "Alice: m1", "Alice: m2"]
    asked = [a for a in fake_line.argv_calls() if a[:1] == ["contacts"]]
    assert len(asked) == 1
    assert not archive_root.exists()


def named_chat(archive_root, sender=ALICE, name="Alice"):
    """A chat that is archived, named, and whose sender is known: nothing needs `line`."""
    folder = archive_root / f"Family__{CHAT}"
    folder.mkdir(parents=True)
    store.write_json(folder / "state.json", {**store.new_state(CHAT), "name": "Family"})
    store.write_json(
        archive_root / "contacts.json",
        {"schema": 1, "names": {sender: {"name": name, "ts": 4_000_000_000_000}}},
    )
    return folder


def test_plain_text_messages_cause_no_line_calls_and_rewrite_messages_md(archive_root, fake_line):
    fake_line.scenario([])
    folder = named_chat(archive_root)
    loop = make_loop(archive_root, archive_all=False, settle=0.0)
    for i in range(3):
        loop.handle_event(event(msg(i + 1, 4 + i, f"plain text {i}", ALICE)))
    assert loop.flush_due()
    loop.flush()
    assert loop.test_syncer.calls == [] and fake_line.calls() == []  # the session stays free
    assert loop.stats.local_renders == 1 and loop.stats.messages_archived == 3
    md = (folder / "messages.md").read_text(encoding="utf-8")
    assert "plain text 0" in md and "plain text 2" in md and "**Alice**" in md
    assert not loop.pending()
    state = store.read_state(folder / "state.json", CHAT)
    assert state["newest_message_id"] == "3"


def test_attachment_needs_a_full_sync_but_not_when_downloads_are_off(archive_root):
    named_chat(archive_root)
    photo = event(att_msg(5, 5))
    loop = make_loop(archive_root, archive_all=False, settle=0.0)
    loop.handle_event(photo)
    loop.flush()
    assert loop.test_syncer.calls == [CHAT]  # LINE expires attachments: download now

    off = make_loop(archive_root, archive_all=False, settle=0.0, download_types=())
    off.handle_event(event(att_msg(6, 6)))
    off.flush()
    assert off.test_syncer.calls == [] and off.stats.local_renders == 1


def test_unknown_sender_or_unnamed_chat_triggers_one_sync_then_local(archive_root):
    folder = archive_root / CHAT  # bare-ID folder: the chat has no name yet
    folder.mkdir(parents=True)
    loop = make_loop(archive_root, archive_all=False, settle=0.0)
    loop.handle_event(event(msg(1, 4, "first", ALICE)))
    loop.flush()
    assert loop.test_syncer.calls == [CHAT]
    loop.test_syncer.calls.clear()
    # the (fake) sync did not name anything, but the same chat/sender is not asked for twice
    loop.handle_event(event(msg(2, 5, "second", ALICE)))
    loop.flush()
    assert loop.test_syncer.calls == [] and loop.stats.local_renders == 1


def test_resync_still_runs_full_syncs(archive_root):
    named_chat(archive_root)
    loop = make_loop(archive_root, archive_all=False, settle=0.0)
    loop.handle_event({"event": "resync_required", "revision": "5"})
    loop.flush()
    assert loop.test_syncer.calls == [CHAT]


def att_msg(mid, minutes):
    item = msg(mid, minutes, "", ALICE, content_type=1, status="attachment")
    return item


# ------------------------------------------------------------------ security follow-ups


def test_powershell_command_does_not_bypass_the_execution_policy():
    cmd = watch.powershell_command()
    assert "-EncodedCommand" in cmd and "-NoProfile" in cmd and "-NonInteractive" in cmd
    assert "-ExecutionPolicy" not in cmd and "Bypass" not in cmd


def test_toast_powershell_gets_a_minimal_environment(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_secret")
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setenv("PATH", "/some/bin")
    seen = []

    def run(cmd, **kwargs):
        seen.append(kwargs["env"])
        return Completed(0)

    assert watch.Notifier(windows=True, run=run, emit=lambda _m: None).notify("T", "B") is True
    (env,) = seen
    assert "ANTHROPIC_API_KEY" not in env and "GITHUB_TOKEN" not in env
    assert not any("secret" in v for v in env.values())
    assert env["LINE_SKILL_TOAST_TITLE"] == "T" and env["LINE_SKILL_TOAST_BODY"] == "B"
    assert env.get("PATH") == "/some/bin"
    assert {k.upper() for k in env} <= watch.TOAST_ENV_KEYS | {
        "LINE_SKILL_TOAST_TITLE",
        "LINE_SKILL_TOAST_BODY",
    }
    assert any(k.upper() == "SYSTEMROOT" for k in env)  # what PowerShell needs is still there


def test_max_restarts_has_a_finite_default(archive_root, monkeypatch):
    assert watch.build_parser().parse_args([]).max_restarts == watch.DEFAULT_MAX_RESTARTS == 10
    assert "10" in watch.build_parser().format_help()
    clock = Clock()
    monkeypatch.setattr(watch, "_sleep", clock.sleep)
    loop = make_loop(archive_root, clock=clock)
    crash = [FakeProc([], "line: dial tcp: i/o timeout", 1) for _ in range(40)]
    reason, error = loop.run(proc_factory(*crash))  # the default cap ends a crash loop
    assert reason == "gave_up" and loop.stats.restarts == watch.DEFAULT_MAX_RESTARTS
    assert error["kind"] == "network"


class StableProc(FakeProc):
    """A run that lasts longer than STABLE_AFTER before failing."""

    def __init__(self, clock, **kw):
        super().__init__(**kw)
        self._clock = clock

    def wait(self, timeout=None):
        self._clock.now += watch.STABLE_AFTER + 1
        return self.code


def test_a_long_stable_run_resets_the_failure_count(archive_root, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(watch, "_sleep", clock.sleep)
    loop = make_loop(archive_root, clock=clock)
    fail = "line: dial tcp: i/o timeout"
    procs = [
        FakeProc([], fail, 1),  # fast failure 1
        StableProc(clock, stderr=fail, code=1),  # ran a long time: count starts over
        FakeProc([], fail, 1),  # fast failure 1 again
        FakeProc([], fail, 1),  # fast failure 2 -> gives up (max_restarts=2)
        FakeProc([], fail, 1),
    ]
    start = proc_factory(*procs)
    reason, _ = loop.run(start, max_restarts=2)
    assert reason == "gave_up" and len(start.remaining) == 1  # four processes were started
    assert loop.stats.restarts == 3


def test_archived_chat_ids_ignores_a_chat_named_like_another_chats_id(archive_root):
    (archive_root / f"Family__{CHAT}").mkdir(parents=True)
    own = "R" + "Z" * 43
    (archive_root / store.folder_name(own, CHAT)).mkdir()  # "<CHAT>__<own>": name = CHAT's ID
    assert sorted(watch.archived_chat_ids(archive_root)) == sorted([CHAT, own])
    loop = make_loop(archive_root, archive_all=False)
    assert loop.archives(CHAT) and loop.archives(own)
    gone = "C" + "Y" * 43
    assert not loop.archives(gone)


def test_local_render_labels_old_and_new_own_messages_as_me(archive_root, fake_line):
    """The login changed since the last sync: state.json still holds the old self_mid (BOB)."""
    fake_line.scenario([])
    folder = named_chat(archive_root)
    state = {**store.new_state(CHAT), "name": "Family", "self_mid": BOB}
    store.write_json(folder / "state.json", state)
    store.write_jsonl(
        folder / "messages.jsonl",
        [msg(1, 0, "old mine", BOB), msg(2, 1, "new mine", ME), msg(3, 2, "hers", ALICE)],
    )
    config, _ = load_config_safe()
    for live in (ME, None):  # None: whoami failed at start; the remembered IDs still count
        assert watch.render_local(config, CHAT, live, datetime.now(UTC))
        md = (folder / "messages.md").read_text(encoding="utf-8")
        assert "**Me**: old mine" in md and "**Me**: new mine" in md and "**Alice**: hers" in md
    state = store.read_state(folder / "state.json", CHAT)
    assert state["self_mid"] == ME and state["former_self_mids"] == [BOB]


def test_an_unknown_own_id_is_asked_for_again_and_fixes_old_renders(archive_root):
    """R2: `whoami` failed at start, so the new own ID was rendered as somebody else."""
    folder = named_chat(archive_root, sender=ME, name="Owner")
    state = {**store.new_state(CHAT), "name": "Family", "self_mid": BOB}
    store.write_json(folder / "state.json", state)
    loop = make_loop(archive_root, archive_all=False, settle=0.0, self_mid=None)

    def rendered():
        loop.flush()
        return (folder / "messages.md").read_text(encoding="utf-8")

    loop.handle_event(event(msg(1, 4, "new mine", ME)))
    assert "**Me**: new mine" not in rendered() and loop.test_syncer.asked == 1
    loop.handle_event(event(msg(2, 5, "more", ME)))
    rendered()
    assert loop.test_syncer.asked == 1  # not at every flush
    loop.test_syncer.live_mid = ME
    loop.test_clock.sleep(watch.NAME_RETRY)
    assert loop.flush_due()  # without waiting for another message
    assert "**Me**: new mine" in rendered() and loop.self_mid == ME
    assert not loop.pending() and not loop.flush_due()


def test_a_full_sync_without_an_own_id_is_corrected_too(archive_root, fake_line):
    """`whoami` failed at start and during the initial sync of a chat never synced before."""
    archive_root.mkdir()
    folder = archive_root / f"Family__{CHAT}"
    folder.mkdir()
    window = messages_rule([msg(1, 0, "mine", ME), msg(2, 1, "hers", ALICE)])
    config, _ = load_config_safe()
    offline = rule(["whoami", "--json"], exit=1, stderr="line: dial tcp: i/o timeout")
    fake_line.scenario(base_rules(offline, window))
    options = watch.Options(types=(), max_bytes=1, download=False)
    syncer = watch.Syncer(config=config, options=options)
    loop = make_loop(
        archive_root, syncer=syncer, archive_all=False, initial_sync=True, settle=0.0, self_mid=None
    )
    loop.flush()
    assert loop.stats.chats_synced == 1
    assert "**Me**: mine" not in (folder / "messages.md").read_text(encoding="utf-8")
    assert not loop.flush_due()

    fake_line.scenario(base_rules(window))
    loop.test_clock.sleep(watch.NAME_RETRY)
    assert loop.flush_due()  # without waiting for another message
    loop.flush()
    assert "**Me**: mine" in (folder / "messages.md").read_text(encoding="utf-8")
    assert loop.stats.chats_synced == 1 and not loop.pending() and not loop.flush_due()


def test_a_sync_that_lost_the_known_own_id_is_rendered_again(archive_root):
    """The watcher knows the ID, only the sync's own `whoami` failed."""
    folder = named_chat(archive_root, sender=ME, name="Owner")
    store.write_jsonl(folder / "messages.jsonl", [msg(1, 0, "mine", ME)])
    loop = make_loop(archive_root, archive_all=False, initial_sync=True, settle=0.0)
    loop.test_syncer.self_error = "network"
    loop.flush()
    assert loop.stats.chats_synced == 1 and loop.render_only == {CHAT}
    loop.test_syncer.self_error = None
    loop.flush()
    assert not loop.pending() and loop.stats.chats_synced == 1
    assert "**Me**: mine" in (folder / "messages.md").read_text(encoding="utf-8")


def test_an_empty_chat_is_not_synced_again_and_again(archive_root, fake_line):
    """Own ID known, `whoami` failing inside the sync, and a folder LINE has no messages for."""
    archive_root.mkdir()
    (archive_root / f"Family__{CHAT}").mkdir()  # no messages.jsonl, and none will be written
    config, _ = load_config_safe()
    offline = rule(["whoami", "--json"], exit=1, stderr="line: dial tcp: i/o timeout")
    fake_line.scenario(base_rules(offline, messages_rule([])))
    options = watch.Options(types=(), max_bytes=1, download=False)
    loop = make_loop(
        archive_root,
        syncer=watch.Syncer(config=config, options=options),
        archive_all=False,
        initial_sync=True,
        settle=0.0,
    )
    loop.make_syncer = lambda: watch.Syncer(config=config, options=options)
    for _ in range(4):
        loop.flush()
        loop.test_clock.sleep(5)
    assert loop.stats.chats_synced == 1 and not loop.pending()


def test_correcting_own_messages_does_not_bring_back_a_deleted_folder(archive_root):
    folder = named_chat(archive_root)
    loop = make_loop(archive_root, archive_all=False, initial_sync=True, self_mid=None)
    loop.test_syncer.self_error = "network"
    loop.flush()
    for path in folder.iterdir():
        path.unlink()
    folder.rmdir()
    loop.test_syncer.live_mid = ME
    loop.test_clock.sleep(watch.NAME_RETRY)
    calls = list(loop.test_syncer.calls)
    loop.flush()
    assert loop.self_mid == ME and loop.test_syncer.calls == calls


def test_main_reports_settings_it_could_not_use(fake_line, archive_root, capsys):
    path = config_path()
    path.parent.mkdir(parents=True)
    fake_line.scenario(watch_rules(exit=1, stderr=WATCHER_RUNNING))
    for text, needle in (
        ('archive_rot = "/x"\n', "unknown key `archive_rot`"),
        ("not toml [", "not valid TOML"),
    ):
        path.write_text(text, encoding="utf-8")
        watch.main(["--no-initial-sync"])
        streams = capsys.readouterr()
        (warning,) = json.loads(streams.out)["warnings"]
        assert needle in warning and needle in streams.err


def test_missing_files_survive_rendering_and_never_cause_a_resync(archive_root, fake_line):
    folder = named_chat(archive_root)
    store.write_jsonl(folder / "messages.jsonl", [aged(att(11, 0), 3), aged(att(12, 0), 40)])
    fake_line.scenario(base_rules(download_rule(11), messages_rule([aged(msg(90, 0), 0)])))
    config, _ = load_config_safe()

    def loop_with(download):
        options = watch.Options(types=config.download_types, max_bytes=10**6, download=download)
        syncer = watch.Syncer(config=config, options=options)
        return make_loop(
            archive_root,
            syncer=syncer,
            archive_all=False,
            initial_sync=True,
            settle=0.0,
            download_types=config.download_types if download else (),
        )

    def reasons():
        failed = store.read_state(folder / "state.json", CHAT)["failed_files"]
        return {k: v["reason"] for k, v in failed.items()}

    loop = loop_with(download=False)
    loop.flush()
    assert reasons() == {"11": "no_download", "12": "aged_out"} and downloads(fake_line) == []
    loop.handle_event(event(aged(msg(91, 0, "plain"), 0)))
    loop.flush()
    assert loop.stats.local_renders == 1 and loop.stats.chats_synced == 1
    assert reasons() == {"11": "no_download", "12": "aged_out"}
    assert "[Image] not downloaded yet" in (folder / "messages.md").read_text(encoding="utf-8")
    assert not loop.pending() and not loop.flush_due()

    loop = loop_with(download=True)  # its first full sync catches up
    for _ in range(3):
        loop.flush()
        loop.test_clock.sleep(5)
    assert downloads(fake_line) == ["11"] and reasons() == {"12": "aged_out"}
    assert loop.stats.chats_synced == 1 and not loop.pending() and not loop.flush_due()


def catch_up_loop(archive_root, fake_line, count=5):
    """A watcher (downloads on) for one archived chat with `count` photos an earlier sync left."""
    folder = named_chat(archive_root)
    photos = [aged(att(11 + i, 0), 9 - i / 10) for i in range(count)]
    store.write_jsonl(folder / "messages.jsonl", photos)
    rules = [download_rule(p["id"]) for p in photos]
    fresh = aged(att(80, 0), 0)
    fake_line.scenario(
        base_rules(*rules, download_rule(80), messages_rule([aged(msg(90, 0), 0.1), fresh]))
    )
    config, _ = load_config_safe()
    options = watch.Options(types=config.download_types, max_bytes=10**6)
    loop = make_loop(archive_root, initial_sync=True, settle=0.0, archive_all=False)
    loop.make_syncer = lambda: watch.Syncer(config=config, options=options)
    loop.said = []
    loop.emit = loop.said.append
    return loop, folder, fresh


def test_the_watcher_catches_up_in_small_steps(archive_root, fake_line, no_waiting):
    loop, folder, _ = catch_up_loop(archive_root, fake_line, count=5)
    store.append_jsonl(folder / "messages.jsonl", [aged(att(80, 0), 0)])
    loop.archiver.forget(CHAT)
    loop.flush()
    assert downloads(fake_line) == ["11", "12", "13"]
    assert no_waiting == [watch.CHAT_PAUSE] * 2  # a `send` can get in between
    (warning,) = [line for line in loop.said if "3 attachment(s) not saved yet (3 queued)" in line]
    assert media.RETENTION in warning
    assert not loop.pending() and not loop.flush_due()  # events and notifications come first

    # plain text only re-renders the chat, but the rest is fetched all the same
    loop.handle_event(event(aged(msg(91, 0, "plain"), 0)))
    loop.flush()
    assert loop.stats.local_renders == 1 and len(downloads(fake_line)) == 3
    loop.test_clock.sleep(watch.CATCH_UP_EVERY)
    assert loop.flush_due()
    loop.flush()
    assert downloads(fake_line)[3:] == ["14", "15", "80"] and loop.stats.chats_synced == 1
    assert store.read_state(folder / "state.json", CHAT)["failed_files"] == {}
    assert "plain" in (folder / "messages.md").read_text(encoding="utf-8")
    loop.test_clock.sleep(10 * watch.CATCH_UP_EVERY)
    assert not loop.flush_due()  # finished: no loop


def test_a_photo_that_just_arrived_comes_before_the_backlog(archive_root, fake_line):
    loop, _, fresh = catch_up_loop(archive_root, fake_line)
    loop.handle_event(event(fresh))
    loop.flush()
    assert downloads(fake_line) == ["80", "11", "12", "13"]


def test_ctrl_c_saves_new_messages_without_starting_a_catch_up(archive_root, fake_line):
    loop, folder, fresh = catch_up_loop(archive_root, fake_line)

    def interrupted(raw):
        loop.handle_event(event(fresh))
        raise KeyboardInterrupt

    loop.handle_line = interrupted
    reason, _ = loop.run(proc_factory(FakeProc([event(fresh)], hang=True)))
    assert reason == "interrupted" and downloads(fake_line) == ["80"]
    state = store.read_state(folder / "state.json", CHAT)
    assert state["failed_files"]["11"]["reason"] == "queued" and store.UNREPORTED not in state


def test_a_folder_deleted_before_the_next_step_is_not_recreated(archive_root, fake_line):
    loop, folder, _ = catch_up_loop(archive_root, fake_line)
    loop.flush()
    before = downloads(fake_line)
    shutil.rmtree(folder)
    loop.test_clock.sleep(watch.CATCH_UP_EVERY)
    assert loop.flush_due()
    loop.flush()
    assert downloads(fake_line) == before and not folder.exists() and not loop.flush_due()


@pytest.mark.parametrize("moment", ["before", "during", "after"])
@pytest.mark.parametrize("own", [False, True])  # the backlog, or a new message's own attachment
def test_a_folder_deleted_during_a_download_does_not_come_back(
    archive_root, fake_line, monkeypatch, moment, own
):
    loop, folder, fresh = catch_up_loop(archive_root, fake_line)
    if own:
        loop.handle_event(event(fresh))
    else:
        loop.flush()
        loop.test_clock.sleep(watch.CATCH_UP_EVERY)
    real, asked = media.download_attachment, []

    def download(chat_id, record, *args, **kwargs):
        asked.append(record["id"])
        if moment == "before":
            shutil.rmtree(folder)
        result = real(chat_id, record, *args, **kwargs)
        if moment == "during":
            shutil.rmtree(folder)
            result = media.DownloadResult(False, reason="error", kind="missing_output")
        elif moment == "after":
            shutil.rmtree(folder)
        return result

    monkeypatch.setattr(media, "download_attachment", download)
    loop.flush()
    assert asked == ["80" if own else "14"] and not folder.exists()
    assert not any("trying again" in line for line in loop.said)  # no error of the other chats
    loop.handle_event(event(aged(msg(91, 0, "after the deletion"), 0)))
    for _ in range(3):
        loop.test_clock.sleep(watch.CATCH_UP_EVERY)
        loop.flush()
    assert len(asked) == 1 and list(archive_root.glob(f"*{CHAT}*")) == []
    assert not loop.flush_due()


def test_a_folder_deleted_during_the_downloads_of_another_chat_does_not_come_back(archive_root):
    folders = [archive_root / f"{name}__{chat}" for name, chat in (("A", CHAT), ("B", OTHER))]
    for folder in folders:
        folder.mkdir(parents=True)
    syncer = FakeSyncer()
    loop = make_loop(archive_root, syncer=syncer, archive_all=False, initial_sync=True, settle=0.0)
    real = syncer.sync_chat

    def sync_chat(chat_id):  # takes minutes; the user deletes the other folder meanwhile
        shutil.rmtree(folders[1] if chat_id == CHAT else folders[0])
        return real(chat_id)

    syncer.sync_chat = sync_chat
    loop.flush()
    assert len(syncer.calls) == 1 and not loop.pending()


@pytest.mark.parametrize("paused", [False, True])  # a step with and without a download
def test_a_step_keeps_the_unreported_messages_of_a_killed_sync(archive_root, fake_line, paused):
    loop, folder, _ = catch_up_loop(archive_root, fake_line, count=4)
    loop.flush()
    path = folder / "state.json"
    state = store.read_state(path, CHAT)
    state[store.UNREPORTED] = ["500", "90"]  # 90 was in the watcher's own sync
    if paused:
        state["failed_files"]["14"] = {"reason": "error", "tries": 2, "at": aged_iso(1)}
    store.write_json(path, state)
    loop.test_clock.sleep(watch.CATCH_UP_EVERY)
    loop.flush()
    assert len(downloads(fake_line)) == (4 if paused else 5)
    assert store.read_state(path, CHAT)[store.UNREPORTED] == ["500"]


def test_an_outage_delays_the_next_step(archive_root, fake_line):
    loop, _, _ = catch_up_loop(archive_root, fake_line, count=2)
    offline = rule(prefix=["download"], exit=1, stderr="line: dial tcp: i/o timeout")
    fake_line.scenario(base_rules(offline, messages_rule([aged(msg(90, 0), 0)])))
    loop.flush()
    loop.test_clock.sleep(watch.CATCH_UP_EVERY)
    assert not loop.flush_due() and len(downloads(fake_line)) == 1
    loop.test_clock.sleep(watch.CATCH_UP_RETRY)
    assert loop.flush_due()
    fake_line.scenario(base_rules(download_rule(11), download_rule(12)))
    loop.flush()  # both are fetched, also the one that met the outage
    assert downloads(fake_line) == ["12", "11"] and not loop.flush_due()


@pytest.mark.parametrize(
    ("stderr", "kind"),
    [
        ("line: secure storage is locked", "storage_unavailable"),
        ("line: no saved LINE session; run line login", "not_logged_in"),
    ],
)
def test_the_backlog_survives_a_login_or_storage_error(archive_root, fake_line, stderr, kind):
    loop, folder, _ = catch_up_loop(archive_root, fake_line, count=5)
    working = base_rules(*[download_rule(11 + i) for i in range(5)])
    code = 69 if kind == "storage_unavailable" else 1
    broken = rule(prefix=["download"], exit=code, stderr=stderr)
    fake_line.scenario(base_rules(broken, messages_rule([aged(msg(90, 0), 0)])))
    loop.flush()
    assert downloads(fake_line) == ["11"]
    assert any(kind in line and "10 minutes" in line for line in loop.said)
    fake_line.scenario(working)
    loop.test_clock.sleep(watch.CATCH_UP_EVERY)
    assert not loop.flush_due()
    loop.test_clock.sleep(watch.CATCH_UP_RETRY)
    for _ in range(2):
        assert loop.flush_due()
        loop.flush()
        loop.test_clock.sleep(watch.CATCH_UP_EVERY)
    assert downloads(fake_line) == ["11", "12", "13", "14", "15"] and not loop.flush_due()
    assert store.read_state(folder / "state.json", CHAT)["failed_files"] == {}


def test_a_video_line_is_still_processing_is_tried_again(archive_root, fake_line):
    loop, folder, fresh = catch_up_loop(archive_root, fake_line, count=0)
    processing = "line: LINE is still processing this attachment; try again later"
    window = messages_rule([aged(msg(90, 0), 0.1), fresh])
    broken = rule(prefix=["download"], exit=1, stderr=processing)
    fake_line.scenario(base_rules(broken, window))
    loop.handle_event(event(fresh))
    for _ in range(30):  # half an hour, without any other message
        if loop.flush_due():
            loop.flush()
        loop.test_clock.sleep(watch.CATCH_UP_EVERY)
    assert downloads(fake_line) == ["80", "80"]  # one free retry, then it waits 6 hours

    path = folder / "state.json"
    state = store.read_state(path, CHAT)
    assert state["failed_files"]["80"]["tries"] == 2
    state["failed_files"]["80"]["at"] = aged_iso(7)
    store.write_json(path, state)
    fake_line.scenario(base_rules(download_rule(80)))
    loop.flush()
    assert downloads(fake_line) == ["80"] and loop.stats.chats_synced == 1
    loop.test_clock.sleep(watch.CATCH_UP_EVERY)
    assert not loop.flush_due()


def test_a_message_that_is_not_found_is_asked_for_once(archive_root, fake_line):
    loop, _, fresh = catch_up_loop(archive_root, fake_line, count=0)
    gone = "line: Message was not found in available history of the selected chat (300 messages)."
    broken = rule(prefix=["download"], exit=1, stderr=gone)
    fake_line.scenario(base_rules(broken, messages_rule([aged(msg(90, 0), 0.1), fresh])))
    loop.handle_event(event(fresh))
    for _ in range(5):
        loop.flush()
        loop.test_clock.sleep(watch.CATCH_UP_EVERY)
    assert downloads(fake_line) == ["80"] and not loop.flush_due()


def aged_iso(hours):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours * 3600))


def test_a_late_step_uses_its_own_time(archive_root, fake_line):
    loop, folder, _ = catch_up_loop(archive_root, fake_line, count=4)
    loop.flush()
    (job,) = loop._catching_up.later
    job.now -= timedelta(hours=9)  # the full sync was 9 hours ago ...
    path = folder / "state.json"
    later = "2099-01-01T00:00:00Z"  # ... and another one has run since
    store.write_json(path, {**store.read_state(path, CHAT), "last_sync_at": later})
    broken = rule(prefix=["download"], exit=1, stderr="line: LINE command deadline exceeded")
    fake_line.scenario(base_rules(broken))
    loop.test_clock.sleep(watch.CATCH_UP_EVERY)
    loop.flush()
    state = store.read_state(path, CHAT)
    assert state["failed_files"]["14"]["at"] >= aged_iso(1)
    assert state["last_sync_at"] == later


def test_new_photos_that_meet_an_outage_are_fetched_later(archive_root, fake_line):
    loop, folder, fresh = catch_up_loop(archive_root, fake_line, count=1)
    newer = aged(att(81, 0), 0)
    window = messages_rule([aged(msg(90, 0), 0.1), fresh, newer])
    busy = "line: another line command is using the session"
    offline = rule(prefix=["download"], exit=75, stderr=busy)
    fake_line.scenario(base_rules(offline, window))
    loop.handle_event(event(fresh))
    loop.handle_event(event(newer))
    loop.flush()
    assert set(downloads(fake_line)) == {"80"}
    fake_line.scenario(base_rules(*[download_rule(i) for i in (11, 80, 81)]))
    loop.test_clock.sleep(watch.CATCH_UP_RETRY)
    loop.flush()
    assert sorted(downloads(fake_line)) == ["11", "80", "81"] and not loop.flush_due()
    assert store.read_state(folder / "state.json", CHAT)["failed_files"] == {}


def test_a_local_render_says_not_downloaded_yet(archive_root, fake_line):
    folder = named_chat(archive_root)
    store.write_jsonl(folder / "messages.jsonl", [aged(att(11, 0), 1)])
    loop = make_loop(archive_root, archive_all=False, download_types=())
    loop.handle_event(event(aged(att(12, 0), 0)))
    loop.flush()
    assert loop.stats.local_renders == 1
    assert (folder / "messages.md").read_text(encoding="utf-8").count("not downloaded yet") == 2
