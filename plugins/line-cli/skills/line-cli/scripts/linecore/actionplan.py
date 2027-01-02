"""Preview of one write other than ``send`` (stdlib only).

``react``, ``unsend``, ``read``, ``invites accept|reject`` and ``contacts block|unblock`` use the
same single-use plan as ``send`` (sendplan.py): a dry run shows who and what is affected, and only
its plan runs the action, once. Like there, this stops mistakes and repeats; it is not a security
boundary.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from . import runner, sendplan
from .config import Config
from .render import SELF_LABEL, kind_of
from .sendplan import Preview, SendUsageError, visible

REACTIONS = ("like", "love", "laugh", "surprise", "sad", "angry")
GROUP_ID = re.compile(r"C[A-Za-z0-9_-]{43}|c[0-9a-f]{32}")

# op -> what the user is asked to approve
EFFECTS = {
    "react": 'React with "{reaction}" (the others in the chat see it)',
    "remove_reaction": "Remove your reaction",
    "unsend": "UNSEND: remove this message for everyone. This cannot be undone",
    "read": 'Mark as read up to the message below (the others in the chat see "Read")',
    "accept": "Accept the invitation and join this group (its members see it)",
    "reject": "Decline the invitation to this group",
    "block": "Block this person: they can no longer reach you on LINE",
    "unblock": "Unblock this person: they can reach you on LINE again",
}
SUBCOMMANDS = {"invites": ("accept", "reject"), "contacts": ("block", "unblock")}


@dataclass(frozen=True)
class Action:
    op: str  # a key of EFFECTS
    target: str  # chat ID, group ID or user MID
    message: str | None = None
    reaction: str | None = None
    timeout: str | None = None

    def plan_payload(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "target": self.target,
            "message": self.message,
            "reaction": self.reaction,
        }

    def argv(self) -> list[str]:
        """The rebuilt ``line`` arguments."""
        group = next((c for c, ops in SUBCOMMANDS.items() if self.op in ops), None)
        command = "react" if self.op == "remove_reaction" else self.op
        argv = [*([group] if group else []), command, self.target]
        if self.message is not None:
            argv += ["--message", self.message]
        if self.op == "remove_reaction":
            argv.append("--remove")
        elif self.reaction is not None:
            argv += ["--reaction", self.reaction]
        if self.timeout is not None:
            argv += ["--timeout", self.timeout]
        return [*argv, "--json"]


def is_action(line_args: Sequence[str]) -> bool:
    """Whether these ``line`` arguments need a preview and a plan (``send`` has its own)."""
    args = runner.split_global(line_args)[1]
    if not args:
        return False
    return args[0] in ("react", "unsend", "read") or (
        len(args) > 1 and args[1] in SUBCOMMANDS.get(args[0], ())
    )


def parse_action(line_args: Sequence[str]) -> Action:
    """Strict like sendplan.parse_send_args(): whatever is not known is refused."""
    from lineq import FULL_ID  # same folder; imported late, lineq imports this module

    leading, tokens = runner.split_global(line_args)
    command = tokens[0]
    if leading:
        raise SendUsageError(f"put no global option before `{command}`: it cannot run read-only")
    op, rest = command, tokens[1:]
    values, switches = {"timeout"}, {"json"}
    if command in SUBCOMMANDS:
        op, rest = tokens[1], tokens[2:]
    else:
        values.add("message")
    if command == "react":
        values.add("reaction")
        switches.add("remove")
    flags, targets = sendplan.read_flags(rest, values, switches, command)

    shape, what = {
        "invites": (GROUP_ID, "group ID, which `lineq.py run -- invites --json` lists"),
        "contacts": (sendplan.USER_MID, "user ID, not a name: run `lineq.py resolve NAME` first"),
    }.get(command, (FULL_ID, "chat ID, not a name: run `lineq.py resolve NAME` first"))
    target = targets[0].removeprefix("id:") if len(targets) == 1 else ""
    if not shape.fullmatch(target):
        raise SendUsageError(f"{command} needs exactly one full {what}")
    message = flags.get("message")
    if message is None and command not in SUBCOMMANDS:
        # `line read` alone marks whatever is newest when it runs, which nobody has approved.
        raise SendUsageError(
            f"{command} needs --message MESSAGE_ID"
            + (" (the newest message the user has seen)" if command == "read" else "")
        )
    if message is not None and not sendplan.is_message_id(message):
        raise SendUsageError("--message needs a numeric message ID")
    reaction = None
    if command == "react":
        if ("reaction" in flags) == ("remove" in flags):
            raise SendUsageError("give either --reaction or --remove")
        if "remove" in flags:
            op = "remove_reaction"
        else:
            reaction = flags["reaction"].lower()
            if reaction not in REACTIONS:
                raise SendUsageError("--reaction must be one of " + ", ".join(REACTIONS))
    timeout = flags.get("timeout")
    if timeout is not None and not sendplan.GO_DURATION.fullmatch(timeout):
        raise SendUsageError(f"{command} --timeout needs a duration such as 30s or 2m")
    return Action(op, target, message, reaction, timeout)


def _find_invitation(group_id: str, config: Config) -> Preview | dict[str, Any]:
    """The pending invitation as a ``chat`` entry, or a Preview that explains why there is none."""
    result = runner.run_lookup(["invites", "--json"], config=config)
    rows = result.data.get("invitations") if isinstance(result.data, dict) else None
    if not result.ok or not isinstance(rows, list):
        return Preview(None, [], sendplan._error(result))
    row = next((r for r in rows if isinstance(r, dict) and r.get("chat_id") == group_id), None)
    if row is None:
        return Preview(
            None,
            [],
            {
                "kind": "invitation_not_found",
                "message": "This group is not among the pending invitations, so nothing was done.",
            },
        )
    name = row.get("name")
    name = (name.strip() or None) if isinstance(name, str) else None
    return {
        "id": group_id,
        "type": "group",
        "name": name,
        "name_status": "resolved" if name else "not_found",
        "name_source": "line" if name else None,
    }


def build_preview(action: Action, config: Config) -> Preview:
    """Look up names and the message (reads only) and describe exactly what would be done."""
    message = None
    if action.op in ("accept", "reject"):
        chat = _find_invitation(action.target, config)
        if isinstance(chat, Preview):
            return chat
        warnings = (
            [] if chat["name"] else ["LINE gave no name for this group: the user must know its ID"]
        )
    else:
        found = sendplan.describe_chat(
            action.target, config, with_messages=action.message is not None
        )
        warnings = found.warnings
        if found.error:
            return Preview(None, warnings, found.error)
        chat = found.chat
        if action.message is not None:
            me = runner.run_lookup(["whoami", "--json"], config=config)
            mid = me.data.get("mid") if isinstance(me.data, dict) else None
            if not me.ok or not isinstance(mid, str):
                return Preview(None, warnings, sendplan._error(me))
            own = {mid, *found.archive.own_mids}
            # "Me" wins over the user's own display name: it shows whose message this is.
            known = {**found.archive.names, **found.members, **dict.fromkeys(own, SELF_LABEL)}
            message, record = sendplan.find_message(
                action.target, action.message, found.archive, known, config
            )
            error = (
                _refuse_message(action, record, own)
                if record is not None
                else _message_error(message)
            )
            if error:
                return Preview(None, warnings, error)
    data = {
        "action": action.op,
        "chat": chat,
        "message": message,
        "reaction": action.reaction,
    }
    data["display"] = render_display(data)
    return Preview(data, warnings)


def _refuse_message(action: Action, record: dict[str, Any], own: set[str]) -> dict[str, Any] | None:
    """Why this message cannot be approved for this action, else None."""
    if record.get("status") == "decryption_failed" and not kind_of(record):
        return {
            "kind": "message_unavailable",
            "message": "The message could not be decrypted here, so nobody could check it. No plan "
            "was issued and nothing was done. The user can do this in the LINE app.",
            "retryable": False,
        }
    mine = record.get("from") in own
    if (action.op == "unsend" and not mine) or (action.op == "read" and mine):
        return {
            "kind": "wrong_message_owner",
            "message": "Only the user's own messages can be unsent, and this one is not theirs."
            if action.op == "unsend"
            else "The user's own messages cannot be marked as read: choose one from someone else.",
            "retryable": False,
        }
    return None


def _message_error(message: dict[str, Any]) -> dict[str, Any]:
    """Nobody can approve changing a message that cannot be shown."""
    if message["status"] == "lookup_failed":
        cause = message["error"]
        return {
            "kind": "message_unavailable",
            "message": "The message could not be looked up, so nobody could check it. No plan was "
            "issued and nothing was done.",
            "retryable": bool(cause.get("retryable")),
            "cause": cause,
        }
    return {
        "kind": "message_unavailable",
        "message": "The message is neither in the local archive nor in the latest "
        f"{sendplan.REPLY_WINDOW} messages of this chat, so nobody could check it. No plan was "
        "issued and nothing was done. Check the chat and the message ID; for an older message sync "
        "the chat first (sync.py, which saves the chat locally).",
        "retryable": False,
    }


def render_display(data: dict[str, Any]) -> str:
    """The block to show the human unchanged."""
    chat, message = data["chat"], data["message"]
    effect = EFFECTS[data["action"]].format(reaction=data["reaction"])
    name = sendplan.render_name(chat["name"], chat["name_status"], chat["name_source"])
    person = data["action"] in SUBCOMMANDS["contacts"]
    out = [f"Action:     {effect}", f"{'Person:' if person else 'Chat:':<12}{name}"]
    if not person:
        out.append(f"Type:       {chat['type']}")
    out.append(f"ID:         {chat['id']}")
    if message:
        quoted = visible(f"{message['sender']}: {message['first_line']}", one_line=True)
        out.append(f"Message:    {message['time']} {quoted} (message {message['id']})")
    return "\n".join(out)
