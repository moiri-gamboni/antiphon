"""What Codex sessions used, read from the session files Codex writes itself.

Codex appends one `token_usage_record` per model call to the session's file under
`<codex home>/sessions`, whoever started the session: antiphon, a terminal, `codex exec`.
A sub-agent and the automatic approval reviewer each have a file of their own that names
the session they ran for, and their use is counted under it.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# Credits per million input, cached input and output tokens at Standard speed, and what a
# credit is worth: https://developers.openai.com/codex/pricing, read 2026-12-15.
CREDITS = {
    "gpt-6.3-astra": (200, 10, 1000),
    "gpt-6.2-astra": (200, 10, 1000),
    "gpt-6-astra": (250, 25, 1250),
    "gpt-6.2-sol": (50, 2.5, 250),
    "gpt-6.1-sol": (50, 2.5, 250),
    "gpt-6-sol": (50, 5, 250),
    "gpt-6.1-terra": (25, 1.25, 125),
    "gpt-6-luna": (2.5, 0.25, 12.5),
    "gpt-5.6-sol": (125, 12.5, 750),
    "gpt-5.6-terra": (50, 5, 300),
    "gpt-5.6-luna": (5, 0.5, 30),
}
CREDITS_PER_DOLLAR = 25

TOKENS = ("input", "cached", "output", "reasoning")  # cached is part of input, reasoning part of output
TAGS = ("session_meta", "turn_context", "token_usage_record", "task_started", "task_complete", "turn_aborted")
MARKS = [f'"{tag}"'.encode() for tag in TAGS]


@dataclass
class Turn:
    start: float
    end: float = 0.0
    model: str | None = None


@dataclass
class Call:
    at: float
    turn_id: str
    model: str
    input: int
    cached: int
    output: int
    reasoning: int

    @property
    def dollars(self) -> float | None:
        """The call at the published rates; None for a model the rate table does not list."""
        rates = CREDITS.get(self.model)
        if rates is None:
            return None
        credits = (self.input - self.cached) * rates[0] + self.cached * rates[1] + self.output * rates[2]
        return credits / 1e6 / CREDITS_PER_DOLLAR


@dataclass
class Session:
    """One session file: a thread, or a sub-agent or reviewer that ran for the thread `root`."""

    root: str
    kind: str
    cwd: str
    calls: list[Call] = field(default_factory=list)
    turns: dict[str, Turn] = field(default_factory=dict)
    finished: float | None = None  # when a turn last completed


@dataclass
class Window:
    """One of the plan's usage windows, from the daemon's `account/rateLimits/read`."""

    name: str
    start: float
    used_percent: float


@dataclass
class Row:
    tokens: Counter = field(default_factory=Counter)  # by TOKENS
    dollars: float = 0.0
    unpriced: set[str] = field(default_factory=set)
    turns: int = 0
    seconds: float = 0.0
    in_window: Counter = field(default_factory=Counter)  # window name -> dollars spent inside it


def _epoch(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


def read_session(path: Path) -> Session | None:
    session = None
    turns: dict[str, Turn] = {}
    with path.open("rb") as f:
        for line in f:
            # The type is in the first bytes of a line. Most lines are conversation content,
            # some very large, and parsing those would take most of the time.
            if not any(mark in line[:300] for mark in MARKS):
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # the last line of a session that is being written
            payload = entry["payload"]
            tag = payload.get("type") if entry["type"] == "event_msg" else entry["type"]
            if tag == "session_meta" and session is None:
                kind = "thread" if payload["id"] == payload["session_id"] else \
                    "reviewer" if payload.get("thread_source") == "guardian_review" else "sub-agent"
                session = Session(payload["session_id"], kind, payload["cwd"])
            # A sub-agent's file goes on with a copy of its parent's session_meta and turns,
            # which is why a turn counts only once it has a call in this file.
            if session is None or tag == "session_meta" or tag not in TAGS:
                continue
            turn_id, at = payload["turn_id"], _epoch(entry["timestamp"])
            turn = turns.setdefault(turn_id, Turn(start=at))
            turn.end = at  # for a turn that was killed, the last thing it recorded
            if tag == "turn_context":
                turn.model = payload["model"]
            elif tag == "token_usage_record":
                usage = payload["usage"]
                # Records name their model since some version after 0.172; before that the turn does.
                model = payload.get("model") or turn.model or "unknown"
                session.calls.append(Call(at, turn_id, model, usage["input_tokens"], usage["cached_input_tokens"],
                                          usage["output_tokens"], usage["reasoning_output_tokens"]))
                session.turns[turn_id] = turn
            elif tag == "task_complete":
                session.finished = at
    return session


def read_sessions(codex_home: Path, since: float) -> list[Session]:
    # Archiving a thread moves its file to the second directory (seen on 0.177.4).
    files = (p for folder in ("sessions", "archived_sessions") for p in (codex_home / folder).glob("**/*.jsonl"))
    return [s for p in files if p.stat().st_mtime >= since and (s := read_session(p)) is not None]


def windows(limits: dict | None) -> list[Window]:
    found = []
    for window in ((limits or {}).get("primary"), (limits or {}).get("secondary")):
        if window and window.get("windowDurationMins") and window.get("resetsAt"):
            minutes = window["windowDurationMins"]
            name = f"{minutes // 1440}d" if minutes >= 1440 else f"{minutes // 60}h"
            found.append(Window(name, window["resetsAt"] - minutes * 60, window["usedPercent"]))
    return found


def tally(sessions: Iterable[Session], key: Callable[[Session, float, str], str], since: float, until: float,
          plan: list[Window]) -> tuple[dict[str, Row], Row]:
    """The use between `since` and `until`, one row per `key(session, time, model)`, and its total.

    A turn belongs where its first call does, and only a thread's own turns are counted: what
    its sub-agents and reviewers did happened inside them.
    """
    rows: dict[str, Row] = {}
    total = Row()
    for session in sessions:
        counted = set()
        for call in session.calls:
            first = call.turn_id not in counted
            counted.add(call.turn_id)
            if not since <= call.at < until:
                continue
            turn = session.turns[call.turn_id]
            for row in (rows.setdefault(key(session, call.at, call.model), Row()), total):
                row.tokens.update(input=call.input, cached=call.cached, output=call.output, reasoning=call.reasoning)
                if call.dollars is None:
                    row.unpriced.add(call.model)
                row.dollars += call.dollars or 0.0
                for window in plan:
                    if call.at >= window.start:
                        row.in_window[window.name] += call.dollars or 0.0
                if first and session.kind == "thread":
                    row.turns += 1
                    row.seconds += turn.end - turn.start
    return rows, total


def shares(row: Row, plan: list[Window], spent: Counter) -> dict[str, float]:
    """The row's estimated part of each window, in percentage points of the whole window:
    the window's reported use, split by what each call cost. `spent` is everything in it."""
    return {w.name: w.used_percent * row.in_window[w.name] / spent[w.name] for w in plan if spent[w.name]}


def thread_names(codex_home: Path) -> dict[str, str]:
    """Thread id to its latest name, from the index Codex keeps."""
    path = codex_home / "session_index.jsonl"
    if not path.exists():
        return {}
    return {entry["id"]: entry["thread_name"] for entry in map(json.loads, path.read_text().splitlines())}


def day(at: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(at))
