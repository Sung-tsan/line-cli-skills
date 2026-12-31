"""What a failed send proves: nothing went out, or a message may be in the chat."""

import io
import json
import sys

import pytest

from .helpers import UID, load_script, resp, rule

lineq = load_script("lineq")
broadcast = load_script("broadcast")
runner = lineq.runner

REQUEST_FAILED = "LINE request failed; check your connection and LINE account settings"
GONE = "LINE session was invalidated or replaced by another client (LOG_OUT); run line login"
BUSY = "another line command is using the session; retry when it finishes"
MEMBER = {"mid": UID, "effectiveDisplayName": "Alice", "status": "resolved"}


@pytest.fixture
def outcomes(fake_line, tmp_path, monkeypatch, capsys):
    """The same failed text send through both scripts: ``[(kind, may_have_been_delivered), ...]``"""

    def run(stderr, exit=1):
        def call(main, argv):
            monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"hi")))
            main(argv)
            return json.loads(capsys.readouterr().out)

        fake_line.scenario(
            [
                rule(["contacts", "--mid", UID, "--json"], stdout=[MEMBER]),
                rule(prefix=["send"], exit=exit, stderr=f"line: {stderr}"),
            ]
        )
        args = ["--", "send", UID, "--stdin"]
        plan = call(lineq.main, ["run", *args])["plan"]
        single = call(lineq.main, ["run", "--yes", "--plan", plan, *args])
        to = tmp_path / "to.txt"
        to.write_text(UID, encoding="utf-8")
        args = ["--recipients", str(to), "--text", "hi"]
        plan = call(broadcast.main, args)["plan"]
        (row,) = call(broadcast.main, [*args, "--yes", "--plan", plan])["results"]
        return [(r["error"]["kind"], r["may_have_been_delivered"]) for r in (single, row)]

    return run


CREATED = "message 555 was created but file upload did not return success; inspect LINE before "
MAYBE = "send did not return success; delivery may have occurred; inspect history before retrying: "


@pytest.mark.parametrize(
    ("stderr", "exit"),
    [
        (CREATED + "retrying: " + GONE, 1),
        (CREATED + "retrying: " + BUSY, 75),
        (CREATED + "retrying: storage is locked", 75),
        (MAYBE + GONE, 1),
        (MAYBE + "LINE rejected the token refresh; run line login to sign in again", 1),
    ],
)
def test_an_inner_cause_never_hides_that_the_message_may_exist(outcomes, stderr, exit):
    assert outcomes(stderr, exit) == [("error", True)] * 2


@pytest.mark.parametrize(
    ("stderr", "kind"),
    [
        ("Read-only mode is on (--read-only or LINE_CLI_READ_ONLY); send not attempted.",
         "read_only"),
        ("LINE rejected the recipient's Letter Sealing key (their device key may have changed); "
         "nothing was sent; retry line send", "e2ee_receiver_key_rejected"),
        ("group membership changed during key registration; nothing was sent; retry line send",
         "group_member_mismatch"),
        ("LINE rejected the token refresh; run line login to sign in again",
         "authentication_failed"),
        (f"could not verify blocked contacts; message was not sent: {REQUEST_FAILED}", "not_sent"),
        ("contact is blocked on LINE; run line contacts unblock USER_MID before sending",
         "contact_blocked"),
        (f"could not prepare encrypted message; no message was sent: {REQUEST_FAILED}",
         "not_sent"),
        # the group key may exist now, the message does not
        ("could not prepare encrypted message; no message was sent: group-key registration did "
         "not return success; it may have completed; inspect LINE before retrying: dial tcp: x",
         "not_sent"),
        ("send was not attempted: dial tcp: i/o timeout", "not_sent"),
        (f"LINE rejected the send: {REQUEST_FAILED}", "not_sent"),
        ("encryption returned invalid chunks; nothing was sent", "not_sent"),
        (f"could not prepare encrypted message; no message was sent: {GONE}", "session_replaced"),
    ],
)  # fmt: skip
def test_both_scripts_agree_that_nothing_was_sent(outcomes, stderr, kind):
    assert outcomes(stderr) == [(kind, False)] * 2


def test_a_line_that_cannot_start_sent_nothing():
    assert not runner.may_have_been_delivered(runner.ErrorInfo("exec_failed", "x", False))
    assert runner.may_have_been_delivered(None)
    assert runner.may_have_been_delivered(runner.ErrorInfo("timeout", "x", False))


# ---------------------------------------------------------------- --error-format=json


def document(code, message="The command could not complete.", outcome=None):
    error = {"code": code, "stage": "send", "message": message}
    if outcome:
        error["mutation"] = {"action": "send", "outcome": outcome}
    return json.dumps({"schema": 1, "error": error, "exit_code": 1})


@pytest.mark.parametrize(
    ("args", "mutation", "kind"),
    [
        (("invalid_session", "The LINE session was invalidated; run line login."), False,
         "session_replaced"),
        (("invalid_session", "saved Letter Sealing keys are out of date; run line login"), False,
         "not_logged_in"),
        (("no_session",), False, "not_logged_in"),
        (("invalid_arguments", "Invalid command arguments; see command help."), False, "usage"),
        (("invalid_arguments", "Invalid command arguments.", "not_attempted"), True, "usage"),
        (("busy", "Another command is using the session."), False, "busy"),
        (("authentication_failed", "LINE rejected authentication."), False,
         "authentication_failed"),
        (("deadline_exceeded", "The command deadline expired."), False, "timeout"),
        (("read_only", "x", "not_attempted"), True, "read_only"),
        (("remote_failed", "x", "not_attempted"), True, "not_sent"),
        (("remote_failed", "x", "rejected"), True, "not_sent"),
        (("remote_failed", "x"), False, "error"),
        # the outcome decides, whatever the code says
        (("invalid_session", "The LINE session was invalidated.", "unknown"), True, "error"),
        (("output_failed", "x", "confirmed"), True, "error"),
        (("busy", "x", "unknown"), True, "error"),
    ],
)  # fmt: skip
def test_json_errors_are_classified_by_code_and_outcome(args, mutation, kind):
    error = runner.classify_error(1, document(*args), mutation=mutation, command="messages")
    assert error.kind == kind
    assert error.message == (args[1] if len(args) > 1 else "The command could not complete.")
    if kind in ("usage", "not_sent"):
        assert "verify" not in (error.hint or "")
    if kind == "session_replaced":
        assert "without asking" in error.hint


@pytest.mark.parametrize(
    ("command", "message", "hint"),
    [
        ("send", "Invalid command arguments; see command help.", "`line help send`"),
        ("", "Invalid command arguments; see command help.", "`line help COMMAND`"),
        ("download", "--max-size needs --output PATH", "`line help download`"),
    ],
)
def test_json_usage_errors_point_to_the_command_that_failed(command, message, hint):
    text = document("invalid_arguments", message)
    error = runner.classify_error(1, text, mutation=command == "send", command=command)
    assert error.kind == "usage" and hint in error.hint
    assert command == "download" or "download" not in error.hint


def test_json_encryption_errors_get_the_hint_of_their_own_message():
    message = "this send requires E2EE, but LINE reports that this chat has none"
    text = document("encryption_required", message, "not_attempted")
    error = runner.classify_error(1, text, mutation=True, command="send")
    assert error.kind == "encryption_required" and "explicit yes" in error.hint


# ---------------------------------------------------------------- resolve


def search(command, **answer):
    return rule([command, "--search", "Alice", "--json"], **answer)


def test_a_dropped_connection_makes_an_incomplete_resolve_retryable(fake_line):
    fake_line.scenario(
        [
            search("chats", stdout=[]),
            search("contacts", exit=1, stderr=f"line: {REQUEST_FAILED}"),
            rule(
                ["--error-format=json", "contacts", "--search", "Alice", "--json"],
                exit=1,
                stderr=json.dumps(
                    {"error": {"code": "remote_failed", "diagnostic": {"kind": "transport"}}}
                ),
            ),
        ]
    )
    payload, code = lineq.resolve_name("Alice")
    assert code == 3 and payload["status"] == "incomplete" and payload["retryable"] is True
    assert payload["failed_searches"] == [{"source": "contacts", "kind": "network"}]


def test_offline_resolve_is_a_retryable_error(fake_line):
    fake_line.scenario([rule(prefix=[], responses=[resp(1, "", f"line: {REQUEST_FAILED}")])])
    payload, code = lineq.resolve_name("Alice")
    assert code == 1 and payload["error"]["kind"] == "network"
    assert payload["error"]["retryable"] is True


def test_a_refused_search_is_not_retryable(fake_line):
    refused = {"error": {"code": "remote_failed", "diagnostic": {"http_status": 400}}}
    fake_line.scenario(
        [
            search("chats", stdout=[]),
            search("contacts", exit=1, stderr=f"line: {REQUEST_FAILED}"),
            rule(prefix=["--error-format=json"], exit=1, stderr=json.dumps(refused)),
        ]
    )
    payload, _ = lineq.resolve_name("Alice")
    assert payload["status"] == "incomplete" and payload["retryable"] is False
