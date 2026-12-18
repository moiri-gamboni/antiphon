"""Display lines from daemon items, kept only while the bridge hosts the thread."""

import os
import re
import secrets
import shlex
from collections import deque


def _executable(command: str) -> str:
    try:
        words = shlex.split(command)
        if not words:
            return ""
        name = os.path.basename(words[0])
        if len(words) == 3 and name in ("bash", "sh", "zsh") and words[1] in ("-c", "-lc"):
            shell = shlex.shlex(words[2], posix=True, punctuation_chars=True)
            shell.whitespace_split = True
            return os.path.basename(shell.get_token() or "")
        return name
    except ValueError:
        # Unbalanced shell quotes must never put the raw command in the feed.
        return ""


def _command(action: dict) -> str:
    match action["type"]:
        case "read":
            return f"read {action['name']}"
        case "listFiles":
            return f"list {action['path']}"
        case "search":
            return f"search {action['query']} in {action['path']}"
        case _:
            return "$ " + _executable(action["command"])


def _started(item: dict) -> str | None:
    match item["type"]:
        case "commandExecution":
            actions = item["commandActions"]
            return _command(actions[0]) if actions else None
        case "reasoning":
            return "thinking"
        case "fileChange":
            return "edit " + ", ".join(os.path.basename(c["path"]) for c in item["changes"])
        case "mcpToolCall":
            return f"tool {item['server']}.{item['tool']}"
        case "collabAgentToolCall":
            return f"sub-agent {item['tool']}"
        case "agentMessage" | "webSearch" | "userMessage" | "subAgentActivity":
            return None
        case _:
            return item["type"]


def _completed(item: dict) -> str | None:
    match item["type"]:
        case "commandExecution":
            code = item["exitCode"]
            return "✓ exit 0" if code == 0 else f"✗ exit {code}"
        case "agentMessage" if item.get("phase") != "final_answer":
            return item["text"]
        case "reasoning" if any(item["summary"]):
            return " ".join(item["summary"])
        case "webSearch":
            return f"search {item['query']}"
    return None


def line(method: str, item: dict) -> str | None:
    text = _started(item) if method == "item/started" else _completed(item)
    if text is None:
        return None
    limit = 2000 if item["type"] == "agentMessage" else 300
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text[:limit])


class Log:
    def __init__(self):
        self._token = secrets.token_hex(8)
        self._lines: dict[str, deque[str]] = {}
        self._sequence: dict[str, int] = {}

    def add(self, thread_id: str, line: str) -> None:
        self._lines.setdefault(thread_id, deque(maxlen=200)).append(line)
        self._sequence[thread_id] = self._sequence.get(thread_id, 0) + 1

    def after(self, thread_id: str, cursor: str | None) -> tuple[list[str], str, bool]:
        lines = list(self._lines.get(thread_id, ()))
        end = self._sequence.get(thread_id, 0)
        start = end - len(lines)
        gap = False
        if cursor is not None:
            token, _, sequence = cursor.partition("-")
            offset = int(sequence) if sequence.isdecimal() and len(sequence) <= len(str(end)) else -1
            if token == self._token and start <= offset <= end:
                lines = lines[offset - start:]
            else:
                gap = True
        return lines, f"{self._token}-{end}", gap

    def drop(self, thread_id: str) -> None:
        self._lines.pop(thread_id, None)
        self._sequence.pop(thread_id, None)
