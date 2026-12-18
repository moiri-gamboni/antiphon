"""Display lines from daemon items, kept only while the bridge hosts the thread."""

import os
import re
import secrets
import shlex
from collections import deque


def _executable(command: str) -> str:
    # Match the entire first word before taking its base name. Even a path can
    # be an assignment value, and shell punctuation can touch the executable.
    word = r"\s*([a-zA-Z0-9_./+-]+)(?=$|[\s;&|<>()])"
    first = re.match(word, command)
    if first and os.path.basename(first[1]) in ("bash", "sh", "zsh"):
        try:
            words = shlex.split(command)
        except ValueError:
            return ""  # An unmatched quote makes the wrapper ambiguous.
        if len(words) == 3 and words[1] in ("-c", "-lc"):
            first = re.match(word, words[2])
    if not first or first[1].isdigit():
        return ""
    return os.path.basename(first[1])


def _command(action: dict, cwd: str | None) -> str:
    # The schema makes list paths and both search fields optional and nullable.
    match action["type"]:
        case "read":
            return f"read {action['name']}"
        case "listFiles":
            path = action.get("path")
            if not path and cwd:
                path = os.path.basename(os.path.normpath(cwd)) or cwd
            return f"list {path}" if path else "list"
        case "search":
            label = "search"
            if query := action.get("query"):
                label += f" {query}"
            if path := action.get("path"):
                label += f" in {path}"
            return label
        case _:
            return ("$ " + _executable(action["command"])).rstrip()


def _started(item: dict) -> str | None:
    match item["type"]:
        case "commandExecution":
            actions = item["commandActions"]
            return _command(actions[0], item.get("cwd")) if actions else None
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
            code = item.get("exitCode")  # Optional as well as nullable in the schema.
            if code is None:
                return f"✗ {item['status']}"
            return None if code == 0 else f"✗ exit {code}"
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
        self._cursor_tokens: dict[str, str] = {}
        self._lines: dict[str, deque[str]] = {}
        self._sequence: dict[str, int] = {}

    def add(self, thread_id: str, line: str) -> None:
        self._lines.setdefault(thread_id, deque(maxlen=200)).append(line)
        self._sequence[thread_id] = self._sequence.get(thread_id, 0) + 1

    def after(self, thread_id: str, cursor: str | None) -> tuple[list[str], str, bool]:
        if thread_id not in self._cursor_tokens:
            self._cursor_tokens[thread_id] = secrets.token_hex(8)
        lines = list(self._lines.get(thread_id, ()))
        end = self._sequence.get(thread_id, 0)
        current_token = self._cursor_tokens[thread_id]
        next_cursor = f"{current_token}-{end}"
        if cursor is None:
            return lines, next_cursor, False

        token, _, sequence = cursor.partition("-")
        if token != current_token or not sequence.isdecimal() or len(sequence) > len(str(end)):
            return lines, next_cursor, True
        offset = int(sequence)
        start = end - len(lines)
        if not start <= offset <= end:
            return lines, next_cursor, True
        return lines[offset - start:], next_cursor, False

    def drop(self, thread_id: str) -> None:
        self._cursor_tokens.pop(thread_id, None)
        self._lines.pop(thread_id, None)
        self._sequence.pop(thread_id, None)
