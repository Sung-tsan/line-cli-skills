"""Preview and single-use plan of `lineq.py run -- send` (linecore/sendplan.py)."""

import ast
import hashlib
import io
import json
import os
import stat
import sys
import time

import pytest

from . import helpers
from .helpers import GID, IS_WINDOWS, NOT_LOGGED_IN, SCRIPTS, UID, load_script, resp, rule

lineq = load_script("lineq")
broadcast = load_script("broadcast")
sendplan = lineq.sendplan

ALICE_MID = "u" + "1" * 32
BOB_MID = "u" + "2" * 32
SENT = {"id": "m1", "chat_id": UID, "encrypted": True}


def contact_rule(name="Alice", **kw):
    row = {"mid": UID, "effectiveDisplayName": name, "status": "resolved"}
    return rule(["contacts", "--mid", UID, "--json"], **{"stdout": [row], **kw})


def members_rule(**kw):
    data = {
        "chat": {"id": GID, "name": "Team", "name_status": "resolved"},
        "members": [
            {"mid": ALICE_MID, "name": "Alice Chen", "name_status": "resolved"},
            {"mid": BOB_MID, "name": None, "name_status": "unavailable"},
        ],
    }
    return rule(["members", GID, "--json"], **{"stdout": data, **kw})


@pytest.fixture
def line(fake_line):
    fake_line.scenario([contact_rule(), members_rule(), rule(prefix=["send"], stdout=SENT)])
    return fake_line


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(lineq.runner, "_sleep", lambda s: None)


@pytest.fixture
def go(monkeypatch, capsys):
    """Run `lineq.py run [opts] -- send ...` in process: (exit code, JSON)."""

    def run(line_args, *opts, stdin=None):
        data = stdin.encode("utf-8") if isinstance(stdin, str) else stdin or b""
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
        code = lineq.main(["run", *opts, "--", *line_args])
        return code, json.loads(capsys.readouterr().out)

    return run


def sends(fake_line):
    return [c for c in fake_line.calls() if "send" in c["args"][:2]]


def markers():
    folder = sendplan.used_plans_dir()
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


TEXT = ["send", UID, "--stdin", "--json"]


# ---------------------------------------------------------------- dry run


def test_dry_run_previews_and_never_calls_send(line, go):
    code, out = go(TEXT, stdin="哈囉 😀")
    assert code == 3 and out["ok"] is False and out["sent"] is False
    assert out["mode"] == "dry_run" and out["error"]["kind"] == "confirmation_required"
    assert sendplan.PLAN.fullmatch(out["plan"]) and out["warnings"] == []
    preview = out["preview"]
    assert preview["chat"] == {
        "id": UID,
        "type": "direct",
        "name": "Alice",
        "name_status": "resolved",
        "name_source": "line",
    }
    assert preview["text"]["content"] == "哈囉 😀" and preview["text"]["utf16_units"] == 5
    assert preview["require_e2ee"] is True and preview["attachment"] is None
    for shown in ("Alice", UID, "哈囉 😀"):
        assert shown in preview["display"]
    assert sends(line) == [] and markers() == []
    assert all(argv[0] == "--read-only" for argv in line.raw_argv_calls())


def test_two_dry_runs_of_the_same_text_give_different_plans(line, go):
    first = go(TEXT, stdin="OK")[1]["plan"]
    second = go(TEXT, stdin="OK")[1]["plan"]
    assert first != second
    # both approvals are valid, each once: the user can say "OK" twice
    assert go(TEXT, "--yes", "--plan", first, stdin="OK")[0] == 0
    assert go(TEXT, "--yes", "--plan", second, stdin="OK")[0] == 0
    assert len(sends(line)) == 2


# ---------------------------------------------------------------- apply


def test_matching_plan_sends_exactly_once_with_the_rebuilt_argv(line, go):
    plan = go(TEXT, stdin="哈囉\n")[1]["plan"]
    before = len(line.calls())
    code, out = go(TEXT, "--yes", "--plan", plan, stdin="哈囉\n")
    assert code == 0 and out["ok"] and out["data"] == SENT and out["plan"] == plan
    (call,) = line.calls()[before:]  # no lookups on apply: the send is the only `line` call
    assert call["args"] == ["send", UID, "--stdin", "--json", "--require-e2ee"]
    assert call["stdin"] == "哈囉\n"
    assert markers() == [plan]


def test_every_option_reaches_line_in_canonical_form(line, go):
    raw = json.dumps([{"end": 6, "mid": ALICE_MID, "start": 0}, {"start": 7, "end": 11, "all": 1}])
    raw = raw.replace('"all": 1', '"all": true')
    args = ["send", "--text=@Alice @All", "-mentions", raw, f"id:{GID}", "--reply-to", "77"]
    args += ["--timeout", "30s", "--show-ids"]
    line.scenario(
        [
            members_rule(),
            rule(prefix=["messages"], stdout=[]),
            rule(prefix=["send"], stdout=SENT),
        ]
    )
    plan = go(args, "--allow-non-e2ee")[1]["plan"]
    assert go(args, "--allow-non-e2ee", "--yes", "--plan", plan)[0] == 0
    (call,) = sends(line)
    canonical = f'[{{"start":0,"end":6,"mid":"{ALICE_MID}"}},{{"start":7,"end":11,"all":true}}]'
    assert call["args"] == [
        *("send", GID, "--stdin", "--reply-to", "77", "--mentions", canonical),
        *("--timeout", "30s", "--show-ids", "--json"),
    ]
    assert call["stdin"] == "@Alice @All"


def test_same_plan_twice_sends_once(line, go):
    plan = go(TEXT, stdin="OK")[1]["plan"]
    assert go(TEXT, "--yes", "--plan", plan, stdin="OK")[0] == 0
    before = len(line.calls())
    code, out = go(TEXT, "--yes", "--plan", plan, stdin="OK")
    assert code == 3 and out["error"]["kind"] == "plan_used" and out["sent"] is False
    assert "may have been delivered" in out["error"]["message"]
    assert len(line.calls()) == before and len(sends(line)) == 1


@pytest.mark.parametrize("opts", [["--yes"], ["--plan", "00000000-000000000000"]])
def test_yes_and_plan_only_work_together(line, go, monkeypatch, opts):
    monkeypatch.setattr(sendplan, "read_stdin_text", lambda: pytest.fail("stdin was read"))
    code, out = go(TEXT, *opts, stdin="hi")
    assert code == 2 and out["error"]["kind"] == "usage" and "--plan" in out["error"]["message"]
    assert line.calls() == [] and markers() == []


@pytest.mark.parametrize("args", [["chats", "--json"], ["react", UID, "--message", "1"]])
def test_plan_is_refused_for_other_commands(line, go, args):
    code, out = go(args, "--yes", "--plan", "00000000-000000000000")
    assert code == 2 and out["error"]["kind"] == "usage" and line.calls() == []


MENTION = [{"start": 0, "end": 2, "mid": ALICE_MID}]


@pytest.mark.parametrize(
    ("args", "stdin", "opts"),
    [
        (["send", "C" + "D" * 43], "hi all\n", []),
        (None, "hi alL\n", []),
        (None, "hi all", []),  # one trailing newline less
        (None, "hi all\n\n", []),
        (None, "hi all\r\n", []),
        (["--reply-to", "78"], "hi all\n", []),
        (["--reply-to", ""], "hi all\n", []),
        (["--mentions", json.dumps([{**MENTION[0], "end": 3}])], "hi all\n", []),
        (["--mentions", json.dumps([{**MENTION[0], "mid": BOB_MID}])], "hi all\n", []),
        (["--mentions", ""], "hi all\n", []),
        (None, "hi all\n", ["--allow-non-e2ee"]),
    ],
)
def test_any_difference_is_refused_before_calling_line(line, go, args, stdin, opts):
    def build(change=None):
        parts = {"--reply-to": "77", "--mentions": json.dumps(MENTION)}
        chat = GID
        if change and change[0] == "send":
            chat = change[1]
        elif change:
            parts[change[0]] = change[1]
        flags = [x for flag, value in parts.items() if value for x in (flag, value)]
        return ["send", chat, "--stdin", *flags]

    line.scenario(
        [members_rule(), rule(prefix=["messages"], stdout=[]), rule(prefix=["send"], stdout=SENT)]
    )
    plan = go(build(), stdin="hi all\n")[1]["plan"]
    before = len(line.calls())
    code, out = go(build(args), *opts, "--yes", "--plan", plan, stdin=stdin)
    assert code == 3 and out["error"]["kind"] == "plan_mismatch" and out["sent"] is False
    assert out["given_plan"] == plan and "plan" not in out
    assert len(line.calls()) == before and markers() == []
    # the approved request itself is still good
    assert go(build(), "--yes", "--plan", plan, stdin="hi all\n")[0] == 0


@pytest.mark.parametrize("plan", ["../../evil", "", "0123456789ab", "ABCDEF01-000000000000"])
def test_a_plan_of_another_shape_never_matches(line, go, plan):
    code, out = go(TEXT, "--yes", "--plan", plan, stdin="hi")
    assert code in (2, 3) and out["sent"] is False
    assert line.calls() == [] and markers() == []


def test_a_broadcast_plan_is_not_accepted(line, go):
    plan = broadcast.plan_hash([UID], broadcast.Message("hi", None))
    assert go(TEXT, "--yes", "--plan", plan, stdin="hi")[1]["error"]["kind"] == "plan_mismatch"


def test_what_line_does_not_receive_is_not_part_of_the_plan(line, go):
    plan = go(TEXT, stdin="hi")[1]["plan"]
    code, _ = go(["send", UID, "--text", "hi", "--timeout", "2m"], "--yes", "--plan", plan)
    assert code == 0 and len(sends(line)) == 1


# ---------------------------------------------------------------- the plan's lifetime


@pytest.fixture
def clock(monkeypatch):
    """The wall clock sendplan sees; tests move it by hand."""
    now = [1_800_000_000.9]
    monkeypatch.setattr(sendplan, "_now", lambda: now[0])
    return now


def test_an_unused_plan_expires_after_24_hours(line, go, clock):
    assert sendplan.PLAN_LIFETIME == 24 * 3600
    first = go(TEXT, stdin="hi")[1]
    assert "24 hours" in first["error"]["message"]
    second = go(TEXT, stdin="hi")[1]
    clock[0] += sendplan.PLAN_LIFETIME - 1
    assert go(TEXT, "--yes", "--plan", first["plan"], stdin="hi")[0] == 0
    before, used = len(line.calls()), markers()
    clock[0] += 2
    code, out = go(TEXT, "--yes", "--plan", second["plan"], stdin="hi")
    assert code == 3 and out["error"]["kind"] == "plan_expired" and out["sent"] is False
    assert "nothing was sent" in out["error"]["message"] and out["given_plan"] == second["plan"]
    assert len(line.calls()) == before and markers() == used
    # a new dry run is all it takes
    fresh = go(TEXT, stdin="hi")[1]["plan"]
    assert go(TEXT, "--yes", "--plan", fresh, stdin="hi")[0] == 0


def test_the_issue_time_is_bound_by_the_plan(line, go, clock):
    nonce, issued, digest = go(TEXT, stdin="hi")[1]["plan"].split("-")
    clock[0] += 2 * sendplan.PLAN_LIFETIME
    assert int(issued, 16) == 1_800_000_000
    for plan in (f"{nonce}-{int(clock[0]):08x}-{digest}", f"{nonce}-{digest}"):
        code, out = go(TEXT, "--yes", "--plan", plan, stdin="hi")
        assert code == 3 and out["error"]["kind"] == "plan_mismatch"
    assert sends(line) == [] and markers() == []


def test_a_plan_from_the_future_is_refused(line, go, clock):
    """The clock was set back: nobody can tell how old the plan is."""
    plan = go(TEXT, stdin="hi")[1]["plan"]
    clock[0] -= sendplan.CLOCK_TOLERANCE + 5
    code, out = go(TEXT, "--yes", "--plan", plan, stdin="hi")
    assert code == 3 and out["error"]["kind"] == "plan_expired"
    assert "clock" in out["error"]["message"]
    assert sends(line) == [] and markers() == []
    clock[0] += 10  # a small correction is normal
    assert go(TEXT, "--yes", "--plan", plan, stdin="hi")[0] == 0


def test_an_old_used_plan_is_still_reported_as_used(line, go, clock):
    """Its attempt may have been delivered, which matters more than its age."""
    plan = go(TEXT, stdin="hi")[1]["plan"]
    go(TEXT, "--yes", "--plan", plan, stdin="hi")
    clock[0] += 2 * sendplan.PLAN_LIFETIME
    code, out = go(TEXT, "--yes", "--plan", plan, stdin="hi")
    assert code == 3 and out["error"]["kind"] == "plan_used" and len(sends(line)) == 1


# ---------------------------------------------------------------- the marker


def test_marker_write_failure_sends_nothing(line, go):
    plan = go(TEXT, stdin="hi")[1]["plan"]
    folder = sendplan.used_plans_dir()
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.write_text("a file where the folder belongs")
    code, out = go(TEXT, "--yes", "--plan", plan, stdin="hi")
    assert code == 1 and out["error"]["kind"] == "plan_not_recorded" and out["sent"] is False
    assert sends(line) == []


def test_marker_that_cannot_be_flushed_sends_nothing_and_uses_the_plan(line, go, monkeypatch):
    def full(fd):
        raise OSError(28, "No space left on device")

    plan = go(TEXT, stdin="hi")[1]["plan"]
    with monkeypatch.context() as patch:
        patch.setattr(sendplan.os, "fsync", full)
        assert go(TEXT, "--yes", "--plan", plan, stdin="hi")[0] == 1
    assert go(TEXT, "--yes", "--plan", plan, stdin="hi")[1]["error"]["kind"] == "plan_used"
    assert sends(line) == []


def test_marker_is_private_and_holds_no_chat_data(line, go):
    plan = go(TEXT, stdin="secret text")[1]["plan"]
    go(TEXT, "--yes", "--plan", plan, stdin="secret text")
    marker = sendplan.used_plans_dir() / plan
    content = marker.read_text(encoding="utf-8")
    assert UID not in content and "secret" not in content and len(content) == 21
    if not IS_WINDOWS:
        assert stat.S_IMODE(marker.stat().st_mode) == 0o600


def test_old_markers_are_never_cleaned_up(line, go):
    plan = go(TEXT, stdin="hi")[1]["plan"]
    go(TEXT, "--yes", "--plan", plan, stdin="hi")
    year_ago = time.time() - 365 * 24 * 3600
    os.utime(sendplan.used_plans_dir() / plan, (year_ago, year_ago))
    other = go(TEXT, stdin="hi")[1]["plan"]
    assert go(TEXT, "--yes", "--plan", other, stdin="hi")[0] == 0
    assert go(TEXT, "--yes", "--plan", plan, stdin="hi")[1]["error"]["kind"] == "plan_used"


@pytest.mark.parametrize(
    ("answer", "opts", "kind", "maybe"),
    [
        ({"sleep": 5}, ["--timeout", "0.5"], "timeout", True),
        ({"exit": 1, "stderr": "line: send did not return success"}, [], "error", True),
        ({"exit": 1, "stderr": "dial tcp: i/o timeout"}, [], "network", True),
        ({"exit": 75, "stderr": "another line command is using the session"}, [], "busy", False),
        ({"exit": 1, "stderr": "line: read-only mode is on"}, [], "read_only", False),
        (
            {
                "exit": 1,
                "stderr": "line: LINE rejected the recipient's Letter Sealing key (their device "
                "key may have changed); nothing was sent; retry line send",
            },
            [],
            "e2ee_receiver_key_rejected",
            False,
        ),
        (  # the same refusal without proof that nothing went out (line-cli client.go:581)
            {
                "exit": 1,
                "stderr": "line: LINE rejected the recipient's Letter Sealing key (their device "
                "key may have changed); inspect history before retrying: LINE request failed; "
                "check your connection and LINE account settings",
            },
            [],
            "error",
            True,
        ),
        (
            {
                "exit": 1,
                "stderr": "line: group membership changed during key registration; nothing was "
                "sent; retry line send",
            },
            [],
            "group_member_mismatch",
            False,
        ),
    ],
)
def test_failed_send_is_not_retried_and_uses_up_the_plan(line, go, answer, opts, kind, maybe):
    line.scenario([contact_rule(), rule(prefix=["send"], **answer)])
    plan = go(TEXT, stdin="hi")[1]["plan"]
    code, out = go(TEXT, "--yes", "--plan", plan, *opts, stdin="hi")
    assert code == 1 and out["error"]["kind"] == kind and out["error"]["retryable"] is False
    assert out["may_have_been_delivered"] is maybe and "new dry run" in out["message"]
    if maybe:
        assert "othing was sent" not in out["error"].get("hint", "")
    if kind == "timeout":
        assert "may have completed" in out["error"]["hint"]
    assert go(TEXT, "--yes", "--plan", plan, stdin="hi")[1]["error"]["kind"] == "plan_used"
    assert len(sends(line)) == 1


# ---------------------------------------------------------------- attachments


@pytest.fixture
def photo(tmp_path):
    path = tmp_path / "photo.png"
    path.write_bytes(b"\x89PNG version A")
    return path


def test_attachment_preview_and_send_use_the_inspected_bytes(line, go, photo, monkeypatch):
    args = ["send", UID, "--file", str(photo)]
    code, out = go(args)
    digest = hashlib.sha256(photo.read_bytes()).hexdigest()
    shown = out["preview"]["attachment"]
    assert code == 3 and shown["sha256"] == digest and shown["path"] == os.path.realpath(photo)
    assert digest in out["preview"]["display"] and "note" not in shown

    real = lineq.runner.run_line

    def swap_first(argv, **kw):  # the file changes after the check, before `line` reads it
        photo.write_bytes(b"\x89PNG version B")
        return real(argv, **kw)

    monkeypatch.setattr(lineq.runner, "run_line", swap_first)
    assert go(args, "--yes", "--plan", out["plan"])[0] == 0
    (call,) = sends(line)
    assert call["file_sha256"] == digest and call["file_name"] == "photo.png"
    assert call["args"][2] == "--file" and call["args"][4:] == ["--json", "--require-e2ee"]
    assert not os.path.exists(os.path.dirname(call["args"][3]))


def test_changed_bytes_name_or_kind_are_a_mismatch(line, go, photo):
    plan = go(["send", UID, "--file", str(photo)])[1]["plan"]
    before = len(line.calls())
    renamed = photo.with_name("other.png")
    renamed.write_bytes(photo.read_bytes())
    attempts = [["--image", str(photo)], ["--file", str(renamed)]]
    for args in attempts:
        out = go(["send", UID, *args], "--yes", "--plan", plan)[1]
        assert out["error"]["kind"] == "plan_mismatch"
    photo.write_bytes(b"\x89PNG version B")  # same size
    out = go(["send", UID, "--file", str(photo)], "--yes", "--plan", plan)[1]
    assert out["error"]["kind"] == "plan_mismatch"
    assert len(line.calls()) == before and markers() == []


def test_image_preview_says_the_hash_covers_the_source_only(line, go, photo):
    _, out = go(["send", UID, "--image", str(photo)])
    assert "re-encoded JPEG" in out["preview"]["attachment"]["note"]
    assert "source file only" in out["preview"]["display"]
    assert out["warnings"] == [] and "refuse" not in json.dumps(out).lower()


@pytest.mark.parametrize("flag", ["--file", "--image"])
def test_blocked_attachment_gets_no_plan_and_no_line_call(line, go, tmp_path, flag):
    secret = tmp_path / "id_rsa"
    secret.write_text("x")
    code, out = go(["send", UID, flag, str(secret)])
    assert code == 2 and out["error"]["kind"] == "attachment_blocked"
    assert out["error"]["reason"] == "sensitive_name" and "plan" not in out
    assert line.calls() == []


def test_staging_failure_sends_nothing_and_keeps_the_plan(line, go, photo, monkeypatch):
    def full(*a, **kw):
        raise OSError(28, "No space left on device")

    args = ["send", UID, "--file", str(photo)]
    plan = go(args)[1]["plan"]
    with monkeypatch.context() as patch:
        patch.setattr(lineq.attach.tempfile, "TemporaryDirectory", full)
        code, out = go(args, "--yes", "--plan", plan)
    assert code == 1 and out["error"]["kind"] == "attachment_staging_failed"
    assert sends(line) == [] and markers() == []
    assert go(args, "--yes", "--plan", plan)[0] == 0


# ---------------------------------------------------------------- strict input


@pytest.mark.parametrize(
    "args",
    [
        ["Alice", "--text", "hi"],
        [UID + "\n", "--text", "hi"],
        ["--text", "hi"],
        [UID, UID, "--text", "hi"],
        [UID, "--text", "hi", "there"],
        [UID],
        [UID, "--json", "--text"],
        [UID, "--text", "a", "--text", "b"],
        [UID, "--text", "a", "--stdin"],
        [UID, "--text", "a", "--file", "b"],
        [UID, "--text", "a", "--colour", "red"],
        [UID, "--text", "a", "--require-e2ee=false"],
        [UID, "--text", "a", "--"],
        [UID, "--text", "a", "--help"],
        [UID, "--text", "a", "--reply-to", "+5"],
        [UID, "--text", "a", "--reply-to", "0"],
        [UID, "--text", "a", "--timeout", "soon"],
        [UID, "--text", " \n"],
        [UID, "--text", ""],
        [UID, "--file", ""],
        [UID, "--file", "missing.pdf"],
        [UID, "--image", "a.png", "--reply-to", "5"],
        [UID, "--file", "a.png", "--mentions", "[]"],
    ],
)
def test_bad_send_arguments_are_usage_errors(line, go, args):
    code, out = go(["send", *args])
    assert code == 2 and out["error"]["kind"] == "usage" and "plan" not in out
    assert line.calls() == []


def test_send_behind_a_global_option_is_refused(line, go):
    for flag in ("--read-only", "--read-only=false", "--error-format=json"):
        code, out = go([flag, "send", UID, "--text", "hi"], "--yes", "--plan", "x")
        assert code == 2 and out["error"]["kind"] == "usage"
    assert line.calls() == []


def test_lineq_stdin_flag_needs_send_stdin(line, go):
    assert go(["send", UID, "--text", "hi"], "--stdin")[0] == 2


@pytest.mark.parametrize("data", [b"", b" \n", b"\xff\xfe", b"x" * 10_001, "😀".encode() * 10_001])
def test_stdin_problems_are_usage_errors(line, go, data):
    code, out = go(TEXT, stdin=data)
    assert code == 2 and out["error"]["kind"] == "usage" and line.calls() == []


def test_a_terminal_on_stdin_is_refused_without_waiting(line, monkeypatch, capsys):
    class Terminal:
        buffer = None  # reading would raise

        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", Terminal())
    assert lineq.main(["run", "--", *TEXT]) == 2


@pytest.mark.parametrize(
    "rows",
    [
        "{",
        "[]",
        "{}",
        '[{"start":0,"end":1,"MID":"ALICE"}]',
        '[{"start":0,"start":1,"end":2,"mid":"ALICE"}]',
        '[{"start":0,"end":1,"mid":"ALICE","all":true}]',
        '[{"start":0,"end":1,"all":1}]',
        '[{"start":0,"end":1,"all":false}]',
        '[{"start":0,"end":1}]',
        '[{"start":0,"end":1,"mid":"Alice"}]',
        '[{"start":false,"end":1,"all":true}]',
        '[{"start":0,"end":3,"all":true}]',  # splits the emoji
        '[{"start":0,"end":99,"all":true}]',
        '[{"start":1,"end":1,"all":true}]',
        '[{"start":0,"end":2,"all":true},{"start":1,"end":4,"all":true}]',
    ],
)
def test_bad_mentions_are_usage_errors(line, go, rows):
    rows = rows.replace("ALICE", ALICE_MID)
    code, out = go(["send", GID, "--text", "ab😀", "--mentions", rows])
    assert code == 2 and out["error"]["kind"] == "usage" and line.calls() == []


def test_mentioning_everyone_needs_a_group(line, go):
    everyone = '[{"start":0,"end":2,"all":true}]'
    assert go(["send", UID, "--text", "hi", "--mentions", everyone])[0] == 2


# ---------------------------------------------------------------- what the human sees


def test_trailing_newlines_and_hidden_characters_are_visible(line, go):
    _, out = go(TEXT, stdin="pay\u202e 100\u200b\u200b 👨‍👩‍👧\n\n")
    facts = out["preview"]["text"]
    assert facts["trailing_newline"] is True and facts["content"].endswith("\n\n")
    assert facts["hidden_characters"] == [
        {"code": "U+202E", "count": 1},
        {"code": "U+200B", "count": 2},
    ]
    display = out["preview"]["display"]
    assert display.count("⏎ (trailing newline)") == 2
    assert "pay<U+202E> 100<U+200B><U+200B> 👨‍👩‍👧\n" in display and "\u202e" not in display
    assert "⏎" not in go(TEXT, stdin="hi")[1]["preview"]["display"]


@pytest.mark.parametrize(
    ("text", "shown", "codes"),
    [
        ("\u3164", "<U+3164>", ["U+3164"]),
        ("\u115f\u1160\uffa0", "<U+115F><U+1160><U+FFA0>", ["U+115F", "U+1160", "U+FFA0"]),
        ("a\u200db\u2800", "a<U+200D>b<U+2800>", ["U+200D", "U+2800"]),
        ("\u200d😀\u200d", "<U+200D>😀<U+200D>", ["U+200D"]),
        ("😀\u200d\u200d😀", "😀<U+200D><U+200D>😀", ["U+200D"]),
        # joined emoji, also after a skin tone or variation selector, stay as they are
        ("👩🏽\u200d💻 ❤\ufe0f\u200d🔥 🙂\u200d↔\ufe0f", None, []),
    ],
)
def test_blank_letters_and_stray_joiners_are_spelled_out(line, go, text, shown, codes):
    preview = go(TEXT, stdin=text)[1]["preview"]
    assert [h["code"] for h in preview["text"]["hidden_characters"]] == codes
    assert f"\n| {shown or text}\n" in preview["display"]


SMUGGLED = "".join(chr(0xE0100 + b - 16) for b in b"secret token 1234")


@pytest.mark.parametrize(
    ("text", "shown", "count"),
    [
        ("ok" + SMUGGLED, "ok" + "".join(f"<U+{ord(c):04X}>" for c in SMUGGLED), 17),
        ("a\u034fb\u180bc\u180fd\u17b4", "a<U+034F>b<U+180B>c<U+180F>d<U+17B4>", 4),
        ("a\u2065\ufff0\U000e0fff", "a<U+2065><U+FFF0><U+E0FFF>", 3),
        ("a\ue000\U000f0000\uffff", "a<U+E000><U+F0000><U+FFFF>", 3),
        ("a\ufe0f \ufe0f\u6f22\ufe00", "a<U+FE0F> <U+FE0F>\u6f22<U+FE00>", 3),  # no emoji before
        ("\u2764\ufe0f\ufe0f", "\u2764\ufe0f<U+FE0F>", 1),  # only one selector belongs to a base
        # normal emoji and keycaps stay as they are
        ("\u2764\ufe0f 1\ufe0f\u20e3 #\ufe0f\u20e3 \u203c\ufe0f \u25b6\ufe0e", None, 0),
    ],
)
def test_invisible_marks_and_unassigned_characters_are_spelled_out(line, go, text, shown, count):
    preview = go(TEXT, stdin=text)[1]["preview"]
    assert sum(h["count"] for h in preview["text"]["hidden_characters"]) == count
    assert f"\n| {shown or text}\n" in preview["display"]
    assert ("Hidden:" in preview["display"]) is bool(count)


@pytest.fixture
def new_emoji(monkeypatch):
    """A code point that this Python's Unicode data does not know yet, on every Python."""
    known = sendplan.unicodedata.category
    char = "\U0001fae9"
    monkeypatch.setattr(
        sendplan.unicodedata, "category", lambda c: "Cn" if c == char else known(c)
    )
    return char


def test_an_emoji_newer_than_python_is_marked_but_not_called_hidden(line, go, new_emoji):
    preview = go(TEXT, stdin=f"hi {new_emoji}")[1]["preview"]
    (found,) = preview["text"]["hidden_characters"]
    assert (found["code"], found["count"]) == ("U+1FAE9", 1)
    assert "may be an emoji newer" in found["note"]
    assert "| hi <U+1FAE9>\n" in preview["display"] and "Hidden:" not in preview["display"]
    assert "may be an emoji newer than this Python's Unicode data" in preview["display"]


def test_a_new_emoji_does_not_soften_the_warning_about_other_characters(line, go, new_emoji):
    preview = go(TEXT, stdin=f"{new_emoji}\u202e\u0378")[1]["preview"]
    (hidden,) = [x for x in preview["display"].splitlines() if x.startswith("Hidden:")]
    assert "U+202E x1, U+0378 x1" in hidden and "1FAE9" not in hidden
    notes = {h["code"]: h.get("note") for h in preview["text"]["hidden_characters"]}
    assert notes["U+202E"] is None and notes["U+0378"] is None and notes["U+1FAE9"]


def test_the_text_cannot_fake_the_end_of_the_message(line, go):
    body = "hi\n-----\nTo:         Bob\n⏎ (trailing newline)\n-----"
    lines = go(TEXT, stdin=body + "\n")[1]["preview"]["display"].splitlines()
    start = lines.index("-----")
    assert lines[start + 1 : -2] == [f"| {part}" for part in body.split("\n")]
    assert lines[-2:] == ["⏎ (trailing newline)", "-----"]
    assert lines.count("-----") == 2 and sum(x.startswith("To:") for x in lines) == 1


def test_names_cannot_fake_preview_lines(line, go):
    line.scenario([contact_rule("Eve\nID:         U-someone-else\u202e")])
    display = go(TEXT, stdin="hi")[1]["preview"]["display"]
    assert display.splitlines()[0] == "To:         Eve<U+000A>ID:         U-someone-else<U+202E>"


def test_no_e2ee_is_said_plainly(line, go):
    assert "LINE can read" in go(TEXT, "--allow-non-e2ee", stdin="x")[1]["preview"]["display"]
    out = go([*TEXT, "--require-e2ee"], "--allow-non-e2ee", stdin="x")[1]
    assert out["preview"]["require_e2ee"] is True  # the explicit flag wins


def test_mentions_are_named_from_the_members_call(line, go):
    rows = [{"start": 0, "end": 2, "mid": ALICE_MID}, {"start": 3, "end": 5, "mid": BOB_MID}]
    _, out = go(["send", GID, "--text", "@A @B", "--mentions", json.dumps(rows)])
    first, second = out["preview"]["mentions"]
    assert first["text"] == "@A" and first["name"] == "Alice Chen"
    assert second["name"] is None and any(BOB_MID in w for w in out["warnings"])
    assert f"@B -> NAME NOT VERIFIED ({BOB_MID})" in out["preview"]["display"]
    assert out["preview"]["chat"]["name"] == "Team" and len(line.calls()) == 1


# ---------------------------------------------------------------- unknown names


def archive_chat(root, chat_id=UID, name="Alice", records=()):
    folder = root / f"{name}__{chat_id}"
    folder.mkdir(parents=True)
    state = {"name": name, "chat_id": chat_id, "self_mid": BOB_MID}
    (folder / "state.json").write_text(json.dumps(state), encoding="utf-8")
    lines = "".join(json.dumps(r) + "\n" for r in records)
    (folder / "messages.jsonl").write_text(lines, encoding="utf-8")
    return folder


TRANSIENT = [
    (helpers.BUSY, "busy"),
    (resp(1, "", "line: dial tcp: i/o timeout"), "network"),
]


@pytest.mark.parametrize(("failure", "cause"), TRANSIENT)
@pytest.mark.parametrize("chat_id", [UID, GID])
def test_transient_lookup_failure_without_archived_name_gives_no_plan(
    line, go, archive_root, failure, cause, chat_id
):
    archive_root.mkdir()
    line.scenario(
        [rule(prefix=[command], responses=[failure]) for command in ("contacts", "members")]
    )
    code, out = go(["send", chat_id, "--text", "hi"])
    assert code == 1 and "plan" not in out and "preview" not in out
    assert out["error"]["kind"] == "chat_name_unavailable" and out["error"]["retryable"] is True
    assert out["error"]["cause"]["kind"] == cause and out["sent"] is False


# What v0.9.2 prints when a request fails; the cause is only in `--error-format=json`
# (line-cli internal/session/manager.go:633 and :656, internal/cli/errors.go:218).
REQUEST_FAILED = "line: LINE request failed; check your connection and LINE account settings"
REFRESH_FAILED = "line: LINE token refresh failed; check your connection and LINE account settings"
DEADLINE = "line: LINE command deadline exceeded"


def json_error(code="remote_failed", exit=1, **diagnostic):
    error = {"code": code, "stage": "lookup", "message": "LINE request failed; check ..."}
    if diagnostic:
        error["diagnostic"] = diagnostic
    return resp(exit, "", json.dumps({"schema": 1, "error": error, "exit_code": exit}) + "\n")


@pytest.mark.parametrize(
    ("text", "detail", "cause"),
    [
        (DEADLINE, None, "timeout"),
        (REQUEST_FAILED, json_error(kind="transport"), "network"),
        (REFRESH_FAILED, json_error(kind="transport"), "network"),
        (REQUEST_FAILED, json_error(kind="response_read"), "network"),
        (REQUEST_FAILED, json_error(kind="gateway", http_status=503), "network"),
        (REQUEST_FAILED, json_error(kind="gateway", http_status=429), "network"),
        (REQUEST_FAILED, json_error("deadline_exceeded"), "timeout"),
        (REQUEST_FAILED, json_error("busy", exit=75), "busy"),
        (REQUEST_FAILED, resp(1, "", "garbage"), "network"),  # cause unknown: not a refusal
    ],
)
@pytest.mark.parametrize("chat_id", [UID, GID])
def test_real_network_failures_give_no_plan(line, go, archive_root, text, detail, cause, chat_id):
    archive_root.mkdir()
    rules = [rule(prefix=[c], exit=1, stderr=text) for c in ("contacts", "members")]
    rules.append(rule(prefix=["--error-format=json"], responses=[detail or resp()]))
    line.scenario(rules)
    code, out = go(["send", chat_id, "--text", "hi"])
    assert code == 1 and "plan" not in out and out["error"]["kind"] == "chat_name_unavailable"
    assert out["error"]["cause"]["kind"] == cause and out["error"]["cause"]["retryable"] is True
    assert all(argv[0] == "--read-only" for argv in line.raw_argv_calls())


def test_a_lookup_that_works_the_second_time_is_used(line, go):
    second = [{"mid": UID, "effectiveDisplayName": "Alice", "status": "resolved"}]
    line.scenario(
        [
            rule(prefix=["contacts"], exit=1, stderr=REQUEST_FAILED),
            rule(["--error-format=json", "contacts", "--mid", UID, "--json"], stdout=second),
        ]
    )
    code, out = go(TEXT, stdin="hi")
    assert code == 3 and out["preview"]["chat"]["name_status"] == "resolved"


@pytest.mark.parametrize(
    "detail", [json_error(), json_error(kind="gateway", http_status=400, gateway_code=10051)]
)
def test_a_lookup_line_always_refuses_still_gets_a_plan_with_a_notice(line, go, detail):
    line.scenario(
        [
            rule(prefix=["contacts"], exit=1, stderr=REQUEST_FAILED),
            rule(prefix=["--error-format=json"], responses=[detail]),
        ]
    )
    code, out = go(TEXT, stdin="hi")
    assert code == 3 and out["plan"] and out["warnings"]
    assert "NAME NOT VERIFIED (lookup_failed)" in out["preview"]["display"]
    assert out["preview"]["chat"]["error"]["message"].startswith("LINE request failed; check your")


def test_lookup_timeout_without_archived_name_gives_no_plan(line, go, monkeypatch):
    monkeypatch.setattr(lineq.runner, "DEFAULT_TIMEOUT", 0.3)
    line.scenario([contact_rule(sleep=5)])
    code, out = go(TEXT, stdin="hi")
    assert code == 1 and "plan" not in out and out["error"]["cause"]["kind"] == "timeout"


def test_transient_lookup_failure_uses_the_archived_name_with_a_label(line, go, archive_root):
    archive_chat(archive_root)
    line.scenario([rule(prefix=["contacts"], responses=[helpers.BUSY])])
    code, out = go(TEXT, stdin="hi")
    chat = out["preview"]["chat"]
    assert code == 3 and out["plan"] and chat["name"] == "Alice"
    assert chat["name_status"] == "lookup_failed" and chat["name_source"] == "archive"
    assert chat["error"]["kind"] == "busy" and out["warnings"]
    assert "Alice (from local archive) - NAME NOT VERIFIED" in out["preview"]["display"]


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (
            {
                "exit": 1,
                "stdout": [{"mid": UID, "effectiveDisplayName": "", "status": "unavailable"}],
                "stderr": "line: 1 of 1 requested contacts unavailable",
            },
            "not_found",
        ),
        ({"exit": 1, "stderr": "line: LINE returned inconsistent contact IDs"}, "lookup_failed"),
        ({"stdout": "oops"}, "lookup_failed"),
        ({"stdout": []}, "lookup_failed"),
    ],
)
def test_other_unknown_names_get_a_plan_with_a_loud_notice(line, go, answer, status):
    line.scenario([rule(prefix=["contacts"], **answer)])
    code, out = go(TEXT, stdin="hi")
    assert code == 3 and out["plan"] and out["preview"]["chat"]["name"] is None
    assert out["preview"]["chat"]["name_status"] == status
    assert f"NAME NOT VERIFIED ({status})" in out["preview"]["display"] and out["warnings"]


ROOM = "R" + "F" * 43


@pytest.mark.parametrize(
    ("others", "status"),
    [([ALICE_MID, BOB_MID], "lookup_failed"), ([], "not_found")],
)
def test_a_room_whose_members_are_all_unnamed_is_a_failed_lookup(line, go, others, status):
    """`line members` exits 0 when the profile requests behind a room's name failed."""
    rows = [{"mid": "u" + "9" * 32, "name": "Tim", "name_status": "resolved", "self": True}]
    rows += [{"mid": m, "name": None, "name_status": "unavailable", "self": False} for m in others]
    data = {"chat": {"id": ROOM, "name": None, "name_status": "unavailable"}, "members": rows}
    line.scenario([rule(["members", ROOM, "--json"], stdout=data)])
    code, out = go(["send", ROOM, "--text", "hi"])
    chat = out["preview"]["chat"]
    assert code == 3 and chat["name_status"] == status
    # the plan is still issued: some members may never have a name again
    assert out["plan"] and f"NAME NOT VERIFIED ({status})" in out["preview"]["display"]
    if others:
        assert chat["error"]["retryable"] is True
        assert any("run the dry run again" in w for w in out["warnings"])


def test_unusable_line_gives_exit_1_and_no_plan(line, go):
    line.scenario([rule(prefix=["contacts"], responses=[NOT_LOGGED_IN])])
    code, out = go(TEXT, stdin="hi")
    assert code == 1 and out["error"]["kind"] == "not_logged_in" and "plan" not in out


def test_missing_binary_gives_exit_1_and_no_plan(go):
    code, out = go(TEXT, stdin="hi")
    assert code == 1 and out["error"]["kind"] == "binary_missing" and "plan" not in out


def test_unreadable_archive_is_not_reported_as_not_archived(line, go, archive_root):
    archive_root.write_text("a file, so it cannot be listed")
    line.scenario([rule(prefix=["contacts"], responses=[helpers.BUSY])])
    code, out = go(TEXT, stdin="hi")
    assert code == 1 and "plan" not in out
    assert any("archive could not be read" in w for w in out["warnings"])


def test_missing_configured_archive_and_broken_state_are_warned_about(line, go, archive_root):
    args = ["send", UID, "--text", "hi", "--reply-to", "77"]
    line.scenario([contact_rule(), rule(prefix=["messages"], stdout=[])])
    assert any("does not exist" in w for w in go(args)[1]["warnings"])
    (archive_chat(archive_root) / "state.json").write_text("{")
    assert any("could not be read completely" in w for w in go(args)[1]["warnings"])


# ---------------------------------------------------------------- reply target

TARGET = {"id": "77", "from": UID, "created_time": 1700000000000, "text": "lunch?\nor dinner"}
REPLY = ["send", UID, "--text", "yes", "--reply-to", "77"]


def test_reply_target_from_the_archive_needs_no_messages_call(line, go, archive_root):
    archive_chat(archive_root, records=[TARGET])
    reply = go(REPLY)[1]["preview"]["reply_to"]
    assert reply["status"] == "found" and reply["source"] == "archive"
    assert reply["first_line"] == "lunch?" and reply["sender"] == "Alice" and reply["time"]
    assert [a[0] for a in line.argv_calls()] == ["contacts"]


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        ({"stdout": [TARGET]}, "found"),
        ({"stdout": []}, "not_found"),
        ({"exit": 1, "stderr": "line: LINE request failed"}, "lookup_failed"),
    ],
)
def test_reply_target_from_recent_history(line, go, answer, status):
    line.scenario([contact_rule(), rule(prefix=["messages"], **answer)])
    code, out = go(REPLY)
    reply = out["preview"]["reply_to"]
    assert code == 3 and reply["status"] == status
    if status == "found":
        assert reply["source"] == "line" and "Alice: lunch?" in out["preview"]["display"]
    else:
        assert reply["first_line"] is None and len(out["warnings"]) == 1
        assert f"NOT VERIFIED ({status})" in out["preview"]["display"]


# ---------------------------------------------------------------- structure


def test_text_limit_matches_broadcast():
    assert sendplan.MAX_TEXT_UNITS == broadcast.MAX_TEXT_UNITS


def test_only_the_gated_code_builds_a_send():
    """`["send", ...]` may appear only behind a plan (comparisons do not count)."""
    found = []
    for path in sorted(SCRIPTS.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        compared = {
            id(part) for node in ast.walk(tree) if isinstance(node, ast.Compare)
            for part in node.comparators
        }  # fmt: skip
        for node in ast.walk(tree):
            if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts or id(node) in compared:
                continue
            first = node.elts[0]
            if isinstance(first, ast.Constant) and first.value == "send":
                found.append(path.relative_to(SCRIPTS).as_posix())
    assert sorted(set(found)) == ["broadcast.py", "linecore/sendplan.py"]
    # and lineq reaches sendplan's argv in one place only, after claiming the plan
    source = (SCRIPTS / "lineq.py").read_text(encoding="utf-8")
    assert source.count("sendplan.send_argv(") == 1
    assert source.index("sendplan.claim_plan(") < source.index("sendplan.send_argv(")
