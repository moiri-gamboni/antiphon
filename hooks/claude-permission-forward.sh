#!/usr/bin/env bash
# Claude Code PreToolUse or PermissionRequest hook: the session's permission decisions are
# made by whoever started it. Installed by `antiphon start --claude` into that session
# alone, through --settings, so no other session on the machine runs it.
#
#   claude-permission-forward.sh [seconds] [PreToolUse|PermissionRequest]
#
# As PreToolUse it runs before each call of the tools it is installed for (all of them, or
# the --gate matcher). As PermissionRequest (--gate-prompts) it runs only for the calls
# Claude Code is about to ask its user about. Either way it hands the call to the bridge,
# which puts it to the session's spawner as a message with a token, and blocks until `antiphon approve <token>` or `antiphon deny <token> -- <why>` answers, or the
# argument's seconds run out (585 as installed, short of Claude Code's 600 s hook timeout
# by enough to print a decision; 595 when the argument is left off).
# The answer becomes this hook's decision: allow lets the call through, deny blocks it
# with the reason.
#
# Anything that goes wrong here — no bridge, an unknown session, a malformed input, a
# request nobody answers — denies the call and says why. A guard that fails open is not a
# guard. A hook that dies before it can answer is covered where it is installed, by
# `onFailure: block`; without that Claude Code lets the call through.
# The hook input stays on stdin, where a whole file's contents fit; an environment
# variable does not hold one, and the body goes in as an argument so no /dev/fd is needed.
set -uo pipefail

exec python3 -c "$(cat <<'PY'
import json
import socket
import sys
import time
from pathlib import Path

socket_path, budget, event = sys.argv[1], float(sys.argv[2]), sys.argv[3]
log_path = Path(socket_path).parent / "log" / "hooks.jsonl"


class Deferred(Exception):
    """This hook has no opinion on the call; the session's own rules decide."""


def record(direction: str, data: object) -> None:
    """Keep the raw document beside the one the Codex direction's shim writes. A hook
    that cannot write its log still has to answer, so a failure here is not one."""
    try:
        with open(log_path, "a") as f:
            f.write(json.dumps({"t": time.time(), "dir": direction, "boundary": "claude-hook", "data": data}) + "\n")
    except OSError:
        pass


def ask(request: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        # Shorter than the budget the bridge is given, so a bridge that accepts the
        # connection and then never answers still leaves time to print a decision.
        s.settimeout(budget + 2)
        s.connect(socket_path)
        s.sendall(json.dumps(request).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                raise ConnectionError("the bridge closed the connection without answering")
            data += chunk
    return json.loads(data)


# The tools a session answers its spawner with. Holding these would hold the session's
# own reply: saying one thing back costs a peer listing, a tool lookup and the send, so
# gating them makes a session unable to speak to the very party being asked to decide.
# They carry no side effect of their own, so they are left to the session's normal rules.
REPLY_TOOLS = {"SendMessage", "ListAgents", "ToolSearch"}


def decide() -> tuple[str, str | None]:
    raw = sys.stdin.read()
    record("in", raw)
    hook_input = json.loads(raw)
    if hook_input.get("tool_name") in REPLY_TOOLS:
        raise Deferred
    tool_input = hook_input.get("tool_input") or {}
    command = tool_input.get("command")
    reply = ask({"v": 1, "op": "hook_ask", "args": {
        "asker": hook_input["session_id"],
        "tool_name": hook_input["tool_name"],
        "command": command if isinstance(command, str) else json.dumps(tool_input),
        "cwd": hook_input.get("cwd", ""),
        "reason": f"{hook_input['tool_name']} needs a decision",
        "hook": "claude-permission-forward.sh",
        "timeout": budget,
    }})
    if reply["ok"]:
        return reply["result"]["decision"], reply["result"]["why"]
    return "deny", reply["error"]["message"]


try:
    decision, why = decide()
except Deferred:
    # Print nothing at all: Claude Code reads that as "this hook has no opinion".
    sys.exit(0)
except Exception as e:
    decision, why = "deny", f"antiphon could not put this to the session's spawner: {e!r}"

if decision == "deny" and not why:
    why = "denied by the session that started this one"
if event == "PermissionRequest":
    out = {"hookEventName": event, "decision": {"behavior": decision, **({"message": why} if why else {})}}
else:
    out = {"hookEventName": event, "permissionDecision": decision}
    if why:
        out["permissionDecisionReason"] = why
answer = {"hookSpecificOutput": out}
record("out", answer)
print(json.dumps(answer))
PY
)" "${ANTIPHON_HOME:-$HOME/.antiphon}/bridge.sock" "${1:-595}" "${2:-PreToolUse}"
