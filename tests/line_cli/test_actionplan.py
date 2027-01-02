"""Preview and single-use plan of the writes other than send (linecore/actionplan.py)."""

import json

import pytest

from .helpers import GID, NOT_LOGGED_IN, UID, load_script, resp, rule

lineq = load_script("lineq")
sendplan = lineq.sendplan
actionplan = lineq.actionplan

ME_MID = "u" + "0" * 32
ALICE_MID = "u" + "1" * 32
RECEIPT = {"action": "x", "chat_id": GID, "request_sequence": 1}
MESSAGE = {
    "id": "77",
    "from": ALICE_MID,
    "to": GID,
    "created_time": "1798776000000",
    "content_type": 0,
    "text": "see you\u202e at 5\nsecond line",
}

OWN = {**MESSAGE, "id": "88", "from": ME_MID}


def contact(**kw):
    row = {"mid": UID, "effectiveDisplayName": "Alice", "status": "resolved"}
    return rule(["contacts", "--mid", UID, "--json"], **{"stdout": [row], **kw})


def group(**kw):
    data = {
        "chat": {"id": GID, "name": "Team", "name_status": "resolved"},
        "members": [
            {"mid": ALICE_MID, "name": "Alice Chen"},
            {"mid": ME_MID, "name": "Tim", "self": True},
        ],
    }
    return rule(["members", GID, "--json"], **{"stdout": data, **kw})


def invites(*rows, **kw):
    data = {"schema_version": 1, "invitations": list(rows)}
    return rule(["invites", "--json"], **{"stdout": data, **kw})


INVITED = {"chat_id": GID, "name": "Hiking", "name_status": "resolved"}
DONE = [
    *(rule(prefix=[c], stdout=RECEIPT) for c in ("react", "unsend", "read")),
    *(rule(prefix=["invites", s], stdout=RECEIPT) for s in ("accept", "reject")),
    *(rule(prefix=["contacts", s], stdout=RECEIPT) for s in ("block", "unblock")),
]


def reads(**kw):
    messages = rule(prefix=["messages", GID], **{"stdout": [MESSAGE, OWN], **kw})
    me = rule(["whoami", "--json"], stdout={"mid": ME_MID, "displayName": "Tim"})
    return [contact(), group(), invites(INVITED), me, messages]


@pytest.fixture
def line(fake_line, monkeypatch):
    monkeypatch.setattr(lineq.runner, "_sleep", lambda s: None)
    return fake_line.scenario([*reads(), *DONE])


@pytest.fixture
def go(capsys):
    def run(line_args, *opts):
        code = lineq.main(["run", *opts, "--", *line_args])
        return code, json.loads(capsys.readouterr().out)

    return run


def writes(fake_line):
    """Calls that were not run with line's own --read-only."""
    return [a for a in fake_line.raw_argv_calls() if a[0] != "--read-only"]


ACTIONS = [
    (
        ["react", GID, "--message", "77", "--reaction", "LIKE"],
        ["react", GID, "--message", "77", "--reaction", "like", "--json"],
        'React with "like"',
    ),
    (
        ["react", "--remove", "--message=77", f"id:{GID}", "--json"],
        ["react", GID, "--message", "77", "--remove", "--json"],
        "Remove your reaction",
    ),
    (
        ["unsend", GID, "--message", "88", "--timeout", "30s"],
        ["unsend", GID, "--message", "88", "--timeout", "30s", "--json"],
        "cannot be undone",
    ),
    (
        ["read", GID, "--message", "77"],
        ["read", GID, "--message", "77", "--json"],
        "the message below",
    ),
    (["invites", "accept", GID], ["invites", "accept", GID, "--json"], "join this group"),
    (["invites", "reject", GID], ["invites", "reject", GID, "--json"], "Decline"),
    (["contacts", "block", UID], ["contacts", "block", UID, "--json"], "Block this person"),
    (["contacts", "unblock", UID], ["contacts", "unblock", UID, "--json"], "Unblock this person"),
]


@pytest.mark.parametrize(("args", "argv", "shown"), ACTIONS)
def test_dry_run_then_exactly_one_attempt(line, go, args, argv, shown):
    code, out = go(args)
    assert code == 3 and out["ok"] is False and out["done"] is False
    assert out["mode"] == "dry_run" and out["error"]["kind"] == "confirmation_required"
    display = out["preview"]["display"]
    target = argv[2] if argv[0] in ("invites", "contacts") else argv[1]
    name = {"invites": "Hiking", "contacts": "Alice"}.get(argv[0], "Team")
    assert shown in display and target in display and name in display
    if "--message" in argv:
        # only the first line, hidden characters spelled out
        who = "Me" if argv[0] == "unsend" else "Alice Chen"
        assert f"{who}: see you<U+202E> at 5 (message {argv[3]})" in display
        assert "second line" not in display
    assert writes(line) == []

    code, out = go(args, "--yes", "--plan", out["plan"])
    assert code == 0 and out["ok"] and out["data"] == RECEIPT
    assert writes(line) == [argv]

    code, again = go(args, "--yes", "--plan", out["plan"])
    assert code == 3 and again["error"]["kind"] == "plan_used" and again["done"] is False
    assert "taken effect" in again["error"]["message"] and writes(line) == [argv]


@pytest.mark.parametrize(("args", "argv", "shown"), ACTIONS)
def test_yes_without_a_plan_does_nothing(line, go, args, argv, shown):
    code, out = go(args, "--yes")
    assert code == 2 and out["error"]["kind"] == "usage" and "--plan" in out["error"]["message"]
    assert line.calls() == []


def test_every_action_has_its_own_plan(line, go):
    """A plan for one thing never approves another: each pair of actions is tried."""
    variants = [a for a, _, _ in ACTIONS]
    variants += [
        ["react", GID, "--message", "77", "--reaction", "love"],
        ["react", GID, "--message", "78", "--reaction", "like"],
        ["unsend", "C" + "D" * 43, "--message", "77"],
    ]
    requests = [actionplan.parse_action(v) for v in variants]
    plans = [sendplan.new_plan(r) for r in requests]
    for i, request in enumerate(requests):
        assert [sendplan.plan_matches(request, p) for p in plans] == [
            i == j for j in range(len(plans))
        ]
    code, out = go(variants[2], "--yes", "--plan", plans[0])
    assert code == 3 and out["error"]["kind"] == "plan_mismatch" and line.calls() == []


def test_a_send_plan_does_not_approve_an_action_or_the_reverse(line, go):
    send = ["send", UID, "--text", "hi"]
    line.scenario([contact(), *reads()[1:], *DONE, rule(prefix=["send"], stdout={})])
    plan = go(send)[1]["plan"]
    block = ["contacts", "block", UID]
    assert go(block, "--yes", "--plan", plan)[1]["error"]["kind"] == "plan_mismatch"
    plan = go(block)[1]["plan"]
    assert go(send, "--yes", "--plan", plan)[1]["error"]["kind"] == "plan_mismatch"
    assert writes(line) == []


def test_an_old_plan_expires(line, go, monkeypatch):
    args = ["read", GID, "--message", "77"]
    plan = go(args)[1]["plan"]
    now = sendplan._now()
    monkeypatch.setattr(sendplan, "_now", lambda: now + sendplan.PLAN_LIFETIME + 5)
    code, out = go(args, "--yes", "--plan", plan)
    assert code == 3 and out["error"]["kind"] == "plan_expired" and writes(line) == []


@pytest.mark.parametrize(
    "args",
    [
        ["react", GID, "--message", "77"],
        ["react", GID, "--message", "77", "--reaction", "like", "--remove"],
        ["react", GID, "--message", "77", "--reaction", "thumbs"],
        ["react", GID, "--reaction", "like"],
        ["react", "Team", "--message", "77", "--reaction", "like"],
        ["unsend", GID],
        ["unsend", GID, "--message", "abc"],
        ["unsend", GID, "--message", "77", "--message", "78"],
        ["unsend", GID, UID, "--message", "77"],
        ["unsend", GID, "--message", "77", "--remove"],
        ["read"],
        ["read", GID],  # would mark whatever is newest when it runs
        ["read", GID, "--message", "77", "--timeout", "soon"],
        ["read", "--help"],
        ["invites", "accept"],
        ["invites", "accept", UID],
        ["invites", "accept", GID, "--message", "77"],
        ["contacts", "block", GID],
        ["contacts", "block", "Alice"],
        ["--read-only", "read", GID, "--message", "77"],
    ],
)
def test_unclear_arguments_are_refused_before_any_call(line, go, args):
    code, out = go(args)
    assert code == 2 and out["error"]["kind"] == "usage" and out["done"] is False
    assert line.calls() == []


def test_lineq_stdin_is_refused(line, go):
    assert go(["read", GID, "--message", "77"], "--stdin")[0] == 2 and line.calls() == []


@pytest.mark.parametrize("command", ["unsend", "react", "read"])
def test_no_plan_for_a_message_nobody_can_see(line, go, command):
    args = [command, GID, "--message", "99"]
    args += ["--reaction", "like"] if command == "react" else []
    code, out = go(args)
    assert code == 1 and out["error"]["kind"] == "message_unavailable" and "plan" not in out
    assert out["error"]["retryable"] is False and writes(line) == []


def test_no_plan_when_the_message_lookup_fails(line, go):
    line.scenario([*reads(exit=1, stdout="", stderr="line: LINE request timed out"), *DONE])
    code, out = go(["unsend", GID, "--message", "77"])
    assert code == 1 and out["error"]["kind"] == "message_unavailable" and "plan" not in out
    assert out["error"]["cause"]["message"] and writes(line) == []


def test_an_incomplete_answer_is_not_called_missing(line, go):
    line.scenario([*reads(exit=1, stderr="line: some messages could not be read"), *DONE])
    code, out = go(["react", GID, "--message", "99", "--reaction", "like"])
    assert code == 1 and out["error"]["cause"]["kind"] == "partial_result"
    assert out["error"]["retryable"] is True and "plan" not in out


def test_no_plan_for_a_message_that_could_not_be_decrypted(line, go):
    broken = {**OWN, "status": "decryption_failed", "text": None}
    line.scenario([*reads(stdout=[broken]), *DONE])
    code, out = go(["unsend", GID, "--message", "88"])
    assert code == 1 and out["error"]["kind"] == "message_unavailable" and "plan" not in out


@pytest.mark.parametrize(("command", "message"), [("unsend", "77"), ("read", "88")])
def test_no_plan_for_the_wrong_owner(line, go, command, message):
    code, out = go([command, GID, "--message", message])
    assert code == 1 and out["error"]["kind"] == "wrong_message_owner" and "plan" not in out


def test_no_plan_when_it_is_unknown_who_the_user_is(line, go):
    failed = rule(["whoami", "--json"], exit=1, stdout="", stderr="line: LINE request timed out")
    line.scenario([failed, *reads(), *DONE])
    code, out = go(["unsend", GID, "--message", "88"])
    assert code == 1 and "plan" not in out and writes(line) == []


@pytest.mark.parametrize(
    ("args", "stderr", "kind"),
    [
        (
            ["unsend", GID, "--message", "88"],
            "line: only your own messages can be unsent",
            "wrong_message_owner",
        ),
        (
            ["read", GID, "--message", "77"],
            "line: Your own messages can't be marked as read; choose a message from someone else.",
            "wrong_message_owner",
        ),
        (
            ["invites", "accept", GID],
            "line: That group has no pending invitation for this account; run line invites to list "
            "them. Nothing was changed.",
            "invitation_not_found",
        ),
    ],
)
def test_refusals_by_line_itself_changed_nothing(line, go, args, stderr, kind):
    plan = go(args)[1]["plan"]
    line.scenario([rule(prefix=[args[0]], exit=1, stdout="", stderr=stderr)])
    code, out = go(args, "--yes", "--plan", plan)
    assert code == 1 and out["error"]["kind"] == kind and out["may_have_taken_effect"] is False


def test_archive_shows_own_and_old_messages_without_reading_line(line, go, archive_root):
    from linecore import store

    folder = archive_root / store.folder_name(GID, "Team")
    folder.mkdir(parents=True)
    own = {**MESSAGE, "id": "5", "from": ME_MID, "text": "my old message"}
    (folder / store.JSONL_NAME).write_text(json.dumps(own) + "\n", encoding="utf-8")
    state = {**store.new_state(GID), "self_mid": ME_MID}
    (folder / store.STATE_NAME).write_text(json.dumps(state), encoding="utf-8")
    code, out = go(["unsend", GID, "--message", "5"])
    assert code == 3 and "Me: my old message (message 5)" in out["preview"]["display"]
    assert not any("messages" in argv for argv in line.raw_argv_calls())


def test_invitation_must_be_pending(line, go):
    line.scenario([invites(), *DONE])
    code, out = go(["invites", "accept", GID])
    assert code == 1 and out["error"]["kind"] == "invitation_not_found" and "plan" not in out
    line.scenario([invites({**INVITED, "name": None, "name_status": "unavailable"}), *DONE])
    code, out = go(["invites", "accept", GID])
    assert code == 3 and "NAME NOT VERIFIED" in out["preview"]["display"] and out["warnings"]


@pytest.mark.parametrize(
    "args",
    [["read", GID, "--message", "77"], ["contacts", "block", UID], ["invites", "accept", GID]],
)
def test_no_plan_without_a_login(line, go, args):
    line.scenario([rule(prefix=[], responses=[NOT_LOGGED_IN])])
    code, out = go(args)
    assert code == 1 and out["error"]["kind"] == "not_logged_in" and "plan" not in out


def test_a_failed_attempt_is_not_repeated(line, go):
    args = ["unsend", GID, "--message", "88"]
    plan = go(args)[1]["plan"]
    line.scenario([rule(prefix=["unsend"], responses=[resp(1, "", "line: LINE request failed")])])
    code, out = go(args, "--yes", "--plan", plan)
    assert code == 1 and out["may_have_taken_effect"] is True and len(line.calls()) == 1
    assert go(args, "--yes", "--plan", plan)[1]["error"]["kind"] == "plan_used"
    assert len(line.calls()) == 1


def test_every_planned_command_counts_as_a_write_and_the_lists_stay_reads():
    for _, argv, _ in ACTIONS:
        assert actionplan.is_action(argv) and lineq.runner.is_mutation(argv)
    for argv in (
        ["invites", "--json"],
        ["contacts", "--blocked"],
        ["messages", GID],
        ["send", GID],
    ):
        assert not actionplan.is_action(argv)
