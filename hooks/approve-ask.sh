#!/usr/bin/env bash
# Claude Code PreToolUse hook (matcher: Bash): a real permission prompt before an
# `antiphon approve <token>` or `antiphon deny <token>` reaches Codex.
#
# An escalation arrives in a Claude session as a cross-session message, which Claude
# Code never treats as the user's consent; without this hook the session decides on its
# own. With it, the prompt shows the command, its directory and Codex's stated reason,
# read from the pending record in the bridge's state file. Any other command passes
# untouched (exit 0, no output); an approval whose record cannot be read still prompts.
# With --hooks-only it prompts for one thing, the approval of a call that one of the user's
# own Claude hooks held in a thread with an "ask", and leaves the reviewer's denials and
# every `deny` to the session. Installed by `install.sh --human-approvals`; the
# settings.json entry it adds:
#
#   {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
#       {"type": "command", "command": "<repo>/hooks/approve-ask.sh", "timeout": 5}]}]}}
set -uo pipefail

input=$(cat || true)
home=${ANTIPHON_HOME:-$HOME/.antiphon}
if [ -d "$home/log" ]; then
    printf '%s\n' "in $input" >> "$home/log/approve-ask.log"
fi
output=$(ANTIPHON_HOOK_INPUT="$input" python3 - "$home/state.json" "${1:-}" <<'PY'
import json, os, re, sys

command = json.loads(os.environ["ANTIPHON_HOOK_INPUT"]).get("tool_input", {}).get("command", "")
answers = re.findall(r"(?:^|[;&|/]\s*|\s)antiphon\s+(approve|deny)\s+([0-9a-f]{6}\b|[\"']?\$\S+)", command)
hooks_only = sys.argv[2] == "--hooks-only"


def find(token: str) -> tuple[dict, dict]:
    for thread in json.load(open(sys.argv[1]))["threads"].values():
        for record in thread["pending"]:
            if record["token"] == token and not record["resolved"]:
                return thread, record
    raise KeyError(token)


# Once the command is an approval, the prompt always appears: a record this hook cannot
# read (no state file, a token the bridge does not know, a field renamed) must not let
# the approval through silently.
lines = []
for verb, token in answers:
    if hooks_only and verb == "deny":
        continue
    try:
        thread, record = find(token)
        if hooks_only and record["kind"] != "hook":
            continue
        told = [f'answers an escalation on Codex thread "{thread["name"]}"', f"command: {record['command']}"]
        if record["cwd"]:
            told.append(f"cwd: {record['cwd']}")
        told.append(f"reason: {record['rationale']}")
    except (OSError, ValueError, KeyError, TypeError):
        told = [f"pending record for {token} not readable in {sys.argv[1]}"]
    lines += [f"antiphon {verb} {token} {told[0]}", *told[1:]]
if lines:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "ask",
        "permissionDecisionReason": "\n".join(lines),
    }}))
PY
)
if [ -d "$home/log" ]; then
    printf '%s\n' "out $output" >> "$home/log/approve-ask.log"
fi
[ -n "$output" ] && printf '%s\n' "$output"
exit 0
