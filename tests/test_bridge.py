import asyncio
import copy
import json
import logging
import os
import socket
import subprocess
import uuid
from pathlib import Path

import pytest

from antiphon import ipc
from antiphon.bridge import IDLE_DETAIL_CHARS, AlreadyRunning, Bridge
from antiphon.callers import Caller
from antiphon.codex.daemon import HEADLESS_INSTRUCTIONS, THREAD_CONFIG
from antiphon.state import read_spawners
from fake_claude import FakeClaude, captured_frames, send_frame
from fake_daemon import FakeDaemon, load_fixture

THREAD_START = load_fixture("thread-start.jsonl")
APPROVAL = load_fixture("user-reviewer-request-approval.jsonl")
ADOPTION = load_fixture("adoption.jsonl")
SUB_AGENT = load_fixture("sub-agent.jsonl")
TURNS_LIST = load_fixture("turns-list.jsonl")
RESTART = load_fixture("daemon-restart.jsonl")
RESTART_MID_TURN = load_fixture("restart-mid-turn.jsonl")
HOOK_ORDER = load_fixture("permission-hook-order.jsonl")
DELETE = load_fixture("thread-delete.jsonl")
SKILLS = load_fixture("skills-extra-roots.jsonl")

THREAD_ID = THREAD_START.result(2)["thread"]["id"]
TURN_STARTED = APPROVAL.result(3)
TURN_ID = TURN_STARTED["turn"]["id"]
COMPLETED_TURN = {**TURNS_LIST.result(3)["data"][0], "id": TURN_ID}
NO_ROLLOUT = ADOPTION.error(3)
ADOPTED_THREAD = ADOPTION.result(2)["thread"]
ADOPTED_ID = ADOPTED_THREAD["id"]
SUB_AGENT_THREAD = SUB_AGENT.result(2, occurrence=1)["thread"]
SUB_AGENT_ID = SUB_AGENT_THREAD["id"]
SUB_AGENT_PARENT = SUB_AGENT_THREAD["parentThreadId"]
FAILED_TURN = [n for n in HOOK_ORDER.notifications("turn/completed") if n["turn"]["status"] == "failed"][0]
COMPLETED_NOTICE = [n for n in HOOK_ORDER.notifications("turn/completed") if n["turn"]["status"] == "completed"][0]
ERROR_NOTICE = HOOK_ORDER.notifications("error")[0]
DELETED_NOTICE = {**DELETE.notifications("thread/deleted")[0], "threadId": THREAD_ID}
STEERED = {"turnId": TURN_ID}

HUMAN = Caller(kind="human", claude_pid=None, claude_session_id=None, codex_thread=None)
CLAUDE = Caller(kind="claude", claude_pid=4242, claude_session_id="8d0b3e2e-2f3f-4d33-9a5a-8f0b7d1a8e11", codex_thread=None)


def run(coro):
    return asyncio.run(coro)


async def until(condition, timeout: float = 3):
    async def poll():
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout)


def turns_list(*turns):
    return {"result": {"data": list(turns), "nextCursor": None, "backwardsCursor": None}}


def for_thread(params: dict, thread_id: str = THREAD_ID) -> dict:
    """A captured notification's params re-addressed to the thread under test."""
    params = copy.deepcopy(params)
    params["threadId"] = thread_id
    return params


def default_replies():
    return {
        "thread/start": {"result": THREAD_START.result(2)},
        "thread/name/set": {"result": {}},
        "thread/turns/list": turns_list(COMPLETED_TURN),
        "turn/start": {"result": TURN_STARTED},
        "turn/steer": {"result": STEERED},
        "turn/interrupt": {"result": {}},
        "thread/loaded/list": {"result": {"data": [], "nextCursor": None}},
        "thread/resume": {"result": RESTART.result(6)},
        "thread/unsubscribe": {"result": {}},
        "thread/read": {"result": ADOPTION.result(2)},
        "skills/extraRoots/set": {"result": SKILLS.result(3)},
    }


class Rig:
    """The real bridge over the fake daemon in a temporary home, no Claude session."""

    def __init__(self, short_tmp: Path):
        self.tmp = short_tmp
        self.home = short_tmp / "antiphon"
        self.sessions_dir = short_tmp / "cc" / "sessions"
        self.codex_home = short_tmp / "codex"
        self.daemon_sock = self.codex_home / "app-server-control" / "app-server-control.sock"
        self.daemon_sock.parent.mkdir(parents=True)
        self.fake = FakeDaemon(self.daemon_sock)
        self.fake.replies.update(default_replies())
        self.bridge = self.make_bridge()

    def make_bridge(self) -> Bridge:
        bridge = Bridge(
            self.home,
            sessions_dir=self.sessions_dir,
            codex_home=self.codex_home,
            ensure_running=lambda codex_home, rawlog=None: str(self.daemon_sock),
        )
        bridge.reconnect_backoff = (0.05, 0.2)
        bridge.reconcile_interval = 3600
        return bridge

    async def __aenter__(self):
        await self.fake.start()
        await self.bridge.start()
        await until(lambda: self.bridge.last_reconcile is not None)
        return self

    async def __aexit__(self, *exc):
        await self.bridge.close()
        await self.fake.stop()

    async def start_thread(self, name="helper", caller=HUMAN, **overrides) -> dict:
        args = dict(cwd=str(self.tmp / "work"), name=name, read_only=False, report=True, worktree=False, review_by_parent=False)
        args.update(overrides)
        return await self.bridge.dispatch("start", args, caller)

    def methods(self) -> list[str]:
        """The thread calls made, without the handshake and the skill roots every connection and start sends."""
        return [r["method"] for r in self.fake.requests if r["method"] not in ("initialize", "skills/extraRoots/set")]


# --- start ----------------------------------------------------------------------


def test_start_creates_a_named_thread_records_the_spawner_and_answers_with_it(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            result = await rig.start_thread(name="helper", caller=CLAUDE, read_only=True, model="gpt-5.6-terra", effort="high")
            return result, rig.fake.received("thread/start")[0]["params"], rig.fake.received("thread/name/set")[0]["params"], rig.bridge.state.threads[THREAD_ID]

    result, start_params, name_params, thread = run(body())
    assert result == {"name": "helper", "thread_id": THREAD_ID, "cwd": str(short_tmp / "work")}
    assert start_params["cwd"] == str(short_tmp / "work")
    assert start_params["sandbox"] == "read-only"
    assert start_params["model"] == "gpt-5.6-terra"
    assert name_params == {"threadId": THREAD_ID, "name": "helper"}
    assert thread.spawner == CLAUDE.claude_session_id
    assert thread.origin == "spawned"
    assert thread.read_only is True
    assert thread.effort == "high"
    assert thread.child_pid is None
    assert json.loads((short_tmp / "antiphon" / "state.json").read_text())["threads"][THREAD_ID]["name"] == "helper"


def test_start_with_instructions_sends_them_after_antiphons_own_and_keeps_them(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(instructions="Answer in French.")
            return rig.fake.received("thread/start")[0]["params"], json.loads((rig.home / "state.json").read_text())

    start_params, state = run(body())
    expected = HEADLESS_INSTRUCTIONS + "\n\nAnswer in French."
    assert start_params["developerInstructions"] == expected
    assert state["threads"][THREAD_ID]["instructions"] == expected


def claude_skill(rig: "Rig", name: str) -> Path:
    directory = rig.sessions_dir.parent / "skills" / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test skill\n---\n")
    return directory


def test_connecting_hands_the_daemon_the_claude_skill_roots(short_tmp):
    async def body():
        rig = Rig(short_tmp)
        tidy = claude_skill(rig, "tidy")
        async with rig:
            sent = await rig.fake.wait_request("skills/extraRoots/set")
            return tidy, sent["params"]

    tidy, params = run(body())
    assert params == {"extraRoots": [str(tidy)]}


def test_start_refreshes_the_skill_roots_before_the_thread_starts(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.fake.wait_request("skills/extraRoots/set")
            added = claude_skill(rig, "added-later")
            await rig.start_thread()
            methods = [m["method"] for m in rig.fake.requests if m["method"] in ("skills/extraRoots/set", "thread/start")]
            return added, methods, rig.fake.received("skills/extraRoots/set")[-1]["params"]

    added, methods, params = run(body())
    assert methods == ["skills/extraRoots/set", "skills/extraRoots/set", "thread/start"]
    assert params == {"extraRoots": [str(added)]}


def test_a_daemon_without_skill_roots_still_starts_threads_and_the_caller_is_told(short_tmp):
    async def body():
        rig = Rig(short_tmp)
        del rig.fake.replies["skills/extraRoots/set"]
        async with rig:
            return await rig.start_thread()

    result = run(body())
    assert result["thread_id"] == THREAD_ID
    assert "skills/extraRoots/set" in result["skills_warning"]


def test_an_unreadable_claude_config_keeps_the_skill_roots_already_set(short_tmp):
    async def body():
        rig = Rig(short_tmp)
        claude_skill(rig, "tidy")
        async with rig:
            await rig.fake.wait_request("skills/extraRoots/set")
            (rig.sessions_dir.parent / "settings.json").write_text("{half written")
            result = await rig.start_thread()
            return result, len(rig.fake.received("skills/extraRoots/set"))

    result, sets = run(body())
    assert result["thread_id"] == THREAD_ID
    assert sets == 1
    assert "skills_warning" in result


def test_start_dedupes_the_name_against_hosted_threads(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            second = THREAD_START.result(2)
            second = json.loads(json.dumps(second).replace(THREAD_ID, "01a0c390-0000-7000-8000-000000000002"))
            rig.fake.replies["thread/start"] = [{"result": THREAD_START.result(2)}, {"result": second}]
            first = await rig.start_thread(name="helper")
            again = await rig.start_thread(name="helper")
            return first["name"], again["name"]

    assert run(body()) == ("helper", "helper-2")


def test_start_without_a_name_uses_the_directory_name(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            return (await rig.start_thread(name=None, cwd="/srv/projects/webapp"))["name"]

    assert run(body()) == "codex-webapp"


def test_start_with_worktree_checks_out_a_branch_beside_the_repo(short_tmp):
    repo = short_tmp / "myrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "--allow-empty", "-q", "-m", "root"], cwd=repo, check=True)
    (repo / "sub").mkdir()

    async def body():
        async with Rig(short_tmp) as rig:
            result = await rig.start_thread(name="helper", cwd=str(repo / "sub"), worktree=True)
            return result, rig.fake.received("thread/start")[0]["params"]["cwd"], rig.bridge.state.threads[THREAD_ID].worktree

    result, started_cwd, worktree = run(body())
    expected = str(short_tmp / "myrepo-worktrees" / "helper")
    assert result["cwd"] == expected == started_cwd == worktree
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=expected, capture_output=True, text=True).stdout.strip()
    assert branch == "codex/helper"


def test_a_failed_thread_start_removes_the_worktree_it_created(short_tmp):
    repo = short_tmp / "myrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "--allow-empty", "-q", "-m", "root"], cwd=repo, check=True)

    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/start"] = {"error": {"code": -32600, "message": "no such model"}}
            with pytest.raises(ipc.IpcError) as info:
                await rig.start_thread(name="helper", cwd=str(repo), worktree=True)
            return info.value

    error = run(body())
    assert error.kind == "precondition"
    expected = short_tmp / "myrepo-worktrees" / "helper"
    assert not expected.exists()
    branches = subprocess.run(["git", "branch", "--list", "codex/helper"], cwd=repo, capture_output=True, text=True).stdout
    assert branches.strip() == ""


def test_a_transport_failure_during_thread_start_removes_the_worktree(short_tmp):
    repo = short_tmp / "myrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "--allow-empty", "-q", "-m", "root"], cwd=repo, check=True)

    async def body():
        from antiphon.codex.ws import TransportClosed

        async with Rig(short_tmp) as rig:
            async def boom(*args, **kwargs):
                raise TransportClosed("connection lost")

            rig.bridge.daemon.thread_start = boom
            with pytest.raises(ipc.IpcError) as info:
                await rig.start_thread(name="helper", cwd=str(repo), worktree=True)
            return info.value

    error = run(body())
    assert error.kind == "daemon_unreachable"
    assert not (short_tmp / "myrepo-worktrees" / "helper").exists()
    branches = subprocess.run(["git", "branch", "--list", "codex/helper"], cwd=repo, capture_output=True, text=True).stdout
    assert branches.strip() == ""


def test_start_with_worktree_outside_a_repository_is_a_precondition_error(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            with pytest.raises(ipc.IpcError) as info:
                await rig.start_thread(name="helper", cwd=str(short_tmp), worktree=True)
            return info.value, rig.methods()

    error, methods = run(body())
    assert error.kind == "precondition"
    assert "not a git repository" in error.message
    assert "thread/start" not in methods


# --- send, wait, interrupt ------------------------------------------------------


def test_start_from_an_unrecognised_codex_caller_is_refused(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            with pytest.raises(ipc.IpcError) as info:
                await rig.start_thread(caller=CODEX_UNHOSTED)
            return info.value, rig.methods()

    error, methods = run(body())
    assert error.kind == "precondition"
    assert "CODEX_THREAD_ID" in error.message
    assert "thread/start" not in methods


def test_resume_from_an_unrecognised_codex_caller_is_refused(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            with pytest.raises(ipc.IpcError) as info:
                await rig.bridge.dispatch("resume", {"target": "01a0c399-780c-73f3-9209-e09112a796a0"}, CODEX_UNHOSTED)
            return info.value, rig.methods()

    error, methods = run(body())
    assert error.kind == "precondition"
    assert "CODEX_THREAD_ID" in error.message
    assert "thread/resume" not in methods


def test_send_on_an_idle_spawned_thread_starts_a_turn_with_the_network_enabled_sandbox(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            result = await rig.bridge.dispatch("send", {"target": "helper", "text": "do it"}, HUMAN)
            return result, rig.fake.received("turn/start")[0]["params"], rig.bridge.state.threads[THREAD_ID]

    result, params, thread = run(body())
    assert result["kind"] == "started"
    assert result["turn_id"] == TURN_ID
    assert result["thread_id"] == THREAD_ID
    assert params["sandboxPolicy"] == {"type": "workspaceWrite", "networkAccess": True}
    assert params["input"] == [{"type": "text", "text": "do it"}]
    assert thread.status == "busy"
    assert thread.active_turn_id == TURN_ID


def test_send_on_a_read_only_thread_uses_the_read_only_sandbox(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(read_only=True)
            await rig.bridge.dispatch("send", {"target": "helper", "text": "look"}, HUMAN)
            return rig.fake.received("turn/start")[0]["params"]["sandboxPolicy"]

    assert run(body()) == {"type": "readOnly", "networkAccess": True}


def test_send_on_an_active_thread_steers(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/turns/list"] = turns_list(TURN_STARTED["turn"])
            await rig.start_thread()
            return await rig.bridge.dispatch("send", {"target": "helper", "text": "also this"}, HUMAN)

    assert run(body())["kind"] == "steered"


def test_send_by_thread_id_prefix_and_ambiguity_lists_candidates(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(name="one")
            other = copy.deepcopy(rig.bridge.state.threads[THREAD_ID])
            other.thread_id, other.name = "01a0c390-ffff-7000-8000-000000000002", "two"
            rig.bridge.state.threads[other.thread_id] = other
            by_prefix = await rig.bridge.dispatch("status", {"target": THREAD_ID[:12]}, HUMAN)
            with pytest.raises(ipc.IpcError) as info:
                await rig.bridge.dispatch("status", {"target": "01a0c390"}, HUMAN)
            with pytest.raises(ipc.IpcError) as missing:
                await rig.bridge.dispatch("status", {"target": "nobody"}, HUMAN)
            return by_prefix["name"], info.value, missing.value

    name, ambiguous, missing = run(body())
    assert name == "one"
    assert ambiguous.kind == "ambiguous"
    assert sorted(ambiguous.raw) == ["one", "two"]
    assert missing.kind == "unknown_target"


def test_a_refused_thread_start_is_a_precondition_not_a_daemon_error(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/start"] = {"error": {"code": -32600, "message": "no such model"}}
            with pytest.raises(ipc.IpcError) as info:
                await rig.start_thread()
            return info.value

    error = run(body())
    assert error.kind == "precondition"
    assert "no such model" in error.message


def test_a_transport_failure_during_an_op_is_daemon_unreachable(short_tmp):
    from antiphon.codex.daemon import Daemon

    async def noop(*args):
        pass

    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            rig.bridge._closing = True
            await rig.fake.drop()
            await until(lambda: rig.bridge.daemon is None)
            dead = await Daemon.connect(str(rig.daemon_sock), noop, noop)
            await rig.fake.drop()
            await asyncio.wait_for(dead.closed.wait(), 2)
            rig.bridge.daemon = dead
            rig.bridge.subscribed[THREAD_ID] = dead.epoch
            with pytest.raises(ipc.IpcError) as info:
                await rig.bridge.dispatch("send", {"target": "helper", "text": "x"}, HUMAN)
            return info.value.kind

    assert run(body()) == "daemon_unreachable"


def test_a_rejected_turn_start_is_a_delivery_error_with_the_daemons_message(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["turn/start"] = {"error": {"code": -32600, "message": "direct app-server input is not allowed for multi-agent v2 sub-agents"}}
            await rig.start_thread()
            with pytest.raises(ipc.IpcError) as info:
                await rig.bridge.dispatch("send", {"target": "helper", "text": "x"}, HUMAN)
            return info.value

    error = run(body())
    assert error.kind == "delivery_rejected"
    assert "not allowed" in error.message


def test_wait_returns_the_final_answer_when_the_turn_completes(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            waiting = asyncio.create_task(rig.bridge.dispatch("wait", {"target": "helper", "timeout": 5}, HUMAN))
            await asyncio.sleep(0.05)
            await rig.fake.notify("turn/completed", completion(TURN_ID))
            return await waiting, rig.bridge.state.threads[THREAD_ID]

    result, thread = run(body())
    assert result == {"status": "completed", "final": "DONE", "thread_id": THREAD_ID}
    assert thread.status == "idle"
    assert thread.active_turn_id is None
    assert thread.final == "DONE"


def test_wait_on_a_failed_turn_reports_the_failure_text(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            failed = for_thread(FAILED_TURN)
            failed["turn"]["id"] = TURN_ID
            await rig.fake.notify("turn/completed", failed)
            await until(lambda: rig.bridge.state.threads[THREAD_ID].status == "idle")
            return await rig.bridge.dispatch("wait", {"target": "helper", "timeout": 5}, HUMAN), rig.bridge.state.threads[THREAD_ID].last_error

    result, last_error = run(body())
    assert result["status"] == "failed"
    assert result["final"].startswith("failed: You’ve hit your usage limit")
    assert last_error["message"].startswith("You’ve hit your usage limit")


def test_wait_on_a_turn_that_ended_with_no_message_reports_the_status_alone(short_tmp):
    # A turn the daemon ends without an error message (a restart takes one with it)
    # reads as a bare status, not a status with an empty reason hanging off a colon.
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            turn = {**FAILED_TURN, "turn": {**FAILED_TURN["turn"], "id": TURN_ID, "status": "interrupted", "error": {"message": ""}}}
            await rig.fake.notify("turn/completed", for_thread(turn))
            await until(lambda: rig.bridge.state.threads[THREAD_ID].status == "idle")
            return await rig.bridge.dispatch("wait", {"target": "helper", "timeout": 5}, HUMAN)

    assert run(body())["final"] == "interrupted"


def test_stop_wakes_a_pending_wait(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            waiting = asyncio.create_task(rig.bridge.dispatch("wait", {"target": "helper", "timeout": 5}, HUMAN))
            await asyncio.sleep(0.05)
            await rig.bridge.dispatch("stop", {"target": "helper"}, HUMAN)
            return await asyncio.wait_for(waiting, 1)

    assert run(body())["status"] == "stopped"


def test_own_thread_closed_wakes_a_pending_wait_without_a_stale_answer(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            rig.bridge.state.threads[THREAD_ID].final = "an earlier turn's answer"  # must not be returned
            waiting = asyncio.create_task(rig.bridge.dispatch("wait", {"target": "helper", "timeout": 5}, HUMAN))
            await asyncio.sleep(0.05)
            await rig.fake.notify("thread/closed", {"threadId": THREAD_ID})
            return await asyncio.wait_for(waiting, 1)

    result = run(body())
    assert result["status"] == "unloaded"
    assert result["final"] is None


def test_wait_times_out_with_kind_timeout(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            with pytest.raises(ipc.IpcError) as info:
                await rig.bridge.dispatch("wait", {"target": "helper", "timeout": 0.05}, HUMAN)
            return info.value.kind

    assert run(body()) == "timeout"


def test_interrupt_when_the_turn_just_ended_is_a_noop(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            rig.fake.replies["turn/interrupt"] = {"error": {"code": -32600, "message": "turn not active"}}
            rig.fake.replies["thread/turns/list"] = turns_list(COMPLETED_TURN)
            return await rig.bridge.dispatch("interrupt", {"target": "helper"}, HUMAN)

    assert run(body()) == {"noop": "idle"}


def test_interrupt_ends_the_active_turn(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            result = await rig.bridge.dispatch("interrupt", {"target": "helper"}, HUMAN)
            return result, rig.fake.received("turn/interrupt")[0]["params"]

    result, params = run(body())
    assert result == {"turn_id": TURN_ID}
    assert params == {"threadId": THREAD_ID, "turnId": TURN_ID}


def test_interrupt_on_an_idle_thread_is_a_noop_without_calling_the_daemon(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            result = await rig.bridge.dispatch("interrupt", {"target": "helper"}, HUMAN)
            return result, rig.fake.received("turn/interrupt")

    result, calls = run(body())
    assert result == {"noop": "idle"}
    assert calls == []


# --- notifications -------------------------------------------------------------


def test_status_changes_and_errors_update_the_thread(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            thread = rig.bridge.state.threads[THREAD_ID]
            await rig.fake.notify("thread/status/changed", {"threadId": THREAD_ID, "status": {"type": "active", "activeFlags": ["waitingOnApproval"]}})
            await until(lambda: thread.status == "approval")
            await rig.fake.notify("error", for_thread(ERROR_NOTICE))
            await until(lambda: thread.last_error is not None)
            await rig.fake.notify("thread/name/updated", {"threadId": THREAD_ID, "threadName": "renamed-by-codex"})
            await until(lambda: thread.name == "renamed-by-codex")
            await rig.fake.notify("thread/status/changed", {"threadId": THREAD_ID, "status": {"type": "idle"}})
            await until(lambda: thread.status == "idle")
            return thread.last_error

    last_error = run(body())
    assert last_error["message"].startswith("You’ve hit your usage limit")
    assert last_error["willRetry"] is False
    assert isinstance(last_error["at"], float)


def test_a_server_request_is_refused_with_method_not_found(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            request = APPROVAL.server_requests("item/commandExecution/requestApproval")[0]
            request_id = await rig.fake.server_request(request["method"], request["params"])
            return await asyncio.wait_for(rig.fake.response(request_id), 2)

    reply = run(body())
    assert reply["error"]["code"] == -32601
    assert "result" not in reply


# --- reconnect and reconcile ----------------------------------------------------


def test_daemon_reconnect_resubscribes_every_hosted_thread_on_a_new_epoch(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(instructions="Answer in French.")
            # Only the connection dropped: the daemon still has the thread loaded, so the
            # resume rejoins it and carries no instructions for the daemon to ignore.
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [THREAD_ID], "nextCursor": None}}
            first_epoch = rig.bridge.daemon.epoch
            await rig.fake.drop()
            await until(lambda: rig.bridge.daemon is not None and rig.bridge.daemon.epoch > first_epoch)
            await until(lambda: len(rig.fake.received("thread/resume")) == 1)
            ping = await rig.bridge.dispatch("ping", {}, HUMAN)
            return rig.fake.received("thread/resume")[0]["params"], ping, len(rig.fake.connections)

    resume_params, ping, connections = run(body())
    assert resume_params == {"threadId": THREAD_ID, "excludeTurns": True}
    assert ping["daemon"] is True
    assert connections == 2


def test_after_a_daemon_restart_the_resume_carries_the_threads_instructions(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(instructions="Answer in French.")
            first_epoch = rig.bridge.daemon.epoch
            # A restarted daemon lists nothing loaded: the resume rebuilds the thread from its rollout.
            await rig.fake.drop()
            await until(lambda: rig.bridge.daemon is not None and rig.bridge.daemon.epoch > first_epoch)
            await until(lambda: len(rig.fake.received("thread/resume")) == 1)
            return rig.fake.received("thread/resume")[0]["params"]

    assert run(body()) == {"threadId": THREAD_ID, "excludeTurns": True, "developerInstructions": HEADLESS_INSTRUCTIONS + "\n\nAnswer in French.", "config": THREAD_CONFIG}


def test_a_raising_sweep_does_not_kill_the_reconcile_loop(short_tmp):
    async def body():
        rig = Rig(short_tmp)
        rig.bridge.reconcile_interval = 0.02
        calls = []

        async def bad_sweep():
            calls.append(True)
            raise RuntimeError("sweep boom")

        rig.bridge.sweeps.append(bad_sweep)
        task = asyncio.create_task(rig.bridge._reconcile_loop())
        try:
            await until(lambda: len(calls) >= 3, timeout=3)
        finally:
            rig.bridge._closing = True
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return len(calls)

    assert run(body()) >= 3


def test_a_raising_post_connect_step_does_not_kill_the_connect_loop(short_tmp):
    async def body():
        rig = Rig(short_tmp)
        calls = []
        real = rig.bridge._update_degraded

        def flaky():
            calls.append(True)
            if len(calls) == 1:
                raise RuntimeError("degraded write boom")
            return real()

        rig.bridge._update_degraded = flaky
        await rig.fake.start()
        await rig.bridge.start()
        try:
            await until(lambda: rig.bridge.daemon is not None and len(calls) >= 2, timeout=5)
            return rig.bridge.connected_once, rig.bridge.daemon is not None
        finally:
            await rig.bridge.close()
            await rig.fake.stop()

    connected_once, has_daemon = run(body())
    assert connected_once and has_daemon


def test_ping_right_after_start_waits_for_the_first_daemon_connection(short_tmp):
    async def body():
        rig = Rig(short_tmp)
        await rig.bridge.start()
        try:
            pinging = asyncio.create_task(rig.bridge.dispatch("ping", {}, HUMAN))
            await asyncio.sleep(0.3)
            await rig.fake.start()
            return await asyncio.wait_for(pinging, 5)
        finally:
            await rig.bridge.close()
            await rig.fake.stop()

    assert run(body())["daemon"] is True


def test_an_initialize_reply_of_an_unknown_shape_degrades_and_keeps_retrying(short_tmp):
    async def body():
        rig = Rig(short_tmp)
        rig.fake.replies["initialize"] = {"result": {"codexHome": "~/.codex"}}
        await rig.fake.start()
        await rig.bridge.start()
        try:
            await until(lambda: rig.bridge.state.degraded == ["codex protocol: initialize unsupported"])
            rig.fake.replies["initialize"] = {"result": THREAD_START.result(1)}
            await until(lambda: rig.bridge.daemon is not None)
            return rig.bridge.state.degraded
        finally:
            await rig.bridge.close()
            await rig.fake.stop()

    assert run(body()) == []


def test_a_thread_read_of_an_unknown_shape_fails_one_pass_and_the_next_pass_still_runs(short_tmp, caplog):
    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [ADOPTED_ID], "nextCursor": None}}
            rig.fake.replies["thread/read"] = {"result": {"thread": {"id": ADOPTED_ID, "status": {"type": "idle"}}}}
            with caplog.at_level(logging.ERROR, logger="antiphon.bridge"):
                await rig.bridge.reconcile()
            failed = list(rig.bridge.state.threads)
            rig.fake.replies["thread/read"] = {"result": ADOPTION.result(2)}
            await rig.bridge.reconcile()
            return failed, list(rig.bridge.state.threads)

    failed, recovered = run(body())
    assert failed == []
    assert recovered == [ADOPTED_ID]
    assert "reconcile failed" in caplog.text and "KeyError" in caplog.text


def test_reconnect_survives_a_connection_dropped_during_initialize(short_tmp):
    """The restart capture shows the socket accepting one connection and dropping it before
    the new daemon answers `initialize`; the bridge must treat that as one more retry."""

    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            first_epoch = rig.bridge.daemon.epoch
            rig.fake.replies["initialize"] = None
            await rig.fake.drop()
            await until(lambda: len(rig.fake.received("initialize")) == 2)
            rig.fake.conn.abort()
            rig.fake.replies["initialize"] = {"result": THREAD_START.result(1)}
            await until(lambda: rig.bridge.daemon is not None and rig.bridge.daemon.epoch > first_epoch)
            await until(lambda: len(rig.fake.received("thread/resume")) == 1)
            return len(rig.fake.received("initialize")), rig.bridge.daemon.epoch - first_epoch

    initializes, epochs = run(body())
    assert initializes == 3
    assert epochs == 2


def test_a_turn_that_ended_while_the_bridge_was_away_is_recovered_on_resubscribe(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
        # A fresh bridge over the same home: the state file says busy, the daemon says idle.
        rig.fake = FakeDaemon(rig.daemon_sock)
        rig.fake.replies.update(default_replies())
        rig.bridge = rig.make_bridge()
        async with rig:
            result = await rig.bridge.dispatch("wait", {"target": "helper", "timeout": 5}, HUMAN)
            interrupt = await rig.bridge.dispatch("interrupt", {"target": "helper"}, HUMAN)
            return result, interrupt, rig.methods()

    result, interrupt, methods = run(body())
    assert result == {"status": "completed", "final": "BLOCKED", "thread_id": THREAD_ID}
    assert interrupt == {"noop": "idle"}
    assert methods[:3] == ["thread/loaded/list", "thread/resume", "thread/turns/list"]


def test_a_wait_in_flight_across_a_daemon_restart_gets_the_recovered_outcome(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            waiting = asyncio.create_task(rig.bridge.dispatch("wait", {"target": "helper", "timeout": 5}, HUMAN))
            await asyncio.sleep(0.05)
            await rig.fake.drop()
            return await asyncio.wait_for(waiting, 5)

    assert run(body()) == {"status": "completed", "final": "BLOCKED", "thread_id": THREAD_ID}


def test_a_turn_interrupted_while_the_bridge_was_away_is_not_blamed_on_a_restart(short_tmp):
    listed = copy.deepcopy(RESTART_MID_TURN.result(58))
    listed["data"][0]["id"] = TURN_ID
    listed["data"][0]["completedAt"] = listed["data"][0]["startedAt"] + 5
    assert run(_wait_across_a_drop(short_tmp, listed))["final"] == "interrupted"


RESTART_WITH_QUEUE = load_fixture("restart-with-queue.jsonl")


def restarted_mid_turn(*newer) -> dict:
    """The turn the bridge saw running, as the daemon lists it after a restart, behind any `newer` ones."""
    cut = copy.deepcopy(RESTART_MID_TURN.result(58)["data"][0])
    cut["id"] = TURN_STARTED["turn"]["id"]
    return turns_list(*newer, cut)


async def _busy_thread_across_a_restart(rig: Rig, listed: dict, **start) -> None:
    await rig.start_thread(**start)
    await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
    rig.fake.replies["thread/turns/list"] = listed
    passes = rig.bridge.last_reconcile
    await rig.fake.drop()
    await until(lambda: rig.bridge.last_reconcile != passes and len(rig.fake.received("initialize")) > 1)


def test_a_turn_a_daemon_restart_cut_off_is_carried_on_and_the_wait_gets_its_answer(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            waiting = asyncio.create_task(rig.bridge.dispatch("wait", {"target": "helper", "timeout": 5}, HUMAN))
            await asyncio.sleep(0.05)
            rig.fake.replies["thread/turns/list"] = restarted_mid_turn()
            rig.fake.replies["turn/start"] = start_turn_reply("continued")
            await rig.fake.drop()
            await until(lambda: rig.bridge.state.threads[THREAD_ID].active_turn_id == "continued")
            assert len(rig.fake.received("turn/start")) == 2
            assert rig.bridge.state.threads[THREAD_ID].status == "busy"
            still_waiting = not waiting.done()
            await rig.fake.notify("turn/completed", completion("continued"))
            return still_waiting, await asyncio.wait_for(waiting, 5), rig.fake.received("turn/start")[1]["params"]

    still_waiting, result, carried_on = run(body())
    assert still_waiting
    assert result["status"] == "completed"
    assert carried_on["input"][0]["text"].startswith("[from antiphon] The Codex daemon restarted")
    assert carried_on["sandboxPolicy"] == {"type": "workspaceWrite", "networkAccess": True}


def test_a_send_overtaking_carry_on_interrupts_the_original_waiter(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(prompt="first")
            target = {"target": THREAD_ID}
            waiting = asyncio.create_task(rig.bridge.dispatch("wait", target, HUMAN))
            deliver = rig.bridge._deliver_into

            async def overtaken(thread, text, **kwargs):
                if kwargs.get("carry_from"):
                    # The fresh send wins the delivery lock before the continuation.
                    await rig.bridge.dispatch("send", {**target, "text": "next"}, HUMAN)
                return await deliver(thread, text, **kwargs)

            rig.bridge._deliver_into = overtaken
            rig.fake.replies["thread/turns/list"] = restarted_mid_turn()
            rig.fake.replies["turn/start"] = start_turn_reply("next")
            await rig.fake.drop()
            await until(lambda: rig.bridge.state.threads[THREAD_ID].active_turn_id == "next")
            result = await asyncio.wait_for(waiting, 1)
            assert result["status"] == "interrupted"
            assert result["final"].startswith("interrupted: the Codex daemon restarted while the turn was running")
            assert rig.bridge.state.threads[THREAD_ID].active_turn_id == "next"
            assert turn_texts(rig) == ["first", "next"]

    run(body())


def test_a_turn_cut_off_twice_before_it_ends_is_reported_the_second_time(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await _busy_thread_across_a_restart(rig, restarted_mid_turn())
            await until(lambda: len(rig.fake.received("turn/start")) == 2)
            await rig.fake.drop()
            await until(lambda: rig.bridge.state.threads[THREAD_ID].outcome is not None)
            return rig.bridge.state.threads[THREAD_ID].final, len(rig.fake.received("turn/start"))

    final, started = run(body())
    assert "the Codex daemon restarted" in final
    assert started == 2


def test_a_fresh_bridge_reports_an_old_cut_off_turn_and_never_takes_it_up(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
        rig.fake = FakeDaemon(rig.daemon_sock)
        rig.fake.replies.update(default_replies())
        rig.fake.replies["thread/turns/list"] = restarted_mid_turn()
        rig.bridge = rig.make_bridge()
        async with rig:
            await until(lambda: rig.bridge.state.threads[THREAD_ID].outcome is not None)
            return rig.bridge.state.threads[THREAD_ID].final, rig.fake.received("turn/start")

    final, started = run(body())
    assert final.startswith("interrupted: the Codex daemon restarted while the turn was running")
    assert len(final) <= IDLE_DETAIL_CHARS
    assert started == []


def test_a_thread_that_cannot_be_told_to_carry_on_is_reported_interrupted(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            rig.fake.replies["thread/turns/list"] = restarted_mid_turn()
            rig.fake.replies["turn/start"] = {"error": {"code": -32600, "message": "no"}}
            await rig.fake.drop()
            await until(lambda: rig.bridge.state.threads[THREAD_ID].outcome is not None)
            return rig.bridge.state.threads[THREAD_ID].final

    assert "the Codex daemon restarted" in run(body())


def test_a_queued_turn_about_to_run_after_a_restart_is_not_taken_for_the_cut_off_one(short_tmp):
    queued = RESTART_WITH_QUEUE.result(6)["data"][0]
    assert (queued["status"], queued["completedAt"]) == ("interrupted", None)  # though it ran and completed

    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["turn/start"] = [start_turn_reply(TURN_ID), start_turn_reply(queued["id"])]
            await _busy_thread_across_a_restart(rig, restarted_mid_turn(queued))
            await until(lambda: len(rig.fake.received("turn/start")) == 2)
            done = for_thread(COMPLETED_NOTICE)
            done["turn"]["id"] = queued["id"]
            await rig.fake.notify("turn/completed", done)
            await until(lambda: rig.bridge.state.threads[THREAD_ID].outcome is not None)
            return rig.bridge.state.threads[THREAD_ID].outcome

    assert run(body()) == "completed"


def test_a_side_conversation_is_not_hosted_as_a_peer(short_tmp):
    side = load_fixture("attached-thread.jsonl").result(4)

    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/read"] = {"result": side}
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [side["thread"]["id"]], "nextCursor": None}}
            await rig.bridge.reconcile()
            await rig.bridge.reconcile()
            return dict(rig.bridge.state.threads), len(rig.fake.received("thread/read"))

    assert run(body()) == ({}, 1)


def turn_texts(rig: Rig) -> list[str]:
    return [m["params"]["input"][0]["text"] for m in rig.fake.received("turn/start")]


def test_queued_messages_run_in_order_one_turn_each_after_the_running_one(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            rig.fake.replies["turn/start"] = [start_turn_reply(str(i)) for i in range(3)]
            kinds = [(await rig.bridge.dispatch("send", {"target": "helper", "text": text, "queue": True}, HUMAN))["kind"]
                     for text in ("first", "second", "third")]
            waiting = (await rig.bridge.dispatch("status", {"target": "helper"}, HUMAN))["queued"], turn_texts(rig)
            for i in range(2):
                await rig.fake.notify("turn/completed", completion(str(i)))
                await until(lambda: len(turn_texts(rig)) == i + 2)
            return kinds, waiting, rig.fake.received("turn/start")

    kinds, waiting, turns = run(body())
    assert kinds == ["started", "queued", "queued"]
    assert waiting == (2, ["first"])
    assert [t["params"]["input"][0]["text"] for t in turns] == ["first", "second", "third"]
    assert turns[2]["params"]["sandboxPolicy"] == {"type": "workspaceWrite", "networkAccess": True}


def test_a_queued_message_waits_behind_the_work_a_restart_cut_off(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            for text in ("go", "then this"):
                await rig.bridge.dispatch("send", {"target": "helper", "text": text, "queue": True}, HUMAN)
            rig.fake.replies["thread/turns/list"] = restarted_mid_turn()
            await rig.fake.drop()
            await until(lambda: len(turn_texts(rig)) == 2)
            await until(lambda: rig.bridge.state.threads[THREAD_ID].status == "busy")
            await rig.fake.notify("turn/completed", completion(TURN_ID))
            await until(lambda: len(turn_texts(rig)) == 3)
            return turn_texts(rig)

    go, carry_on, queued = run(body())
    assert carry_on.startswith("[from antiphon]")
    assert (go, queued) == ("go", "then this")


def test_a_queued_message_survives_a_daemon_that_is_away_and_one_it_refuses_is_dropped(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            for text in ("go", "then this"):
                await rig.bridge.dispatch("send", {"target": "helper", "text": text, "queue": True}, HUMAN)
            thread = rig.bridge.state.threads[THREAD_ID]
            rig.fake.replies["turn/start"] = {"error": load_fixture("daemon-draining.jsonl").error(4)}
            await rig.fake.notify("turn/completed", completion(TURN_ID))
            await until(lambda: len(turn_texts(rig)) == 2 and thread.queued)
            kept = list(thread.queued)
            rig.fake.replies["turn/start"] = {"error": {"code": -32600, "message": "no"}}
            await rig.bridge.reconcile()
            return kept, thread.queued, turn_texts(rig)

    kept, left, texts = run(body())
    assert kept == ["then this"]
    assert left == []
    assert texts == ["go", "then this", "then this"]


async def _busy_with_queue(rig: Rig, *queued: str) -> None:
    await rig.start_thread()
    for text in ("go", *queued):
        await rig.bridge.dispatch("send", {"target": "helper", "text": text, "queue": True}, HUMAN)


def test_stopping_a_busy_thread_never_starts_what_was_queued_on_it(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await _busy_with_queue(rig, "then this")

            def interrupt(params):
                # The turn's end arrives right behind the reply (turn-active.jsonl).
                ended = for_thread(COMPLETED_NOTICE)
                ended["turn"].update(id=TURN_ID, status="interrupted")
                asyncio.get_running_loop().create_task(rig.fake.notify("turn/completed", ended))
                return {"result": {}}

            async def unsubscribe(params):
                await asyncio.sleep(0.05)
                return {"result": {}}

            rig.fake.replies["turn/interrupt"] = interrupt
            rig.fake.replies["thread/unsubscribe"] = unsubscribe
            stopped = await rig.bridge.dispatch("stop", {"target": "helper"}, HUMAN)
            await asyncio.sleep(0.1)
            return stopped, turn_texts(rig)

    stopped, texts = run(body())
    assert texts == ["go"]
    assert stopped["queued_dropped"] == 1


def test_queued_messages_go_out_one_at_a_time_after_a_turn_that_ended_unseen(short_tmp):
    ended = copy.deepcopy(COMPLETED_TURN)
    ended["id"] = TURN_ID

    async def body():
        async with Rig(short_tmp) as rig:
            await _busy_with_queue(rig, "second", "third")
            rig.fake.replies["thread/turns/list"] = turns_list(ended)
            rig.fake.replies["turn/start"] = start_turn_reply("second")
            await rig.fake.drop()
            await until(lambda: len(turn_texts(rig)) >= 2)
            await rig.bridge.reconcile()
            return turn_texts(rig), rig.bridge.state.threads[THREAD_ID].queued

    assert run(body()) == (["go", "second"], ["third"])


def test_a_human_tui_thread_cut_off_by_a_restart_is_reported_and_left_to_the_human(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            rig.bridge.state.threads[THREAD_ID].origin = "adopted"
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [THREAD_ID], "nextCursor": None}}
            rig.fake.replies["thread/read"] = {"result": {"thread": THREAD_START.result(2)["thread"]}}
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            rig.fake.replies["thread/turns/list"] = restarted_mid_turn()
            await rig.fake.drop()
            await until(lambda: rig.bridge.state.threads[THREAD_ID].outcome is not None)
            return rig.bridge.state.threads[THREAD_ID].outcome, turn_texts(rig)

    assert run(body()) == ("interrupted", ["go"])


def test_a_thread_is_carried_on_again_after_a_turn_of_its_has_ended(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await _busy_thread_across_a_restart(rig, restarted_mid_turn())
            await until(lambda: len(turn_texts(rig)) == 2)
            await rig.fake.notify("turn/completed", completion(TURN_ID))
            await until(lambda: rig.bridge.state.threads[THREAD_ID].status == "idle")
            rig.fake.replies["turn/start"] = start_turn_reply("more")
            cut = restarted_mid_turn()
            cut["result"]["data"][0]["id"] = "more"
            rig.fake.replies["thread/turns/list"] = cut
            await rig.bridge.dispatch("send", {"target": "helper", "text": "more"}, HUMAN)
            await rig.fake.drop()
            await until(lambda: len(turn_texts(rig)) == 4)
            return turn_texts(rig)

    assert [t[:16] for t in run(body())] == ["go", "[from antiphon] ", "more", "[from antiphon] "]


def test_an_interrupt_while_the_bridge_reconnects_is_not_undone_by_the_carry_on(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            rig.fake.replies["thread/turns/list"] = restarted_mid_turn()
            resumed = rig.fake.replies["thread/resume"]

            async def slow_resume(params):
                await asyncio.sleep(0.2)
                return resumed

            rig.fake.replies["thread/resume"] = slow_resume
            await rig.fake.drop()
            await rig.fake.wait_request("thread/resume")
            await rig.bridge.dispatch("interrupt", {"target": "helper"}, HUMAN)
            await until(lambda: rig.bridge.state.threads[THREAD_ID].outcome is not None)
            return rig.bridge.state.threads[THREAD_ID].outcome, turn_texts(rig)

    assert run(body()) == ("interrupted", ["go"])


def test_a_turn_whose_fate_cannot_be_read_is_asked_about_again(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await _busy_thread_across_a_restart(rig, {"error": {"code": -32603, "message": "not now"}})
            before = rig.bridge.state.threads[THREAD_ID].status
            rig.fake.replies["thread/turns/list"] = turns_list({**COMPLETED_TURN, "id": TURN_ID})
            await rig.bridge.reconcile()
            return before, rig.bridge.state.threads[THREAD_ID].outcome

    assert run(body()) == ("busy", "completed")


def test_a_turn_started_since_the_one_that_ended_unseen_keeps_the_thread_busy(short_tmp):
    newer = {**copy.deepcopy(COMPLETED_TURN), "id": "newer", "status": "inProgress", "completedAt": None}

    async def body():
        async with Rig(short_tmp) as rig:
            await _busy_thread_across_a_restart(rig, turns_list(newer, {**COMPLETED_TURN, "id": TURN_ID}))
            thread = rig.bridge.state.threads[THREAD_ID]
            await until(lambda: thread.outcome is not None)
            return thread.outcome, thread.status, thread.active_turn_id

    assert run(body()) == ("completed", "busy", "newer")


def test_a_carry_on_the_daemon_is_gone_for_is_tried_again(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            rig.fake.replies["thread/turns/list"] = restarted_mid_turn()
            deliver_into, failed = rig.bridge._deliver_into, []

            async def gone_once(thread, text, **kwargs):
                if not failed:
                    failed.append(text)
                    raise ipc.IpcError("daemon_unreachable", "gone")
                return await deliver_into(thread, text, **kwargs)

            rig.bridge._deliver_into = gone_once
            await rig.fake.drop()
            await until(lambda: failed)
            await rig.bridge.reconcile()
            return rig.bridge.state.threads[THREAD_ID].outcome, len(turn_texts(rig))

    assert run(body()) == (None, 2)


def test_a_report_to_a_codex_thread_waits_out_a_restarting_daemon(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(name="parent")
            rig.fake.replies["thread/start"] = second_thread_reply()
            await rig.start_thread(name="child", caller=CODEX_ME)
            accepts = rig.fake.replies["turn/start"]
            rig.fake.replies["turn/start"] = {"error": load_fixture("daemon-draining.jsonl").error(4)}
            await rig.bridge.deliver_to_spawner(rig.bridge.state.threads[OTHER_ID], "the answer")
            rig.fake.replies["turn/start"] = accepts
            await rig.bridge.reconcile()
            return turn_texts(rig), rig.bridge.state.threads[THREAD_ID].queued

    assert run(body()) == (["the answer", "the answer"], [])


@pytest.mark.parametrize("resume", [False, True])
def test_stopping_a_spawner_during_a_report_still_notifies_the_childs_subscriber(short_tmp, resume):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(name="parent")
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                rig.fake.replies["thread/start"] = second_thread_reply()
                await rig.start_thread(name="child", caller=CODEX_ME)
                child = rig.bridge.state.threads[OTHER_ID]
                subscribed = asyncio.Event()

                async def ready(thread_id, event):
                    subscribed.set()

                rig.bridge.child_events["subscribed"] = ready
                notify = next(f for f in captured_frames("peer-frames.jsonl", "frame") if f.get("action") == "notify_when_idle")
                claude.replay(notify, child_sock(rig, OTHER_ID))
                await asyncio.wait_for(subscribed.wait(), 5)
                release = asyncio.Event()

                async def delayed(params):
                    await release.wait()
                    return start_turn_reply(TURN_ID)

                rig.fake.replies["turn/start"] = delayed
                reporting = asyncio.create_task(rig.bridge._announce_turn_end(child, "answer"))
                await asyncio.wait_for(rig.fake.wait_request("turn/start"), 5)
                parent = {"target": THREAD_ID}
                await rig.bridge.dispatch("stop", parent, HUMAN)
                if resume:
                    await rig.bridge.dispatch("resume", parent, HUMAN)
                release.set()
                await reporting
                if resume:
                    assert not rig.bridge.state.threads[THREAD_ID].queued
                [notice] = await asyncio.to_thread(claude.wait_for_frames, 1)
                assert notice["action"] == "peer_idle_notice" and notice["detail"] == "answer"
            finally:
                claude.close()

    run(body())


def test_a_codex_caller_queues_labelled_text_on_a_thread_it_did_not_spawn(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread(name="helper")
                rig.fake.replies["thread/start"] = second_thread_reply()
                await rig.start_thread(name="other")
                await rig.bridge.dispatch("send", {"target": "other", "text": "go"}, HUMAN)
                await rig.bridge.dispatch("send", {"target": "other", "text": "ping", "queue": True}, CODEX_ME)
                with pytest.raises(ipc.IpcError) as refused:
                    await rig.bridge.dispatch("send", {"target": "claude-main", "text": "x", "queue": True}, CODEX_ME)
                return rig.bridge.state.threads[OTHER_ID].queued, refused.value.kind
            finally:
                claude.close()

    assert run(body()) == (["[from helper via antiphon]\nping"], "usage")


def test_status_shows_the_codex_plan_and_a_threads_context(short_tmp):
    tokens = load_fixture("queue.jsonl").notifications("thread/tokenUsage/updated")[0]

    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["account/rateLimits/read"] = [
                {"result": load_fixture("rate-limits.jsonl").result(3)}, {"error": {"code": -32600, "message": "no account"}}]
            await rig.start_thread()
            await rig.fake.notify("thread/tokenUsage/updated", for_thread(tokens))
            await until(lambda: rig.bridge._context)
            shown, missing = [(await rig.bridge.dispatch("status", {}, HUMAN))["codex_usage"] for _ in range(2)]
            return shown, missing, (await rig.bridge.dispatch("status", {"target": "helper"}, HUMAN))["context"]

    shown, missing, context = run(body())
    assert shown.startswith("plus plan; 1% of the 30-day window used, resets 2026-12-")
    assert missing.startswith("plan usage not available: ") and "no account" in missing
    assert context == "12673 tokens of 258400"


def test_who_a_thread_was_started_and_resumed_for_outlives_it(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks", name="planner")
            try:
                started = await rig.start_thread(caller=claude_caller(claude))
                await rig.bridge.dispatch("stop", {"target": "helper"}, HUMAN)
                await rig.bridge.dispatch("resume", {"target": "helper"}, HUMAN)
                await rig.bridge.dispatch("stop", {"target": "helper"}, HUMAN)
                return read_spawners(rig.bridge.home)[started["thread_id"]], claude.record["sessionId"]
            finally:
                claude.close()

    records, session_id = run(body())
    assert [(r["spawner"], r["name"]) for r in records] == [(session_id, "planner"), ("human", "human")]


def test_a_send_to_a_daemon_that_is_shutting_down_is_retryable(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            rig.fake.replies["turn/start"] = {"error": load_fixture("daemon-draining.jsonl").error(4)}
            with pytest.raises(ipc.IpcError) as refused:
                await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            return refused.value

    error = run(body())
    assert error.kind == "daemon_unreachable"
    assert "shutting down" in error.message


async def _wait_across_a_drop(short_tmp, listed: dict) -> dict:
    """A wait on a running turn, across a dropped daemon connection after which the
    daemon lists the turn as `listed`."""
    async with Rig(short_tmp) as rig:
        await rig.start_thread()
        await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
        waiting = asyncio.create_task(rig.bridge.dispatch("wait", {"target": "helper", "timeout": 5}, HUMAN))
        await asyncio.sleep(0.05)
        rig.fake.replies["thread/turns/list"] = {"result": listed}
        await rig.fake.drop()
        return await asyncio.wait_for(waiting, 5)


def test_a_recovered_turn_is_announced_once_even_if_its_completion_arrives_afterwards(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            spawner = Caller(kind="claude", claude_pid=claude.pid, claude_session_id=claude.record["sessionId"], codex_thread=None)
            try:
                await rig.start_thread(caller=spawner)
                await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, spawner)
                await rig.fake.drop()
                await until(lambda: rig.bridge.state.threads[THREAD_ID].outcome == "completed")
                late = for_thread(COMPLETED_NOTICE)
                late["turn"]["id"] = COMPLETED_TURN["id"]
                await rig.fake.notify("turn/completed", late)
                frames = await asyncio.to_thread(claude.wait_for_frames, 2, 1.0)
                return frames
            finally:
                claude.close()

    frames = run(body())
    assert [f["message"]["content"].split("\n")[1] for f in frames] == ["BLOCKED"]


def test_the_thread_started_broadcast_for_our_own_new_thread_does_not_adopt_it(short_tmp):
    async def slow_name_set(params):
        await asyncio.sleep(0.4)
        return {"result": {}}

    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                rig.fake.replies["thread/name/set"] = slow_name_set
                rig.fake.replies["thread/loaded/list"] = {"result": {"data": [THREAD_ID], "nextCursor": None}}
                rig.fake.replies["thread/read"] = {"result": {"thread": THREAD_START.result(2)["thread"]}}
                starting = asyncio.create_task(rig.start_thread(name="helper", caller=CLAUDE))
                await asyncio.sleep(0.1)
                await rig.fake.notify("thread/started", THREAD_START.notifications("thread/started")[0])
                await starting
                await rig.bridge.reconcile()
                thread = rig.bridge.state.threads[THREAD_ID]
                names = sorted(r.name for r in rig.bridge.live_records())
                return thread, names, list(rig.bridge.children)
            finally:
                claude.close()

    thread, names, children = run(body())
    assert (thread.origin, thread.spawner, thread.name) == ("spawned", CLAUDE.claude_session_id, "helper")
    assert thread.child_pid is not None
    assert names == ["claude-main", "helper"]
    assert children == [THREAD_ID]


def test_ping_reports_the_daemon_unreachable_while_it_is_down(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.fake.stop()
            await until(lambda: rig.bridge.daemon is None)
            down = await rig.bridge.dispatch("ping", {}, HUMAN)
            with pytest.raises(ipc.IpcError) as info:
                await rig.start_thread()
            rig.fake = FakeDaemon(rig.daemon_sock)
            rig.fake.replies.update(default_replies())
            await rig.fake.start()
            await until(lambda: rig.bridge.daemon is not None)
            up = await rig.bridge.dispatch("ping", {}, HUMAN)
            return down, info.value.kind, up

    down, kind, up = run(body())
    assert down["daemon"] is False
    assert kind == "daemon_unreachable"
    assert up["daemon"] is True
    assert up["codex"] == "0.155.1"


def test_reconcile_runs_the_sweeps_even_while_the_daemon_is_down(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.fake.stop()
            await until(lambda: rig.bridge.daemon is None)
            ran = []

            async def sweep():
                ran.append(True)

            rig.bridge.sweeps.append(sweep)
            await rig.bridge.reconcile()
            return ran

    assert run(body()) == [True]


def test_reconcile_adopts_a_loaded_thread_absent_from_state_and_subscribes_to_it(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [ADOPTED_ID], "nextCursor": None}}
            await rig.bridge.reconcile()
            thread = rig.bridge.state.threads[ADOPTED_ID]
            resumed = [r["params"]["threadId"] for r in rig.fake.received("thread/resume")]
            return thread, rig.methods(), resumed, dict(rig.bridge.subscribed), rig.bridge.daemon.epoch

    thread, methods, resumed, subscribed, epoch = run(body())
    assert (thread.origin, thread.spawner, thread.name, thread.cwd, thread.status) == ("adopted", "human", "codex-antiphon-capture", "~/antiphon-capture", "idle")
    assert resumed == [ADOPTED_ID]
    assert subscribed == {ADOPTED_ID: epoch}
    assert methods.count("thread/read") == 1


def test_reconcile_keeps_a_sub_agent_under_its_parent_and_never_resumes_it(short_tmp):
    parent = copy.deepcopy(ADOPTION.result(2))
    parent["thread"]["id"] = SUB_AGENT_PARENT
    parent["thread"]["name"] = "orchestrator"

    def read(params):
        if params["threadId"] == SUB_AGENT_ID:
            return {"result": SUB_AGENT.result(2, occurrence=1)}
        return {"result": parent}

    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/read"] = read
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [SUB_AGENT_ID, SUB_AGENT_PARENT], "nextCursor": None}}
            await rig.bridge.reconcile()
            await rig.bridge.reconcile()
            await rig.fake.notify("thread/status/changed", {"threadId": SUB_AGENT_ID, "status": {"type": "active", "activeFlags": []}})
            await until(lambda: rig.bridge.state.threads[SUB_AGENT_PARENT].sub_agents[SUB_AGENT_ID].status == "busy")
            rows = await rig.bridge.dispatch("ls", {}, HUMAN)
            return rig.bridge.state, [r["method"] + ":" + r["params"]["threadId"] for r in rig.fake.requests if r["method"] == "thread/resume"], rows

    state, resumes, rows = run(body())
    assert list(state.threads) == [SUB_AGENT_PARENT]
    sub = state.threads[SUB_AGENT_PARENT].sub_agents[SUB_AGENT_ID]
    assert (sub.nickname, sub.role) == ("Bernoulli", None)
    assert resumes == [f"thread/resume:{SUB_AGENT_PARENT}"]  # the parent is subscribed, the sub-agent never
    assert [(r["name"], r["kind"], r.get("parent")) for r in rows] == [("orchestrator", "codex", None), ("Bernoulli", "codex-agent", "orchestrator")]


def test_reconcile_leaves_a_thread_with_no_rollout_unsubscribed_and_retries_next_pass(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            rig.bridge.subscribed.clear()
            rig.fake.replies["thread/resume"] = [{"error": NO_ROLLOUT}, {"result": RESTART.result(6)}]
            await rig.bridge.reconcile()
            first = dict(rig.bridge.subscribed)
            await rig.bridge.reconcile()
            return first, dict(rig.bridge.subscribed), len(rig.fake.received("thread/resume"))

    first, second, resumes = run(body())
    assert first == {}
    assert list(second) == [THREAD_ID]
    assert resumes == 2


def test_own_thread_closed_is_unloaded_and_the_next_send_resumes_first(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.fake.notify("thread/closed", {"threadId": THREAD_ID})
            await until(lambda: rig.bridge.state.threads[THREAD_ID].status == "unloaded")
            await rig.bridge.reconcile()
            resumes_before = len(rig.fake.received("thread/resume"))
            await rig.bridge.dispatch("send", {"target": "helper", "text": "again"}, HUMAN)
            return resumes_before, rig.methods()

    resumes_before, methods = run(body())
    assert resumes_before == 0
    assert methods[-3:] == ["thread/resume", "thread/turns/list", "turn/start"]


def test_an_unloaded_thread_is_resumed_with_the_instructions_it_was_started_with(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(instructions="Answer in French.")
            await rig.fake.notify("thread/closed", {"threadId": THREAD_ID})
            await until(lambda: rig.bridge.state.threads[THREAD_ID].status == "unloaded")
            await rig.bridge.dispatch("send", {"target": "helper", "text": "again"}, HUMAN)
            return rig.fake.received("thread/resume")[-1]["params"]

    assert run(body()) == {"threadId": THREAD_ID, "excludeTurns": True, "developerInstructions": HEADLESS_INSTRUCTIONS + "\n\nAnswer in French.", "config": THREAD_CONFIG}


def test_adopted_thread_closed_is_removed(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [ADOPTED_ID], "nextCursor": None}}
            await rig.bridge.reconcile()
            await rig.fake.notify("thread/closed", {"threadId": ADOPTED_ID})
            await until(lambda: ADOPTED_ID not in rig.bridge.state.threads)
            return json.loads((rig.home / "state.json").read_text())["threads"]

    assert run(body()) == {}


def test_thread_started_broadcast_adopts_the_thread(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [ADOPTED_ID], "nextCursor": None}}
            await rig.fake.notify("thread/started", {"thread": ADOPTED_THREAD})
            await until(lambda: ADOPTED_ID in rig.bridge.state.threads)
            return rig.bridge.state.threads[ADOPTED_ID].origin

    assert run(body()) == "adopted"


# --- stop, resume, name, status, ls ---------------------------------------------


def test_stop_interrupts_unsubscribes_and_retires_the_thread(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            result = await rig.bridge.dispatch("stop", {"target": "helper"}, HUMAN)
            with pytest.raises(ipc.IpcError) as info:
                await rig.bridge.dispatch("send", {"target": "helper", "text": "more"}, HUMAN)
            return result, rig.methods(), rig.bridge.state, info.value

    result, methods, state, error = run(body())
    assert result == {"name": "helper", "thread_id": THREAD_ID}
    assert methods[-2:] == ["turn/interrupt", "thread/unsubscribe"]
    assert state.threads == {}
    assert state.stopped == {"helper": THREAD_ID}
    assert error.kind == "stopped"
    assert f"antiphon resume {THREAD_ID}" in error.message


def test_a_stopped_thread_is_not_readopted_while_the_daemon_still_lists_it(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(name="helper", caller=CLAUDE)
            await rig.bridge.dispatch("stop", {"target": "helper"}, CLAUDE)
            # The daemon keeps the thread loaded after unsubscribe; a reconcile pass must
            # not adopt a thread the user stopped.
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [THREAD_ID], "nextCursor": None}}
            rig.fake.replies["thread/read"] = {"result": {"thread": {"id": THREAD_ID, "cwd": str(rig.tmp / "work"), "name": "helper", "status": {"type": "idle"}}}}
            await rig.bridge.reconcile()
            with pytest.raises(ipc.IpcError) as info:
                await rig.bridge.dispatch("send", {"target": "helper", "text": "again"}, CLAUDE)
            return list(rig.bridge.state.threads), rig.bridge.state.stopped, info.value

    threads, stopped, error = run(body())
    assert threads == []
    assert stopped == {"helper": THREAD_ID}
    assert error.kind == "stopped"
    assert f"antiphon resume {THREAD_ID}" in error.message


def test_stop_removes_a_clean_worktree_and_keeps_a_dirty_one(short_tmp):
    repo = short_tmp / "myrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "--allow-empty", "-q", "-m", "root"], cwd=repo, check=True)
    second = json.loads(json.dumps(THREAD_START.result(2)).replace(THREAD_ID, "01a0c390-0000-7000-8000-000000000002"))

    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/start"] = [{"result": THREAD_START.result(2)}, {"result": second}]
            clean = await rig.start_thread(name="clean", cwd=str(repo), worktree=True)
            dirty = await rig.start_thread(name="dirty", cwd=str(repo), worktree=True)
            (Path(dirty["cwd"]) / "x.txt").write_text("dirty\n")
            stopped_clean = await rig.bridge.dispatch("stop", {"target": "clean"}, HUMAN)
            stopped_dirty = await rig.bridge.dispatch("stop", {"target": "dirty"}, HUMAN)
            return clean["cwd"], dirty["cwd"], stopped_clean, stopped_dirty

    clean_path, dirty_path, stopped_clean, stopped_dirty = run(body())
    assert not os.path.exists(clean_path)
    assert "worktree_kept" not in stopped_clean
    assert os.path.exists(dirty_path)
    assert stopped_dirty["worktree_kept"] == dirty_path
    assert "modified or untracked" in stopped_dirty["worktree_reason"]


def test_resume_rehosts_a_stopped_thread_under_the_caller(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("stop", {"target": "helper"}, HUMAN)
            resumed = json.loads(json.dumps(RESTART.result(6)).replace("01a0c399-780c-73f3-9209-e09112a796a0", THREAD_ID))
            rig.fake.replies["thread/resume"] = {"result": resumed}
            by_name = await rig.bridge.dispatch("resume", {"target": "helper"}, CLAUDE)
            thread = rig.bridge.state.threads[THREAD_ID]
            return by_name, thread, rig.bridge.state.stopped, rig.fake.received("thread/resume")[-1]["params"]

    result, thread, stopped, params = run(body())
    assert result == {"name": "helper", "thread_id": THREAD_ID}
    # The daemon lists nothing loaded, so the resume rebuilds the thread and carries its instructions.
    assert params == {"threadId": THREAD_ID, "excludeTurns": True, "developerInstructions": HEADLESS_INSTRUCTIONS, "config": THREAD_CONFIG}
    assert (thread.spawner, thread.origin, thread.status, thread.read_only) == (CLAUDE.claude_session_id, "spawned", "idle", False)
    assert stopped == {}


def test_resume_after_stop_sends_the_instructions_the_thread_was_started_with(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(instructions="Answer in French.")
            await rig.bridge.dispatch("stop", {"target": "helper"}, HUMAN)
            kept = json.loads((rig.home / "state.json").read_text())["stopped_instructions"]
            await rig.bridge.dispatch("resume", {"target": "helper"}, HUMAN)
            thread = rig.bridge.state.threads[THREAD_ID]
            return kept, rig.fake.received("thread/resume")[-1]["params"], thread.instructions, rig.bridge.state.stopped_instructions

    kept, params, instructions, left = run(body())
    expected = HEADLESS_INSTRUCTIONS + "\n\nAnswer in French."
    assert kept == {THREAD_ID: expected}
    assert params == {"threadId": THREAD_ID, "excludeTurns": True, "developerInstructions": expected, "config": THREAD_CONFIG}
    # Rehosted, the thread carries them again for the next resume that rebuilds it.
    assert instructions == expected
    assert left == {}


def test_resume_of_a_stopped_thread_still_loaded_rejoins_it_without_instructions(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(instructions="Answer in French.")
            await rig.bridge.dispatch("stop", {"target": "helper"}, HUMAN)
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [THREAD_ID], "nextCursor": None}}
            await rig.bridge.dispatch("resume", {"target": "helper"}, HUMAN)
            return rig.fake.received("thread/resume")[-1]["params"], rig.bridge.state.threads[THREAD_ID].instructions

    params, instructions = run(body())
    assert params == {"threadId": THREAD_ID, "excludeTurns": True}
    assert instructions == HEADLESS_INSTRUCTIONS + "\n\nAnswer in French."


def test_a_deleted_thread_leaves_nothing_behind_for_a_resume(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(instructions="Answer in French.")
            await rig.bridge.dispatch("stop", {"target": "helper"}, HUMAN)
            await rig.fake.notify("thread/deleted", DELETED_NOTICE)
            await until(lambda: not rig.bridge.state.stopped)
            return json.loads((rig.home / "state.json").read_text())

    state = run(body())
    assert state["stopped"] == {}
    assert state["stopped_instructions"] == {}


def test_a_hosted_thread_that_is_deleted_is_retired(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.fake.notify("thread/deleted", DELETED_NOTICE)
            await until(lambda: THREAD_ID not in rig.bridge.state.threads)
            return rig.bridge.state

    state = run(body())
    assert state.threads == {}
    assert state.stopped == {}


def test_resume_of_a_never_hosted_thread_by_id_names_it_after_its_directory(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            result = await rig.bridge.dispatch("resume", {"target": "01a0c399-780c-73f3-9209-e09112a796a0"}, HUMAN)
            return result, rig.bridge.state.threads["01a0c399-780c-73f3-9209-e09112a796a0"].cwd

    result, cwd = run(body())
    assert result == {"name": "codex-codex-steer-test", "thread_id": "01a0c399-780c-73f3-9209-e09112a796a0"}
    assert cwd == "/tmp/codex-steer-test"


def test_name_renames_the_thread_on_the_daemon_and_in_state(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(name="helper")
            result = await rig.bridge.dispatch("name", {"target": "helper", "new": "planner"}, HUMAN)
            status = await rig.bridge.dispatch("status", {"target": "planner"}, HUMAN)
            return result, rig.fake.received("thread/name/set")[-1]["params"], status["name"]

    result, params, name = run(body())
    assert result == {"name": "planner", "thread_id": THREAD_ID, "former": "helper"}
    assert params == {"threadId": THREAD_ID, "name": "planner"}
    assert name == "planner"


def test_status_of_a_thread_and_of_the_bridge(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(caller=CLAUDE)
            thread = await rig.bridge.dispatch("status", {"target": "helper"}, HUMAN)
            summary = await rig.bridge.dispatch("status", {}, HUMAN)
            return thread, summary

    thread, summary = run(body())
    assert thread["name"] == "helper"
    assert thread["thread_id"] == THREAD_ID
    assert thread["origin"] == "spawned"
    assert thread["status"] == "idle"
    assert thread["spawner"] == CLAUDE.claude_session_id
    assert thread["active_turn_id"] is None
    assert thread["pending"] == []
    assert thread["last_error"] is None
    assert summary["daemon"] is True
    assert summary["codex"] == "0.155.1"
    assert summary["threads"] == 1
    assert summary["degraded"] == []


def test_ls_lists_threads_and_marks_a_codex_callers_own_row(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(name="helper")
            me = Caller(kind="codex", claude_pid=None, claude_session_id=None, codex_thread=THREAD_ID)
            return await rig.bridge.dispatch("ls", {}, me), await rig.bridge.dispatch("ls", {}, HUMAN)

    mine, human = run(body())
    assert mine == [{"name": "helper", "kind": "codex", "status": "idle", "cwd": str(short_tmp / "work"), "self": True, "thread_id": THREAD_ID}]
    assert human[0]["self"] is False


def test_a_reshaped_daemon_reply_is_an_internal_error_not_a_missing_argument(short_tmp, caplog):
    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/start"] = {"result": {"thread": {}}}  # the id the bridge reads is gone
            with caplog.at_level(logging.ERROR, logger="antiphon.ipc"):
                with pytest.raises(ipc.IpcError) as info:
                    await asyncio.to_thread(
                        ipc.call, str(rig.home / "bridge.sock"), "start",
                        dict(cwd="/w", name="h", read_only=False, report=True, worktree=False, review_by_parent=False),
                    )
            return info.value, caplog.text

    error, log_text = run(body())
    assert error.kind == "internal"
    assert "KeyError" in error.message
    assert "KeyError" in log_text  # the traceback reached the bridge log


def test_unknown_op_and_missing_argument_are_reported_not_crashed(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            with pytest.raises(ipc.IpcError) as unknown:
                await rig.bridge.dispatch("teleport", {}, HUMAN)
            with pytest.raises(ipc.IpcError) as missing:
                await rig.bridge.dispatch("send", {"target": "helper"}, HUMAN)
            return unknown.value.kind, missing.value.kind

    assert run(body()) == ("unknown_op", "usage")


# --- the bind lock ---------------------------------------------------------------


def test_bind_unlinks_a_stale_socket_and_a_second_bridge_yields_to_a_live_one(short_tmp):
    async def body():
        rig = Rig(short_tmp)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(str(rig.home / "bridge.sock"))
        await rig.fake.start()
        try:
            await rig.bridge.start()
            answered = await asyncio.to_thread(ipc.call, str(rig.home / "bridge.sock"), "ping", {})
            second = rig.make_bridge()
            with pytest.raises(AlreadyRunning):
                await second.bind()
            return answered
        finally:
            await rig.bridge.close()
            await rig.fake.stop()

    assert "daemon" in run(body())


def test_bind_yields_to_a_live_bridge_still_making_its_first_daemon_connection(short_tmp, monkeypatch):
    from antiphon import bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "BIND_PROBE_TIMEOUT", 0.2)

    async def body():
        rig = Rig(short_tmp)
        # Bridge A binds and serves, but the daemon is not up yet, so its ping waits
        # for the first connection (DAEMON_WAIT) — longer than B's bind probe.
        await rig.bridge.start()
        try:
            second = rig.make_bridge()
            with pytest.raises(AlreadyRunning):
                await second.bind()
            still_serving = str(rig.home / "bridge.sock") == str(rig.bridge.socket_path) and rig.bridge.socket_path.exists()
            await rig.fake.start()
            answered = await asyncio.to_thread(ipc.call, str(rig.home / "bridge.sock"), "ping", {})
            return still_serving, answered
        finally:
            await rig.bridge.close()
            await rig.fake.stop()

    still_serving, answered = run(body())
    assert still_serving
    assert answered["daemon"] is True


def test_a_bridge_restart_forgets_dead_children_but_keeps_the_threads(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            rig.bridge.state.threads[THREAD_ID].child_pid = 99999
            rig.bridge.save()
        fresh = rig.make_bridge()
        return fresh.state.threads[THREAD_ID].child_pid, fresh.state.threads[THREAD_ID].name

    assert run(body()) == (None, "helper")


def test_ipc_requests_reach_the_ops_with_the_caller_classified(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            result = await asyncio.to_thread(ipc.call, str(rig.home / "bridge.sock"), "start", dict(cwd="/w", name="h", read_only=False, report=True, worktree=False, review_by_parent=False))
            return result, rig.bridge.state.threads[THREAD_ID].spawner

    result, spawner = run(body())
    assert result["name"] == "h"
    assert spawner == "human"


# --- peer children ---------------------------------------------------------------


def test_start_without_a_live_claude_session_leaves_the_thread_unregistered_and_says_so(short_tmp, caplog):
    async def body():
        async with Rig(short_tmp) as rig:
            with caplog.at_level(logging.INFO, logger="antiphon.bridge"):
                await rig.start_thread()
            return rig.bridge.state.threads[THREAD_ID].child_pid

    assert run(body()) is None
    assert "waiting for a Claude Code session to copy the peer record shape from" in caplog.text


def test_a_claude_session_appearing_makes_the_next_reconcile_register_the_peer(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.bridge.reconcile()
                thread = rig.bridge.state.threads[THREAD_ID]
                record_path = rig.sessions_dir / f"{thread.child_pid}.json"
                record = json.loads(record_path.read_text())
                await rig.bridge.dispatch("name", {"target": "helper", "new": "planner"}, HUMAN)
                await until(lambda: json.loads(record_path.read_text())["name"] == "planner")
                await rig.fake.notify("thread/status/changed", {"threadId": THREAD_ID, "status": {"type": "active", "activeFlags": []}})
                await until(lambda: json.loads(record_path.read_text())["status"] == "busy")
                child_pid = thread.child_pid
                await rig.bridge.dispatch("stop", {"target": "planner"}, HUMAN)
                await until(lambda: not record_path.exists())
                return child_pid, record, os.path.exists(record["messagingSocketPath"]), rig.bridge.children
            finally:
                claude.close()

    child_pid, record, socket_left, children = run(body())
    assert record["name"] == "helper"
    assert record["pid"] == child_pid
    assert record["cwd"] == str(short_tmp / "work")
    assert record["version"] == "2.1.278"
    assert record["messagingSocketPath"] == str(short_tmp / "socks" / f"{child_pid}.sock")
    assert socket_left is False
    assert children == {}


def test_deliver_to_spawner_reaches_a_claude_spawner_by_session_id_and_logs_a_gone_one(short_tmp, caplog):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            spawner = Caller(kind="claude", claude_pid=claude.pid, claude_session_id=claude.record["sessionId"], codex_thread=None)
            try:
                await rig.start_thread(caller=spawner)
                thread = rig.bridge.state.threads[THREAD_ID]
                delivered = await rig.bridge.deliver_to_spawner(thread, "the answer is 42")
                [frame] = await asyncio.to_thread(claude.wait_for_frames, 1, 2.0)
                claude.record_path.unlink()
                with caplog.at_level(logging.WARNING, logger="antiphon.bridge"):
                    gone = await rig.bridge.deliver_to_spawner(thread, "again")
                return delivered, frame, gone
            finally:
                claude.close()

    delivered, frame, gone = run(body())
    assert delivered is True
    assert frame["type"] == "user"
    assert "the answer is 42" in frame["message"]["content"]
    assert 'from-name="helper"' in frame["message"]["content"]
    assert gone is False
    assert "spawner" in caplog.text and "gone" in caplog.text


def test_deliver_to_spawner_into_a_codex_spawner_is_a_turn_on_that_thread(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(name="parent")
            second = json.loads(json.dumps(THREAD_START.result(2)).replace(THREAD_ID, "01a0c390-0000-7000-8000-000000000002"))
            rig.fake.replies["thread/start"] = {"result": second}
            spawner = Caller(kind="codex", claude_pid=None, claude_session_id=None, codex_thread=THREAD_ID)
            await rig.start_thread(name="child", caller=spawner)
            child = rig.bridge.state.threads["01a0c390-0000-7000-8000-000000000002"]
            delivered = await rig.bridge.deliver_to_spawner(child, "child says hi")
            return delivered, rig.fake.received("turn/start")[-1]["params"]

    delivered, params = run(body())
    assert delivered is True
    assert params["threadId"] == THREAD_ID
    assert params["input"] == [{"type": "text", "text": "child says hi"}]


def test_a_child_that_dies_is_forgotten_and_respawned_on_the_next_reconcile(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread()
                thread = rig.bridge.state.threads[THREAD_ID]
                first = thread.child_pid
                os.kill(first, 9)
                await until(lambda: thread.child_pid is None)
                await rig.bridge.reconcile()
                return first, thread.child_pid
            finally:
                claude.close()

    first, second = run(body())
    assert first is not None and second is not None and first != second


# --- degradation pins ---------------------------------------------------------------


def broken_record(sessions_dir: Path, name: str, **changes) -> Path:
    """A second live record (this process again) with one departure from the expected shape."""
    base = json.loads(next(sessions_dir.glob("*.json")).read_text())
    record = {**base, "name": name, **{k: v for k, v in changes.items() if v is not None}}
    for key, value in changes.items():
        if value is None:
            record.pop(key, None)
    path = sessions_dir / f"{name}.json"
    path.write_text(json.dumps(record))
    return path


def test_a_record_missing_a_required_field_degrades_the_bridge_until_a_clean_pass(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread(name="first")
                first_child = rig.bridge.state.threads[THREAD_ID].child_pid
                bad = broken_record(rig.sessions_dir, "claude-broken", pidDomain=None)
                await rig.bridge.reconcile()
                degraded = list(rig.bridge.state.degraded)
                ping = await rig.bridge.dispatch("ping", {}, HUMAN)
                second = json.loads(json.dumps(THREAD_START.result(2)).replace(THREAD_ID, "01a0c390-0000-7000-8000-000000000002"))
                rig.fake.replies["thread/start"] = {"result": second}
                await rig.start_thread(name="second")
                second_child = rig.bridge.state.threads["01a0c390-0000-7000-8000-000000000002"].child_pid
                first_alive = rig.bridge.state.threads[THREAD_ID].child_pid == first_child and THREAD_ID in rig.bridge.children
                bad.unlink()
                await rig.bridge.reconcile()
                return degraded, ping, second_child, first_alive, rig.bridge.state.degraded, rig.bridge.state.threads["01a0c390-0000-7000-8000-000000000002"].child_pid
            finally:
                claude.close()

    degraded, ping, second_child, first_alive, cleared, registered_later = run(body())
    assert len(degraded) == 1
    assert "pidDomain" in degraded[0] and "claude-broken.json" in degraded[0]
    assert ping["degraded"] == degraded
    assert second_child is None
    assert first_alive is True
    assert cleared == []
    assert registered_later is not None


def test_a_wrong_protocol_number_is_a_degraded_reason(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                broken_record(rig.sessions_dir, "claude-v2", peerProtocol=2)
                await rig.bridge.reconcile()
                return rig.bridge.state.degraded
            finally:
                claude.close()

    [reason] = run(body())
    assert "peerProtocol" in reason and "2" in reason


def test_a_record_whose_process_vanishes_during_the_pass_is_skipped_not_a_failure(short_tmp, monkeypatch):
    from antiphon import bridge as bridge_mod

    calls = []
    real = bridge_mod.registry.pins_ok

    def flaky(record, proc_root="/proc"):
        calls.append(record.path.name)
        if record.path.name == "claude-vanishing.json":
            raise FileNotFoundError(f"/proc/{record.pid}/stat")
        return real(record, proc_root)

    monkeypatch.setattr(bridge_mod.registry, "pins_ok", flaky)

    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                broken_record(rig.sessions_dir, "claude-vanishing")
                await rig.bridge.reconcile()
                return rig.bridge.state.degraded
            finally:
                claude.close()

    assert run(body()) == []
    assert "claude-vanishing.json" in calls


def test_method_not_found_on_a_pinned_method_degrades_with_the_method_name(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/turns/list"] = turns_list(TURN_STARTED["turn"])
            rig.fake.replies["turn/steer"] = {"error": {"code": -32601, "message": "Method not found"}}
            rig.fake.replies["turn/start"] = {"result": TURN_STARTED}
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "x"}, HUMAN)
            degraded = list(rig.bridge.state.degraded)
            rig.fake.replies["turn/steer"] = {"result": STEERED}
            await rig.bridge.dispatch("send", {"target": "helper", "text": "y"}, HUMAN)
            return degraded, rig.bridge.state.degraded

    degraded, after = run(body())
    assert degraded == ["codex protocol: turn/steer unsupported"]
    assert after == []


def test_an_unknown_frame_is_logged_once_per_action(short_tmp, caplog):
    probe = [f for f in captured_frames("peer-frames.jsonl", "frame") if f.get("action") == "sandbox_probe"][0]

    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread()
                sock = str(short_tmp / "socks" / f"{rig.bridge.state.threads[THREAD_ID].child_pid}.sock")
                with caplog.at_level(logging.WARNING, logger="antiphon.bridge"):
                    for _ in range(2):
                        await asyncio.to_thread(send_frame, sock, probe)
                    await asyncio.to_thread(send_frame, sock, {**probe, "action": "other_probe"})
                    await asyncio.sleep(0.5)
            finally:
                claude.close()

    run(body())
    warnings = [r.getMessage() for r in caplog.records if "unknown frame" in r.getMessage()]
    assert len([w for w in warnings if "sandbox_probe" in w]) == 1
    assert len([w for w in warnings if "other_probe" in w]) == 1


# --- rename, Codex-side send and notify, the effort dial ---------------------------

CODEX_ME = Caller(kind="codex", claude_pid=None, claude_session_id=None, codex_thread=THREAD_ID)
CODEX_UNHOSTED = Caller(kind="codex", claude_pid=None, claude_session_id=None, codex_thread=None)
OTHER_ID = "01a0c390-0000-7000-8000-000000000002"
CAPTURED_IDLE_NOTICE = captured_frames("peer-frames-idle-notice.jsonl", "sent")[0]


def second_thread_reply() -> dict:
    return {"result": json.loads(json.dumps(THREAD_START.result(2)).replace(THREAD_ID, OTHER_ID))}


def claude_caller(claude: FakeClaude) -> Caller:
    return Caller(kind="claude", claude_pid=claude.pid, claude_session_id=claude.record["sessionId"], codex_thread=None)


def child_sock(rig: Rig, thread_id: str) -> str:
    return str(rig.tmp / "socks" / f"{rig.bridge.state.threads[thread_id].child_pid}.sock")


def test_effort_is_sent_on_the_first_turn_even_after_a_daemon_reconnect(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(effort="high")
            first_epoch = rig.bridge.daemon.epoch
            await rig.fake.drop()
            await until(lambda: rig.bridge.daemon is not None and rig.bridge.daemon.epoch > first_epoch)
            await until(lambda: len(rig.fake.received("thread/resume")) == 1)
            await rig.bridge.dispatch("send", {"target": "helper", "text": "first"}, HUMAN)
            await rig.fake.notify("turn/completed", completion(TURN_ID))
            await until(lambda: rig.bridge.state.threads[THREAD_ID].status == "idle")
            await rig.bridge.dispatch("send", {"target": "helper", "text": "second"}, HUMAN)
            return [r["params"] for r in rig.fake.received("turn/start")]

    first, second = run(body())
    assert first["effort"] == "high"
    assert "effort" not in second


def test_rename_dedupes_against_a_live_claude_record(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks", name="planner")
            try:
                await rig.start_thread(name="helper")
                result = await rig.bridge.dispatch("name", {"target": "helper", "new": "planner"}, HUMAN)
                return result, rig.fake.received("thread/name/set")[-1]["params"]
            finally:
                claude.close()

    result, params = run(body())
    assert result["name"] == "planner-2"
    assert params == {"threadId": THREAD_ID, "name": "planner-2"}


def test_a_codex_caller_without_a_target_renames_its_own_thread(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(name="helper")
            result = await rig.bridge.dispatch("name", {"target": None, "new": "planner"}, CODEX_ME)
            with pytest.raises(ipc.IpcError) as unhosted:
                await rig.bridge.dispatch("name", {"target": None, "new": "x"}, CODEX_UNHOSTED)
            return result, rig.bridge.state.threads[THREAD_ID].name, unhosted.value.kind

    result, name, kind = run(body())
    assert result == {"name": "planner", "thread_id": THREAD_ID, "former": "helper"}
    assert name == "planner"
    assert kind == "precondition"


def test_a_codex_caller_renames_the_threads_it_spawned_but_not_others(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(name="helper")
            rig.fake.replies["thread/start"] = second_thread_reply()
            await rig.start_thread(name="other", caller=HUMAN)
            with pytest.raises(ipc.IpcError) as forbidden:
                await rig.bridge.dispatch("name", {"target": "other", "new": "mine"}, CODEX_ME)
            rig.bridge.state.threads[OTHER_ID].spawner = THREAD_ID
            allowed = await rig.bridge.dispatch("name", {"target": "other", "new": "mine"}, CODEX_ME)
            return forbidden.value, allowed

    error, allowed = run(body())
    assert error.kind == "forbidden"
    assert "codex caller" in error.message
    assert allowed == {"name": "mine", "thread_id": OTHER_ID, "former": "other"}


def test_a_codex_caller_sends_to_a_claude_session_as_a_labelled_message(short_tmp, monkeypatch):
    from antiphon import peers

    monkeypatch.setattr(peers, "RECEIPT_WAIT", 0.3)

    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread(name="helper")
                result = await rig.bridge.dispatch("send", {"target": "claude-main", "text": "hello there"}, CODEX_ME)
                [frame] = await asyncio.to_thread(claude.wait_for_frames, 1, 2.0)
                return result, frame, rig.fake.received("turn/start")
            finally:
                claude.close()

    result, frame, turns = run(body())
    assert result["kind"] == "sent"
    assert result["msg_id"] == frame["msg_id"]
    assert frame["type"] == "user"
    assert frame["message"]["content"].startswith('<cross-session-message from="uds:')
    assert 'from-name="helper"' in frame["message"]["content"]
    assert "\nhello there\n" in frame["message"]["content"]
    assert turns == []


def test_a_deliverys_awaiter_runs_before_the_childs_next_event_is_dispatched(short_tmp):
    """A receipt that arrives in the same read as the child's `sent` must find the send
    already waiting for it, so the reader yields to the awaiter before parsing on."""
    from antiphon.bridge import PeerChild

    class StubProc:
        pid = 1
        returncode = None

        def __init__(self):
            self.stdout = asyncio.StreamReader()
            self.stdin = type("Stdin", (), {"write": lambda self, data: None, "drain": staticmethod(_noop)})()

        async def wait(self):
            return 0

    async def _noop():
        pass

    async def body():
        events = []

        async def on_event(thread_id, event):
            events.append(event)

        child = PeerChild(THREAD_ID, short_tmp / "peer.log", short_tmp / "cc", on_event)
        child.proc = StubProc()
        child._reader = asyncio.create_task(child._read())

        async def sender():
            # What a labelled send does: the events seen at the moment deliver() returns.
            answer = await child.deliver("/nowhere.sock", "hi", "helper")
            return answer, list(events)

        sending = asyncio.create_task(sender())
        await asyncio.sleep(0.01)
        child.proc.stdout.feed_data(b'{"ev": "sent", "msg_id": "m1"}\n{"ev": "status", "orig_msg_id": "m1", "status": "held", "detail": "busy"}\n')
        answer, seen_when_resumed = await sending
        child.proc.stdout.feed_eof()
        await child._reader
        return answer, seen_when_resumed, events

    answer, seen_when_resumed, events = run(body())
    assert answer == {"ev": "sent", "msg_id": "m1"}
    assert seen_when_resumed == []
    assert [e["ev"] for e in events] == ["status", "exited"]


class StubProc:
    """A peer child process stand-in: a controllable stdout, a stdin that swallows
    writes, and a returncode the reader's kill/wait can move off None."""

    pid = 4321

    def __init__(self):
        self.returncode = None
        self.stdout = asyncio.StreamReader()

        async def _drain():
            pass

        self.stdin = type("Stdin", (), {"write": lambda self, data: None, "drain": staticmethod(_drain)})()
        self.killed = False

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def test_a_delivery_that_times_out_is_reported_and_the_reader_keeps_relaying(short_tmp, monkeypatch):
    from antiphon import bridge as bridge_mod
    from antiphon.bridge import PeerChild

    monkeypatch.setattr(bridge_mod, "DELIVER_TIMEOUT", 0.1)

    async def body():
        events = []

        async def on_event(thread_id, event):
            events.append(event)

        child = PeerChild(THREAD_ID, short_tmp / "peer.log", short_tmp / "cc", on_event)
        child.proc = StubProc()
        child._reader = asyncio.create_task(child._read())
        answer = await child.deliver("/nowhere.sock", "hi", "helper")  # no answer within the timeout
        # The late `sent` for the timed-out delivery, then a real inbound frame.
        child.proc.stdout.feed_data(
            b'{"ev": "sent", "msg_id": "m1"}\n'
            b'{"ev": "inbound", "msg_id": "m2", "from_sock": "s", "from_name": "x", "text": "y"}\n'
        )
        await until(lambda: any(e["ev"] == "inbound" for e in events))
        reader_alive = not child._reader.done()
        child.proc.stdout.feed_eof()
        await child._reader
        return answer, [e["ev"] for e in events], reader_alive

    answer, event_kinds, reader_alive = run(body())
    assert answer["ev"] == "send_failed"
    assert reader_alive
    assert event_kinds == ["inbound", "exited"]


def test_a_reader_error_while_the_child_lives_kills_it_and_emits_exited(short_tmp):
    from antiphon.bridge import PeerChild

    async def body():
        events = []

        async def on_event(thread_id, event):
            events.append(event)

        child = PeerChild(THREAD_ID, short_tmp / "peer.log", short_tmp / "cc", on_event)
        child.proc = StubProc()
        child._reader = asyncio.create_task(child._read())
        child.proc.stdout.feed_data(b"not json\n")
        await child._reader
        return child.proc.killed, events

    killed, events = run(body())
    assert killed is True
    assert [e["ev"] for e in events] == ["exited"]


def test_a_send_the_child_cannot_write_is_a_delivery_error(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread(name="helper")
                claude.listener.close()
                with pytest.raises(ipc.IpcError) as info:
                    await rig.bridge.dispatch("send", {"target": "claude-main", "text": "hello"}, CODEX_ME)
                return info.value
            finally:
                claude.record_path.unlink()

    error = run(body())
    assert error.kind == "delivery_rejected"
    assert "claude-main" in error.message and "FileNotFoundError" in error.message


def test_a_negative_receipt_within_the_wait_is_a_delivery_error(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread(name="helper")
                sending = asyncio.create_task(rig.bridge.dispatch("send", {"target": "claude-main", "text": "hello"}, CODEX_ME))
                [frame] = await asyncio.to_thread(claude.wait_for_frames, 1, 2.0)
                # No negative receipt from a real Claude session is captured; this is the
                # shape the peer child parses, built the way the peer tests build it.
                held = {
                    "type": "control",
                    "action": "peer_message_status",
                    "orig_msg_id": frame["msg_id"],
                    "status": "held",
                    "drop_reason": "session is busy with a permission prompt",
                    "from": f"uds:{claude.sock_path}",
                    "msgV": 1,
                    "msg_id": str(uuid.uuid4()),
                }
                await asyncio.to_thread(send_frame, child_sock(rig, THREAD_ID), held)
                with pytest.raises(ipc.IpcError) as info:
                    await asyncio.wait_for(sending, 5)
                return info.value
            finally:
                claude.close()

    error = run(body())
    assert error.kind == "delivery_rejected"
    assert "held" in error.message and "permission prompt" in error.message


def test_a_codex_caller_sends_to_another_codex_thread_through_its_child(short_tmp, monkeypatch):
    from antiphon import peers

    monkeypatch.setattr(peers, "RECEIPT_WAIT", 0.3)

    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread(name="helper")
                rig.fake.replies["thread/start"] = second_thread_reply()
                await rig.start_thread(name="other")
                result = await rig.bridge.dispatch("send", {"target": "other", "text": "ping"}, CODEX_ME)
                turn_start = await asyncio.wait_for(rig.fake.wait_request("turn/start"), 5)
                return result, turn_start["params"], claude.frames
            finally:
                claude.close()

    result, params, claude_frames = run(body())
    assert result["kind"] == "sent"
    assert params["threadId"] == OTHER_ID
    assert params["input"] == [{"type": "text", "text": "[from helper via antiphon]\nping"}]
    assert claude_frames == []


def test_a_codex_caller_sends_directly_to_a_thread_it_spawned(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(name="helper")
            rig.fake.replies["thread/start"] = second_thread_reply()
            await rig.start_thread(name="child", caller=CODEX_ME)
            result = await rig.bridge.dispatch("send", {"target": "child", "text": "go"}, CODEX_ME)
            return result, rig.fake.received("turn/start")[0]["params"]

    result, params = run(body())
    assert result["kind"] == "started"
    assert params["threadId"] == OTHER_ID
    assert params["input"] == [{"type": "text", "text": "go"}]


def test_a_codex_caller_outside_a_hosted_thread_cannot_send_a_labelled_message(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread(name="helper")
                with pytest.raises(ipc.IpcError) as info:
                    await rig.bridge.dispatch("send", {"target": "claude-main", "text": "x"}, CODEX_UNHOSTED)
                return info.value
            finally:
                claude.close()

    error = run(body())
    assert error.kind == "precondition"
    assert "CODEX_THREAD_ID" in error.message


def test_a_claude_caller_sending_to_a_claude_session_is_told_to_use_send_message(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                with pytest.raises(ipc.IpcError) as info:
                    await rig.bridge.dispatch("send", {"target": "claude-main", "text": "x"}, claude_caller(claude))
                return info.value
            finally:
                claude.close()

    error = run(body())
    assert error.kind == "usage"
    assert "SendMessage" in error.message


def test_notify_subscribes_to_the_peer_and_relays_its_idle_notice_as_a_turn(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread(name="helper")
                result = await rig.bridge.dispatch("notify", {"target": "claude-main"}, CODEX_ME)
                [subscribe] = await asyncio.to_thread(claude.wait_for_frames, 1, 2.0)
                notice = dict(CAPTURED_IDLE_NOTICE, orig_msg_id=subscribe["msg_id"])
                notice["from"] = f"uds:{claude.sock_path}"
                await asyncio.to_thread(send_frame, child_sock(rig, THREAD_ID), notice)
                turn_start = await asyncio.wait_for(rig.fake.wait_request("turn/start"), 5)
                return result, subscribe, turn_start["params"]
            finally:
                claude.close()

    result, subscribe, params = run(body())
    assert result == {"name": "claude-main"}
    assert subscribe["action"] == "notify_when_idle"
    assert params["threadId"] == THREAD_ID
    assert params["input"] == [{"type": "text", "text": f"Peer claude-main is idle: {CAPTURED_IDLE_NOTICE['detail']}"}]


def test_ls_rows_carry_a_sub_agents_nickname_and_role(short_tmp):
    parent = copy.deepcopy(ADOPTION.result(2))
    parent["thread"]["id"] = SUB_AGENT_PARENT
    parent["thread"]["name"] = "orchestrator"
    sub = copy.deepcopy(SUB_AGENT.result(2, occurrence=1))
    sub["thread"]["agentRole"] = "reviewer"

    def read(params):
        return {"result": sub if params["threadId"] == SUB_AGENT_ID else parent}

    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["thread/read"] = read
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [SUB_AGENT_ID, SUB_AGENT_PARENT], "nextCursor": None}}
            await rig.bridge.reconcile()
            return await rig.bridge.dispatch("ls", {}, HUMAN)

    [_, row] = run(body())
    assert (row["name"], row["role"], row["parent"]) == ("Bernoulli", "reviewer", "orchestrator")


def test_stop_during_a_reconcile_pass_leaves_no_peer_registered(short_tmp, monkeypatch):
    from antiphon.bridge import PeerChild

    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            entered, release = asyncio.Event(), asyncio.Event()
            original_close = PeerChild.close

            async def close(child):
                entered.set()
                await release.wait()
                await original_close(child)

            try:
                await rig.start_thread()
                monkeypatch.setattr(PeerChild, "close", close)
                stop = asyncio.create_task(rig.bridge.dispatch("stop", {"target": "helper"}, HUMAN))
                await entered.wait()
                reconcile = asyncio.create_task(rig.bridge.reconcile())
                await asyncio.sleep(0.1)
                release.set()
                await asyncio.gather(stop, reconcile)
                records = [json.loads(p.read_text()) for p in rig.sessions_dir.glob("*.json")]
                peers = [r for r in records if r["name"] == "helper"]
                for record in peers:
                    os.kill(record["pid"], 15)
                assert peers == []
                assert rig.bridge.children == {}
                await rig.bridge.dispatch("resume", {"target": "helper"}, HUMAN)
                assert rig.bridge.state.threads[THREAD_ID].name == "helper"
            finally:
                release.set()
                claude.close()

    run(body())


@pytest.mark.parametrize("deleted", [False, True])
def test_ensure_peer_closes_a_child_whose_thread_was_retired_while_it_registered(short_tmp, monkeypatch, deleted):
    from antiphon.bridge import PeerChild

    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            thread = rig.bridge.state.threads[THREAD_ID]
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            entered, release = asyncio.Event(), asyncio.Event()
            original_register = PeerChild.register

            async def register(child, **fields):
                result = await original_register(child, **fields)
                entered.set()
                await release.wait()
                return result

            monkeypatch.setattr(PeerChild, "register", register)
            try:
                spawn = asyncio.create_task(rig.bridge.reconcile() if deleted else rig.bridge.ensure_peer(thread))
                await entered.wait()
                if deleted:
                    await rig.bridge.on_thread_deleted(DELETED_NOTICE)
                else:
                    await rig.bridge._retire(thread)
                release.set()
                await spawn
                assert THREAD_ID not in rig.bridge.children
                assert thread.child_pid is None
                assert not any(json.loads(p.read_text())["name"] == "helper" for p in rig.sessions_dir.glob("*.json"))
            finally:
                release.set()
                claude.close()

    run(body())


def test_an_old_childs_exit_does_not_evict_a_newer_child_of_the_same_thread(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread()
                thread = rig.bridge.state.threads[THREAD_ID]
                old = rig.bridge.children.pop(THREAD_ID)
                await rig.bridge.ensure_peer(thread)
                new = rig.bridge.children[THREAD_ID]
                try:
                    await old.close()
                    assert rig.bridge.children.get(THREAD_ID) is new
                    assert thread.child_pid == new.pid
                finally:
                    await new.close()
            finally:
                claude.close()

    run(body())


@pytest.mark.parametrize("hosted", [False, True])
def test_an_untracked_child_answers_an_inbound_message_with_a_dropped_receipt_and_exits(short_tmp, hosted, caplog):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            child = None
            try:
                await rig.start_thread()
                child = rig.bridge.children[THREAD_ID]
                if hosted:
                    rig.bridge.children.pop(THREAD_ID)
                else:
                    rig.bridge.state.threads.pop(THREAD_ID)
                frame = captured_frames("peer-frames.jsonl", "frame")[0]
                record = json.loads((rig.sessions_dir / f"{child.pid}.json").read_text())
                before = len(rig.fake.received("turn/start"))
                await asyncio.to_thread(claude.replay, frame, record["messagingSocketPath"])
                await until(lambda: bool(claude.frames) and child.proc.returncode is not None)
                assert claude.frames[-1]["status"] == "dropped"
                assert claude.frames[-1]["orig_msg_id"] == frame["msg_id"]
                assert len(rig.fake.received("turn/start")) == before
                assert str(child.pid) in caplog.text
            finally:
                if child is not None:
                    await child.close()
                claude.close()

    run(body())


@pytest.mark.parametrize("case,elapsed,retired", [
    ("idle", 3601, True), ("idle", 3599, False), ("busy", 3601, False),
    ("active", 3601, False), ("pending", 3601, False), ("human", 7200, False),
    ("hosted", 7200, False), ("live", 7200, False),
])
def test_retire_threads_after_their_claude_spawner_has_been_gone_an_hour(short_tmp, case, elapsed, retired):
    async def body():
        async with Rig(short_tmp) as rig:
            now = [0.0]
            rig.bridge._clock = lambda: now[0]
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks") if case == "live" else None
            try:
                await rig.start_thread(caller=HUMAN if case == "human" else CLAUDE)
                thread = rig.bridge.state.threads[THREAD_ID]
                if case == "hosted":
                    thread.spawner = THREAD_ID
                if case == "live":
                    thread.spawner = json.loads(next(rig.sessions_dir.glob("*.json")).read_text())["sessionId"]
                await rig.bridge.reconcile()
                if case == "busy":
                    thread.status = "busy"
                if case == "active":
                    thread.active_turn_id = TURN_ID
                if case == "pending":
                    denial = load_fixture("guardian-retry-high.jsonl").notifications("item/autoApprovalReview/completed")[0]
                    await rig.bridge.approvals.on_review_completed(for_thread(denial))
                now[0] = elapsed
                await rig.bridge.reconcile()
                assert (THREAD_ID not in rig.bridge.state.threads) is retired
                assert (rig.bridge.state.stopped.get("helper") == THREAD_ID) is retired
                if retired:
                    with pytest.raises(ipc.IpcError, match="antiphon resume"):
                        await rig.bridge.dispatch("status", {"target": "helper"}, HUMAN)
                    assert rig.fake.received("thread/unsubscribe")
            finally:
                if claude:
                    claude.close()

    run(body())


def test_peer_logs_use_the_full_thread_id(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            try:
                await rig.start_thread()
                assert (rig.home / "log" / f"peer-{THREAD_ID}.log").exists()
            finally:
                claude.close()
    run(body())


@pytest.mark.parametrize("already_known", [False, True])
def test_sub_agents_of_stopped_threads_are_not_read_every_pass(short_tmp, already_known):
    from antiphon.state import SubAgent

    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            child = {**SUB_AGENT_THREAD, "parentThreadId": THREAD_ID}
            rig.fake.replies["thread/read"] = {"result": {"thread": child}}
            if already_known:
                rig.bridge.state.threads[THREAD_ID].sub_agents[SUB_AGENT_ID] = SubAgent(thread_id=SUB_AGENT_ID, nickname=SUB_AGENT_THREAD.get("agentNickname"), role=SUB_AGENT_THREAD.get("agentRole"), status="idle")
            await rig.bridge.dispatch("stop", {"target": "helper"}, HUMAN)
            rig.fake.replies["thread/loaded/list"] = {"result": {"data": [THREAD_ID, SUB_AGENT_ID], "nextCursor": None}}
            await rig.bridge.reconcile()
            before = len(rig.fake.received("thread/read"))
            await rig.bridge.reconcile()
            assert len(rig.fake.received("thread/read")) == before
    run(body())


def test_ensure_peer_does_not_spawn_for_an_unhosted_thread(short_tmp, monkeypatch):
    from antiphon.bridge import PeerChild

    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            thread = rig.bridge.state.threads.pop(THREAD_ID)
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            original_spawn = PeerChild.spawn
            spawned = []

            async def spawn(child):
                spawned.append(child)
                await original_spawn(child)

            monkeypatch.setattr(PeerChild, "spawn", spawn)
            try:
                await rig.bridge.ensure_peer(thread)
                assert spawned == []
            finally:
                claude.close()
    run(body())


@pytest.mark.parametrize("activity", ["turn", "escalation", "deleted"])
def test_auto_retirement_preserves_activity_arriving_during_unsubscribe(short_tmp, activity):
    async def body():
        async with Rig(short_tmp) as rig:
            now = [0.0]
            rig.bridge._clock = lambda: now[0]
            await rig.start_thread(caller=CLAUDE)
            await rig.bridge.reconcile()
            entered, release = asyncio.Event(), asyncio.Event()

            async def unsubscribe(params):
                entered.set()
                await release.wait()
                return {"result": {}}

            rig.fake.replies["thread/unsubscribe"] = unsubscribe
            now[0] = 3601
            reconcile = asyncio.create_task(rig.bridge.reconcile())
            await entered.wait()
            thread = rig.bridge.state.threads[THREAD_ID]
            if activity == "turn":
                await rig.bridge.on_turn_started(for_thread(APPROVAL.notifications("turn/started")[0]))
            elif activity == "deleted":
                await rig.bridge.on_thread_deleted(DELETED_NOTICE)
            else:
                denial = load_fixture("guardian-retry-high.jsonl").notifications("item/autoApprovalReview/completed")[0]
                await rig.bridge.approvals.on_review_completed(for_thread(denial))
            release.set()
            await reconcile
            if activity == "deleted":
                assert THREAD_ID not in rig.bridge.state.threads
            else:
                assert rig.bridge.state.threads.get(THREAD_ID) is thread
            assert "helper" not in rig.bridge.state.stopped
    run(body())


def test_auto_retirement_refreshes_cached_idle_status_before_retiring(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            now = [0.0]
            rig.bridge._clock = lambda: now[0]
            await rig.start_thread(caller=CLAUDE)
            await rig.bridge.reconcile()
            rig.bridge.subscribed.clear()
            resumed = copy.deepcopy(RESTART.result(6))
            resumed["thread"]["status"] = {"type": "active", "activeFlags": []}
            rig.fake.replies["thread/resume"] = {"result": resumed}
            now[0] = 3601
            await rig.bridge.reconcile()
            assert THREAD_ID in rig.bridge.state.threads
            assert rig.bridge.state.threads[THREAD_ID].status == "busy"
    run(body())


def test_spawner_return_resets_the_retirement_grace_period(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            now = [0.0]
            rig.bridge._clock = lambda: now[0]
            claude = FakeClaude(rig.sessions_dir, short_tmp / "socks")
            record_path = next(rig.sessions_dir.glob("*.json"))
            record = record_path.read_text()
            try:
                await rig.start_thread()
                thread = rig.bridge.state.threads[THREAD_ID]
                thread.spawner = json.loads(record)["sessionId"]
                record_path.unlink()
                await rig.bridge.reconcile()
                now[0] = 3500
                record_path.write_text(record)
                await rig.bridge.reconcile()
                record_path.unlink()
                now[0] = 4000
                await rig.bridge.reconcile()
                now[0] = 7500
                await rig.bridge.reconcile()
                assert THREAD_ID in rig.bridge.state.threads
                now[0] = 7601
                await rig.bridge.reconcile()
                assert THREAD_ID not in rig.bridge.state.threads
            finally:
                claude.close()
    run(body())


def completion(turn_id):
    notice = for_thread(COMPLETED_NOTICE)
    notice["turn"]["id"] = turn_id
    return notice


def start_turn_reply(turn_id):
    return {"result": {"turn": {**TURN_STARTED["turn"], "id": turn_id}}}


def test_turn_end_names_the_turn_the_caller_was_given(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            sent = await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            thread = rig.bridge.state.threads[THREAD_ID]
            assert rig.bridge.turn_end(thread) is None
            await rig.bridge.on_turn_completed(completion(TURN_ID))
            assert rig.bridge.turn_end(thread) == {"origin": sent["turn_id"], "status": "completed", "final": thread.final}
            assert sent["origin"] == TURN_ID
            await rig.bridge.dispatch("stop", {"target": THREAD_ID}, HUMAN)
            assert THREAD_ID not in rig.bridge.state.turn_ends

    run(body())


async def carried_turn(rig):
    rig.fake.replies["turn/start"] = [start_turn_reply(TURN_ID), start_turn_reply("continued")]
    await rig.start_thread()
    sent = await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
    rig.fake.replies["thread/turns/list"] = restarted_mid_turn()
    await rig.fake.drop()
    thread = rig.bridge.state.threads[THREAD_ID]
    await until(lambda: thread.active_turn_id == "continued")
    return thread, sent["turn_id"]


def test_steer_after_carry_on_keeps_the_origin(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            thread, original = await carried_turn(rig)
            rig.fake.replies["thread/turns/list"] = turns_list({**TURN_STARTED["turn"], "id": "continued"})
            rig.fake.replies["turn/steer"] = {"result": {"turnId": "continued"}}
            sent = await rig.bridge.dispatch("send", {"target": "helper", "text": "also this"}, HUMAN)
            assert sent["kind"] == "steered" and sent["turn_id"] == "continued"
            assert sent["origin"] == original
            await rig.bridge.on_turn_completed(completion("continued"))
            assert rig.bridge.turn_end(thread)["origin"] == original

    run(body())


def test_a_follow_up_turn_replaces_the_ended_record(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            thread = rig.bridge.state.threads[THREAD_ID]
            await rig.bridge.on_turn_completed(completion("previous"))
            await rig.bridge.dispatch("send", {"target": "helper", "text": "more"}, HUMAN)
            assert rig.bridge.turn_end(thread)["origin"] == "previous"
            await rig.bridge.on_turn_completed(completion(TURN_ID))
            assert rig.bridge.turn_end(thread)["origin"] == TURN_ID

    run(body())


def test_turn_end_is_recorded_once_when_live_arrives_during_recovery(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            thread = rig.bridge.state.threads[THREAD_ID]
            announced = []

            async def announce(thread, final):
                announced.append(final)

            async def list_turns(params):
                await rig.bridge.on_turn_completed(completion(TURN_ID))
                return turns_list(COMPLETED_TURN)

            rig.bridge._announce_turn_end = announce
            rig.fake.replies["thread/turns/list"] = list_turns
            waiting = asyncio.create_task(rig.bridge.dispatch("wait", {"target": THREAD_ID}, HUMAN))
            await rig.bridge._recover_turn(rig.bridge.daemon, thread, TURN_ID)
            answer = await asyncio.wait_for(waiting, 1)
            assert announced == [answer["final"]]
            assert thread.final == answer["final"]

    run(body())


def test_recovery_runs_for_an_idle_thread_with_an_active_turn(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            thread = rig.bridge.state.threads[THREAD_ID]
            thread.active_turn_id = COMPLETED_TURN["id"]
            await rig.bridge._subscribe(rig.bridge.daemon, thread, cold=False)
            assert thread.active_turn_id is None
            assert rig.bridge.turn_end(thread) == {"origin": COMPLETED_TURN["id"], "status": "completed", "final": "BLOCKED"}

    run(body())


@pytest.mark.parametrize("collision", ["thread", "session"])
def test_a_full_thread_id_wins_over_a_name(short_tmp, collision, request):
    from antiphon.state import SessionState

    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            rig.fake.replies["thread/start"] = second_thread_reply()
            await rig.start_thread(name="child", caller=CODEX_ME)
            if collision == "thread":
                # A name saved before the bridge reserved thread ids.
                rig.bridge.state.threads[THREAD_ID].name = OTHER_ID
            else:
                claude = FakeClaude(rig.sessions_dir, short_tmp / "socks", name=OTHER_ID)
                request.addfinalizer(claude.close)
                sid = claude.record["sessionId"]
                rig.bridge.state.sessions[sid] = SessionState(sid, OTHER_ID, "/work", "human")
            target = {"target": OTHER_ID}
            assert (await rig.bridge.dispatch("status", target, HUMAN))["thread_id"] == OTHER_ID
            assert (await rig.bridge.dispatch("wait", target, HUMAN))["thread_id"] == OTHER_ID
            sent = await rig.bridge.dispatch("send", {**target, "text": "go"}, CODEX_ME)
            assert sent["thread_id"] == OTHER_ID
            assert rig.fake.received("turn/start")[0]["params"]["threadId"] == OTHER_ID
            if collision == "session":
                assert not claude.frames
            assert await rig.bridge.dispatch("interrupt", target, CODEX_ME) == {"turn_id": TURN_ID}
            await rig.bridge.dispatch("stop", target, CODEX_ME)
            assert set(rig.bridge.state.threads) == {THREAD_ID}

    run(body())


def test_send_reply_after_completion_does_not_reopen_the_turn(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()

            async def fast_turn(params):
                await rig.bridge.on_turn_completed(completion(TURN_ID))
                return start_turn_reply(TURN_ID)

            rig.fake.replies["turn/start"] = fast_turn
            sent = await rig.bridge.dispatch("send", {"target": "helper", "text": "go"}, HUMAN)
            thread = rig.bridge.state.threads[THREAD_ID]
            assert thread.active_turn_id is None and thread.status == "idle"
            assert rig.bridge.turn_end(thread)["origin"] == sent["origin"] == TURN_ID

    run(body())


def test_reconcile_recovers_an_unloaded_thread_with_an_active_turn(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            thread = rig.bridge.state.threads[THREAD_ID]
            thread.active_turn_id = COMPLETED_TURN["id"]
            await rig.bridge.on_thread_closed({"threadId": THREAD_ID})
            await rig.bridge.reconcile()
            assert thread.active_turn_id is None
            assert rig.bridge.turn_end(thread)["origin"] == COMPLETED_TURN["id"]

    run(body())


def test_start_failure_after_creation_names_the_thread(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            rig.fake.replies["turn/start"] = {"error": NO_ROLLOUT}
            with pytest.raises(ipc.IpcError) as failure:
                await rig.start_thread(prompt="go")
            assert failure.value.kind == "delivery_rejected"
            assert "helper" in failure.value.message and THREAD_ID in failure.value.message
            await rig.bridge.dispatch("stop", {"target": THREAD_ID}, HUMAN)

    run(body())


APPROVED = load_fixture("auto-review-approved.jsonl")
REASONING_STARTED = APPROVED.notifications("item/started")[1]
IDLE_STATUS = next(n for n in APPROVED.notifications("thread/status/changed") if n["status"]["type"] == "idle")


def test_feed_reports_state_and_lines(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            for message in APPROVED.messages:
                if message.get("method") in ("turn/started", "turn/completed", "item/started", "item/completed", "thread/tokenUsage/updated"):
                    for target in (THREAD_ID, "other"):
                        await rig.bridge._on_notification(message["method"], for_thread(message["params"], target))
            assert rig.bridge.activity.after("other", None)[0] == []
            feed = await rig.bridge.dispatch("feed", {"target": "helper"}, HUMAN)
            assert feed.pop("cursor")
            assert feed == {
                "thread_id": THREAD_ID, "status": "idle", "active_turn_id": None, "pending": 0, "gap": False,
                "tokens": {"input": 14224, "output": 250},
                "ended": {"origin": APPROVED.notifications("turn/started")[0]["turn"]["id"],
                          "status": "completed", "final": "DONE"},
                "lines": ["thinking", "I’ll create the requested file at that exact path, requesting permission if the sandbox requires it.",
                          "thinking", "$ touch"],
            }

    run(body())


def test_feed_usage_only_counts_while_hosted(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            target = {"target": THREAD_ID}
            usage = for_thread(APPROVED.notifications("thread/tokenUsage/updated")[1])
            await rig.bridge.on_token_usage(usage)
            await rig.start_thread()
            assert (await rig.bridge.dispatch("feed", target, HUMAN))["tokens"] is None
            await rig.bridge.on_token_usage(usage)
            assert (await rig.bridge.dispatch("feed", target, HUMAN))["tokens"] == {"input": 14031, "output": 245}
            await rig.bridge.dispatch("stop", target, HUMAN)
            await rig.bridge.dispatch("resume", target, HUMAN)
            assert (await rig.bridge.dispatch("feed", target, HUMAN))["tokens"] is None

    run(body())


def test_feed_usage_rides_on_timeout_without_waking_the_poll(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            target = {"target": THREAD_ID}
            first = await rig.bridge.dispatch("feed", target, HUMAN)
            notices = APPROVED.notifications("thread/tokenUsage/updated")
            await rig.bridge.on_token_usage(for_thread(notices[0]))
            poll = {**target, "after": first["cursor"], "wait": 0.2}
            clock = asyncio.get_running_loop().time
            start = clock()
            waiting = asyncio.create_task(rig.bridge.dispatch("feed", poll, HUMAN))
            await asyncio.sleep(0)
            await rig.bridge.on_token_usage(for_thread(notices[1]))
            reply = await waiting
            assert clock() - start >= 0.19
            assert reply["cursor"] == first["cursor"]
            assert reply["tokens"] == {"input": 14031, "output": 245}

    run(body())


def test_feed_after_cursor_returns_only_new_lines(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(prompt="go")
            first = await rig.bridge.dispatch("feed", {"target": THREAD_ID}, HUMAN)
            assert first["active_turn_id"] == TURN_ID and first["ended"] is None
            await rig.bridge.on_item_started(for_thread(REASONING_STARTED))
            second = await rig.bridge.dispatch("feed", {"target": THREAD_ID, "after": first["cursor"]}, HUMAN)
            assert second["lines"] == ["thinking"]
            again = await rig.bridge.dispatch("feed", {"target": THREAD_ID, "after": second["cursor"]}, HUMAN)
            assert again["lines"] == [] and not again["gap"]

    run(body())


@pytest.mark.parametrize("event", ["line", "status", "end"])
def test_feed_wait_returns_early(short_tmp, event):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            waiting = asyncio.create_task(rig.bridge.dispatch("feed", {"target": THREAD_ID, "wait": 5}, HUMAN))
            await asyncio.sleep(0)
            if event == "line":
                await rig.bridge.on_item_started(for_thread(REASONING_STARTED))
                assert (await asyncio.wait_for(waiting, 1))["lines"] == ["thinking"]
            elif event == "status":
                await rig.bridge.on_thread_status_changed({"threadId": THREAD_ID, "status": {"type": "active"}})
                assert (await asyncio.wait_for(waiting, 1))["status"] == "busy"
            else:
                await rig.bridge.on_turn_completed(completion(TURN_ID))
                assert (await asyncio.wait_for(waiting, 1))["ended"]["origin"] == TURN_ID

    run(body())


def test_feed_returns_completion_between_idle_reply_and_next_poll(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.on_turn_completed(answer("previous", "old"))
            target = {"target": THREAD_ID}
            await rig.bridge.dispatch("send", {**target, "text": "next"}, HUMAN)
            busy = await rig.bridge.dispatch("feed", target, HUMAN)
            poll = {**target, "after": busy["cursor"], "wait": 20}
            waiting = asyncio.create_task(rig.bridge.dispatch("feed", poll, HUMAN))
            await asyncio.sleep(0)
            await rig.bridge.on_thread_status_changed(for_thread(IDLE_STATUS))
            reply = await asyncio.wait_for(waiting, 1)
            assert reply["status"] == "idle" and reply["active_turn_id"] == TURN_ID
            assert reply["ended"]["origin"] == "previous"
            await rig.bridge.on_turn_completed(answer(TURN_ID, "new"))
            poll["after"] = reply["cursor"]
            done = await asyncio.wait_for(rig.bridge.dispatch("feed", poll, HUMAN), 1)
            assert done["ended"] == {"origin": TURN_ID, "status": "completed", "final": "new"}
            assert done["active_turn_id"] is None and not done["lines"] and not done["gap"]

    run(body())


@pytest.mark.parametrize("change", ["status", "active", "pending"])
@pytest.mark.parametrize("between", [True, False])
def test_feed_reports_state_changes_without_lines(short_tmp, change, between):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(review_by_parent=True, prompt="go")
            target = {"target": THREAD_ID}
            first = await rig.bridge.dispatch("feed", target, HUMAN)
            poll = {**target, "after": first["cursor"], "wait": 20}
            waiting = rig.bridge.dispatch("feed", poll, HUMAN)
            if not between:
                waiting = asyncio.create_task(waiting)
                await asyncio.sleep(0)
            if change == "pending":
                capture = load_fixture("user-reviewer-request-unanswered.jsonl")
                request = capture.server_requests("item/commandExecution/requestApproval")[0]
                await rig.bridge.on_server_request(request["id"], request["method"], for_thread(request["params"]))
            elif change == "active":
                started = for_thread(APPROVAL.notifications("turn/started")[0])
                started["turn"]["id"] = "next"
                await rig.bridge.on_turn_started(started)
            else:
                await rig.bridge.on_thread_status_changed(for_thread(IDLE_STATUS))
            reply = await asyncio.wait_for(waiting, 1)
            assert reply["pending"] == (1 if change == "pending" else 0)
            assert reply["active_turn_id"] == ("next" if change == "active" else TURN_ID)
            assert reply["status"] == ("idle" if change == "status" else "busy")
            assert not reply["lines"] and not reply["gap"]

    run(body())


@pytest.mark.parametrize("after", [False, True])
def test_feed_wait_times_out_with_no_change(short_tmp, after):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            args = {"target": THREAD_ID}
            if after:
                args["after"] = (await rig.bridge.dispatch("feed", args, HUMAN))["cursor"]
            clock = asyncio.get_running_loop().time
            start = clock()
            feed = await rig.bridge.dispatch("feed", {**args, "wait": 0.2}, HUMAN)
            assert 0.19 <= clock() - start < 1
            assert feed["lines"] == []

    run(body())


def test_feed_counts_unanswered_escalations(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(review_by_parent=True)
            capture = load_fixture("user-reviewer-request-unanswered.jsonl")
            request = capture.server_requests("item/commandExecution/requestApproval")[0]
            await rig.bridge.on_server_request(request["id"], request["method"], for_thread(request["params"]))
            resolved = {"threadId": THREAD_ID, "requestId": request["id"]}
            await rig.bridge.approvals.on_server_request_resolved(resolved)
            second = for_thread(request["params"])
            second["itemId"] = "another"
            await rig.bridge.on_server_request(request["id"] + 1, request["method"], second)
            assert len(rig.bridge.state.threads[THREAD_ID].pending) == 2
            feed = await rig.bridge.dispatch("feed", {"target": THREAD_ID}, HUMAN)
            assert feed["pending"] == 1
            await rig.bridge.approvals.on_server_request_resolved({**resolved, "requestId": request["id"] + 1})
            assert (await rig.bridge.dispatch("feed", {"target": THREAD_ID}, HUMAN))["pending"] == 0

    run(body())


def test_feed_on_a_stopped_thread_fails_like_wait(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            target = {"target": THREAD_ID}
            await rig.bridge.dispatch("stop", target, HUMAN)
            for verb in ("feed", "wait"):
                with pytest.raises(ipc.IpcError) as failure:
                    await rig.bridge.dispatch(verb, target, HUMAN)
                assert failure.value.kind == "stopped"

    run(body())


@pytest.mark.parametrize("resume", [False, True])
def test_delivery_cannot_revive_a_stopped_thread(short_tmp, resume):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            release = asyncio.Event()

            async def delayed(params):
                await release.wait()
                return start_turn_reply(TURN_ID)

            rig.fake.replies["turn/start"] = delayed
            target = {"target": THREAD_ID}
            sending = asyncio.create_task(rig.bridge.dispatch("send", {**target, "text": "go"}, HUMAN))
            await rig.fake.wait_request("turn/start")
            await rig.bridge.dispatch("stop", target, HUMAN)
            if resume:
                await rig.bridge.dispatch("resume", target, HUMAN)
            release.set()
            with pytest.raises(ipc.IpcError) as failure:
                await sending
            assert failure.value.kind == "stopped"
            assert THREAD_ID not in rig.bridge.state.turn_ends
            if resume:
                assert rig.bridge.state.threads[THREAD_ID].active_turn_id is None

    run(body())


@pytest.mark.parametrize("op", ["start", "start_claude", "name", "resume"])
def test_thread_ids_are_reserved_as_names(short_tmp, op):
    async def body():
        async with Rig(short_tmp) as rig:
            if op == "name":
                await rig.start_thread()
            if op == "resume":
                result = copy.deepcopy(RESTART.result(6))
                result["thread"]["name"] = OTHER_ID
                rig.fake.replies["thread/resume"] = {"result": result}
            with pytest.raises(ipc.IpcError, match="thread id"):
                if op == "start":
                    await rig.start_thread(name=OTHER_ID)
                elif op == "start_claude":
                    async def no_launch(spec, log):
                        pytest.fail("tried to launch a session under a thread id")

                    rig.bridge._launch_claude = no_launch
                    await rig.bridge.dispatch(op, {"name": OTHER_ID, "cwd": str(short_tmp)}, HUMAN)
                elif op == "name":
                    await rig.bridge.dispatch("name", {"target": THREAD_ID, "new": OTHER_ID}, HUMAN)
                else:
                    await rig.bridge.dispatch("resume", {"target": THREAD_ID}, HUMAN)

    run(body())


def test_stop_cannot_switch_to_a_different_thread_after_authorization(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            rig.fake.replies["thread/start"] = second_thread_reply()
            await rig.start_thread(name="child", caller=CODEX_ME)
            async with rig.bridge._reconcile_lock:
                stopping = asyncio.create_task(rig.bridge.dispatch("stop", {"target": "child"}, CODEX_ME))
                await asyncio.sleep(0)
                await rig.bridge.dispatch("name", {"target": OTHER_ID, "new": "renamed"}, HUMAN)
                await rig.bridge.dispatch("name", {"target": THREAD_ID, "new": "child"}, HUMAN)
            assert (await stopping)["thread_id"] == OTHER_ID
            assert set(rig.bridge.state.threads) == {THREAD_ID}

    run(body())


def test_concurrent_stops_do_not_fall_back_to_a_legacy_name(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            rig.fake.replies["thread/start"] = second_thread_reply()
            await rig.start_thread(name="child", caller=CODEX_ME)
            rig.bridge.state.threads[THREAD_ID].name = OTHER_ID
            async with rig.bridge._reconcile_lock:
                stops = [asyncio.create_task(rig.bridge.dispatch("stop", {"target": OTHER_ID}, CODEX_ME))
                         for _ in range(2)]
                await asyncio.sleep(0)
            first, second = await asyncio.gather(*stops, return_exceptions=True)
            assert first["thread_id"] == OTHER_ID
            assert isinstance(second, ipc.IpcError) and second.kind == "stopped"
            assert THREAD_ID in rig.bridge.state.threads
            with pytest.raises(ipc.IpcError, match="stopped"):
                await rig.bridge.dispatch("feed", {"target": OTHER_ID}, HUMAN)

    run(body())


def answer(turn_id, text):
    notice = completion(turn_id)
    for entry in notice["turn"]["items"]:
        if entry.get("phase") == "final_answer":
            entry["text"] = text
    return notice


@pytest.mark.parametrize("order", ["before_reply", "after_reply", "after_started"])
def test_overlapping_turns_keep_answers_and_waiters_separate(short_tmp, order):
    async def body():
        async with Rig(short_tmp) as rig:
            thread, original = await carried_turn(rig)
            first = answer("continued", "first")
            target = {"target": THREAD_ID}
            if order == "before_reply":
                await rig.bridge.on_turn_completed(first)
                assert rig.bridge.turn_end(thread)["origin"] == original
            rig.fake.replies["turn/start"] = start_turn_reply("next")
            sent = await rig.bridge.dispatch("send", {**target, "text": "next"}, HUMAN)
            assert sent["origin"] == "next"
            waiting = asyncio.create_task(rig.bridge.dispatch("wait", target, HUMAN))
            await asyncio.sleep(0)
            await rig.bridge.dispatch("send", {**target, "text": "later", "queue": True}, HUMAN)
            if order == "after_started":
                started = for_thread(APPROVAL.notifications("turn/started")[0])
                started["turn"]["id"] = "next"
                await rig.bridge.on_turn_started(started)
            if order != "before_reply":
                await rig.bridge.on_turn_completed(first)
            await asyncio.sleep(0)
            assert rig.bridge.turn_end(thread) == {"origin": original, "status": "completed", "final": "first"}
            assert thread.active_turn_id == "next" and thread.status == "busy"
            assert not waiting.done() and thread.queued == ["later"]
            rig.fake.replies["turn/start"] = start_turn_reply("later")
            await rig.bridge.on_turn_completed(answer("next", "second"))
            assert (await asyncio.wait_for(waiting, 1))["final"] == "second"
            assert rig.bridge.turn_end(thread) == {"origin": "next", "status": "completed", "final": "second"}
            await until(lambda: thread.active_turn_id == "later")

    run(body())


async def pause_recovery(rig, window, missing=False):
    reading, release = asyncio.Event(), asyncio.Event()
    rig.fake.replies["thread/turns/list"] = turns_list() if missing else turns_list(answer(TURN_ID, "first")["turn"])
    method = "thread/resume" if window == "resume" else "thread/turns/list"
    reply = rig.fake.replies[method]

    async def delayed(params):
        rig.fake.replies[method] = reply
        reading.set()
        await release.wait()
        return reply

    rig.fake.replies[method] = delayed
    await rig.fake.drop()
    await asyncio.wait_for(reading.wait(), 1)
    return release


@pytest.mark.parametrize("window", ["resume", "history"])
@pytest.mark.parametrize("missing", [False, True])
def test_fresh_delivery_during_recovery_has_its_own_origin(short_tmp, window, missing):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(prompt="first")
            announced = []

            async def announce(thread, final):
                announced.append(final)

            rig.bridge._announce_turn_end = announce

            rig.fake.replies["turn/start"] = start_turn_reply("next")
            waiting = asyncio.create_task(rig.bridge.dispatch("wait", {"target": THREAD_ID}, HUMAN))
            release = await pause_recovery(rig, window, missing)
            sent = await rig.bridge.dispatch("send", {"target": THREAD_ID, "text": "next"}, HUMAN)
            release.set()
            assert sent["turn_id"] == sent["origin"] == "next"
            thread = rig.bridge.state.threads[THREAD_ID]
            result = await asyncio.wait_for(waiting, 1)
            if missing:
                assert result["status"] == "failed" and TURN_ID in result["final"]
                assert rig.bridge.turn_end(thread) is None
            else:
                assert result["final"] == thread.final == "first"
                assert rig.bridge.turn_end(thread)["origin"] == TURN_ID
            assert thread.active_turn_id == "next" and thread.status == "busy"
            await rig.bridge.on_turn_completed(answer("next", "second"))
            if not missing:
                await rig.bridge.on_turn_completed(answer(TURN_ID, "first"))
                await asyncio.sleep(0)
                assert announced == ["first", "second"]
            assert rig.bridge.turn_end(thread) == {"origin": "next", "status": "completed", "final": "second"}

    run(body())


@pytest.mark.parametrize("history", [[], [{**COMPLETED_TURN, "id": "unrelated"}], [{**TURN_STARTED["turn"], "id": "unrelated"}]])
def test_missing_turn_in_recovery_is_lost(short_tmp, history):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.on_turn_completed(answer("previous", "old"))
            await rig.bridge.dispatch("send", {"target": THREAD_ID, "text": "go"}, HUMAN)
            rig.fake.replies["thread/turns/list"] = turns_list(*history)
            await rig.bridge._subscribe(rig.bridge.daemon, rig.bridge.state.threads[THREAD_ID], cold=False)
            feed = await rig.bridge.dispatch("feed", {"target": THREAD_ID}, HUMAN)
            assert feed["active_turn_id"] is None and feed["status"] == "idle"
            assert feed["ended"] is None
            waited = await rig.bridge.dispatch("wait", {"target": THREAD_ID}, HUMAN)
            assert waited["status"] == "failed" and TURN_ID in waited["final"]

    run(body())


def test_recovery_failure_cannot_undo_live_completion(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(prompt="go")

            async def failed_history(params):
                await rig.bridge.on_turn_completed(answer(TURN_ID, "live"))
                return {"error": NO_ROLLOUT}

            rig.fake.replies["thread/turns/list"] = failed_history
            thread = rig.bridge.state.threads[THREAD_ID]
            await rig.bridge._subscribe(rig.bridge.daemon, thread, cold=False)
            assert thread.status == "idle" and thread.active_turn_id is None
            result = await rig.bridge.dispatch("wait", {"target": THREAD_ID, "timeout": 0.1}, HUMAN)
            assert result["final"] == "live"

    run(body())


@pytest.mark.parametrize("queued", [False, True])
def test_idle_with_active_turn_holds_wait_and_queue(short_tmp, queued):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            await rig.bridge.on_turn_completed(answer("old", "old answer"))
            target = {"target": THREAD_ID}
            await rig.bridge.dispatch("send", {**target, "text": "new"}, HUMAN)
            if queued:
                await rig.bridge.dispatch("send", {**target, "text": "after", "queue": True}, HUMAN)
            await rig.bridge.on_thread_status_changed(for_thread(IDLE_STATUS))
            thread = rig.bridge.state.threads[THREAD_ID]
            assert thread.status == "idle"
            waiting = asyncio.create_task(rig.bridge.dispatch("wait", target, HUMAN))
            await asyncio.sleep(0)
            if queued:
                await rig.bridge._deliver_queued(thread)
                assert thread.queued == ["after"]
            assert not waiting.done()
            await rig.bridge.on_turn_completed(answer(TURN_ID, "new answer"))
            assert (await waiting)["final"] == "new answer"

    run(body())


def test_fast_carry_on_does_not_disable_the_next_recovery(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(prompt="first")
            thread = rig.bridge.state.threads[THREAD_ID]

            async def fast(params):
                await rig.bridge.on_turn_completed(answer("continued", "first answer"))
                return start_turn_reply("continued")

            rig.fake.replies["turn/start"] = fast
            rig.fake.replies["thread/turns/list"] = restarted_mid_turn()
            await rig.fake.drop()
            await until(lambda: thread.final == "first answer" and not rig.bridge._reconcile_lock.locked())
            assert rig.bridge.turn_end(thread)["origin"] == TURN_ID
            rig.fake.replies["turn/start"] = [start_turn_reply("next"), start_turn_reply("again")]
            await rig.bridge.dispatch("send", {"target": THREAD_ID, "text": "second"}, HUMAN)
            cut = restarted_mid_turn()
            cut["result"]["data"][0]["id"] = "next"
            rig.fake.replies["thread/turns/list"] = cut
            await rig.fake.drop()
            await until(lambda: thread.active_turn_id != "next")
            assert thread.active_turn_id == "again"

    run(body())


@pytest.mark.parametrize("third", [False, True])
def test_older_completion_cannot_replace_the_newer_answer(short_tmp, third):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread(prompt="first")
            thread = rig.bridge.state.threads[THREAD_ID]
            waiting = asyncio.create_task(rig.bridge.dispatch("wait", {"target": THREAD_ID}, HUMAN))
            release = await pause_recovery(rig, "history")
            rig.fake.replies["turn/start"] = [start_turn_reply("next"), start_turn_reply("third")]
            await rig.bridge.dispatch("send", {"target": THREAD_ID, "text": "next"}, HUMAN)
            await rig.bridge.on_turn_completed(answer("next", "second"))
            if third:
                await rig.bridge.dispatch("send", {"target": THREAD_ID, "text": "third"}, HUMAN)
            release.set()
            assert (await asyncio.wait_for(waiting, 1))["final"] == "first"
            assert thread.active_turn_id == ("third" if third else None)
            assert rig.bridge.turn_end(thread) == {"origin": "next", "status": "completed", "final": "second"}

    run(body())


def test_carried_origin_survives_bridge_restart_and_steer(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            _, origin = await carried_turn(rig)
        rig.fake = FakeDaemon(rig.daemon_sock)
        rig.fake.replies.update(default_replies())
        rig.fake.replies["thread/turns/list"] = turns_list({**TURN_STARTED["turn"], "id": "continued"})
        rig.fake.replies["turn/steer"] = {"result": {"turnId": "continued"}}
        rig.bridge = rig.make_bridge()
        async with rig:
            sent = await rig.bridge.dispatch("send", {"target": THREAD_ID, "text": "also this"}, HUMAN)
            assert sent["kind"] == "steered" and sent["origin"] == origin
            await rig.bridge.on_turn_completed(answer("continued", "result"))
            reloaded = rig.make_bridge()
            assert reloaded.turn_end(reloaded.state.threads[THREAD_ID]) == {
                "origin": origin, "status": "completed", "final": "result",
            }

    run(body())


@pytest.mark.parametrize("event", ["line", "stop"])
def test_two_feed_callers_wake_together(short_tmp, event):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            cursor = (await rig.bridge.dispatch("feed", {"target": THREAD_ID}, HUMAN))["cursor"]
            args = {"target": THREAD_ID, "after": cursor, "wait": 5}
            polls = [asyncio.create_task(rig.bridge.dispatch("feed", args, HUMAN)) for _ in range(2)]
            await asyncio.sleep(0)
            if event == "line":
                await rig.bridge.on_item_started(for_thread(REASONING_STARTED))
            else:
                await rig.bridge.dispatch("stop", {"target": THREAD_ID}, HUMAN)
            replies = await asyncio.wait_for(asyncio.gather(*polls, return_exceptions=True), 1)
            for reply in replies:
                if event == "line":
                    assert reply["lines"] == ["thinking"]
                else:
                    assert isinstance(reply, ipc.IpcError) and reply.kind == "stopped"

    run(body())
