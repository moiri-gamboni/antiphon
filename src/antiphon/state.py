"""The bridge's durable state: the threads it hosts and whether it is degraded.

One JSON file under the antiphon home, written by the bridge alone. It holds
what must survive a bridge restart: which Codex threads are hosted, who
spawned them, and what the last turn on each produced. Everything tied to a
live process (child pipes, daemon subscriptions) is rebuilt at start.
"""

from __future__ import annotations

import dataclasses
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

STATE_VERSION = 1


def home_dir() -> Path:
    override = os.environ.get("ANTIPHON_HOME")
    if override:
        return Path(override)
    return Path.home() / ".antiphon"


def ensure_home() -> Path:
    """The antiphon home with its log directory, private to the user."""
    home = home_dir()
    os.makedirs(home, 0o700, exist_ok=True)
    os.makedirs(home / "log", 0o700, exist_ok=True)
    return home


def record_spawner(home: Path, thread_id: str, spawner: str, name: str) -> None:
    """Keep who a thread was started or resumed for, after `stop` has dropped the thread itself:
    Codex's session files, where its use is recorded, do not say."""
    with (home / "spawners.jsonl").open("a") as f:
        f.write(json.dumps({"t": time.time(), "thread_id": thread_id, "spawner": spawner, "name": name}) + "\n")


def read_spawners(home: Path) -> dict[str, list[dict]]:
    """Thread id to its recorded spawners, oldest first."""
    path = home / "spawners.jsonl"
    found: dict[str, list[dict]] = {}
    for line in path.read_text().splitlines() if path.exists() else []:
        entry = json.loads(line)
        found.setdefault(entry["thread_id"], []).append(entry)
    return found


@dataclass
class SubAgent:
    """A thread Codex's own multi-agent tools spawned under one of ours; listed, never driven."""

    thread_id: str
    nickname: str | None
    role: str | None
    status: str


@dataclass
class ThreadState:
    thread_id: str
    name: str
    cwd: str
    origin: str  # "spawned" | "adopted"
    spawner: str  # a Claude session id, a Codex thread id, or "human"
    read_only: bool
    child_pid: int | None = None
    status: str = "idle"  # "idle" | "busy" | "approval" | "unloaded"
    active_turn_id: str | None = None
    pending: list[dict] = field(default_factory=list)
    queued: list[str] = field(default_factory=list)  # messages waiting for the running turn to end (`send --queue`), or for a restarting daemon (reports to this thread)
    last_error: dict | None = None
    report: bool = True
    effort: str | None = None
    effort_sent: bool = False  # the effort dial goes on the first turn the bridge starts, whichever daemon connection that is
    worktree: str | None = None
    # The developer instructions thread/start sent, sent again whenever the daemon rebuilds
    # the thread from its rollout; None for a thread antiphon did not start.
    instructions: str | None = None
    outcome: str | None = None  # the last turn's status: "completed" | "failed" | "interrupted"
    final: str | None = None  # the last turn's outcome text: its final answer or "<status>: <error>"
    sub_agents: dict[str, SubAgent] = field(default_factory=dict)


@dataclass
class SessionState:
    """A Claude Code session antiphon started for a caller.

    The session writes its own registry record, so nothing here duplicates it: this is
    the ownership, the process to end on `stop`, and the escalations it is waiting on.
    """

    session_id: str
    name: str
    cwd: str
    spawner: str  # a Codex thread id or "human"
    job_id: str | None = None  # what `claude stop` and `claude attach` take
    pending: list[dict] = field(default_factory=list)


# What the bridge holds ownership and escalations for, whichever kind of session it is.
Peer = ThreadState | SessionState


@dataclass
class State:
    threads: dict[str, ThreadState] = field(default_factory=dict)
    sessions: dict[str, SessionState] = field(default_factory=dict)
    stopped: dict[str, str] = field(default_factory=dict)  # former name -> thread id, so `send` can name the resume command
    # thread id -> the instructions a stopped thread was started with, for `resume` to send
    # again; kept until the thread is resumed or the daemon reports it deleted.
    stopped_instructions: dict[str, str] = field(default_factory=dict)
    degraded: list[str] = field(default_factory=list)
    turn_ends: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | str) -> State:
        path = Path(path)
        if not path.exists():
            return cls()
        data = json.loads(path.read_text())
        threads = {}
        for thread_id, raw in data["threads"].items():
            sub_agents = {k: SubAgent(**v) for k, v in raw.pop("sub_agents").items()}
            threads[thread_id] = ThreadState(**raw, sub_agents=sub_agents)
        sessions = {k: SessionState(**v) for k, v in data.get("sessions", {}).items()}
        return cls(threads=threads, sessions=sessions, stopped=data["stopped"],
                   stopped_instructions=data.get("stopped_instructions", {}), degraded=data["degraded"],
                   turn_ends=data.get("turn_ends", {}))

    def save(self, path: Path | str) -> None:
        path = Path(path)
        data = {
            "v": STATE_VERSION,
            "threads": {k: dataclasses.asdict(t) for k, t in self.threads.items()},
            "sessions": {k: dataclasses.asdict(s) for k, s in self.sessions.items()},
            "stopped": self.stopped,
            "stopped_instructions": self.stopped_instructions,
            "degraded": self.degraded,
            "turn_ends": self.turn_ends,
        }
        # Written whole then renamed, so a crash mid-write leaves the previous file intact.
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, path)
