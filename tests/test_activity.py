import pytest

from antiphon.activity import Log, line
from fake_daemon import load_fixture
from test_bridge import HUMAN, THREAD_ID, Rig, run

APPROVED = load_fixture("auto-review-approved.jsonl")
SHAPES = load_fixture("item-shapes.jsonl")
SUMMARY = load_fixture("reasoning-summary.jsonl")
SUB = load_fixture("sub-agent.jsonl")
COMMENT = "I’ll create the requested file at that exact path, requesting permission if the sandbox requires it."


def item(capture, method, kind, index=0):
    return [p["item"] for p in capture.notifications(method) if p["item"]["type"] == kind][index]


@pytest.mark.parametrize("capture,kind,index,started,completed", [
    (APPROVED, "userMessage", 0, None, None),
    (APPROVED, "agentMessage", 0, None, COMMENT),
    (APPROVED, "agentMessage", 1, None, None),
    (APPROVED, "commandExecution", 0, "$ touch", None),
    (SHAPES, "commandExecution", 0, "read probe-shapes.txt", None),
    (SHAPES, "commandExecution", 1, "list objects", None),
    (SHAPES, "commandExecution", 2, "search blue in probe-shapes.txt", None),
    (SHAPES, "commandExecution", 3, "$ printf", None),
    (SHAPES, "fileChange", 0, "edit probe-shapes.txt", None),
    (SHAPES, "mcpToolCall", 0, "tool exa.web_search_exa", None),
    (SHAPES, "webSearch", 0, None, "search site:developers.openai.com/codex/config-reference model_reasoning_summary"),
    (SUMMARY, "reasoning", 0, "thinking", "**Calculating cyclic independent sets on C18**"),
    (SUB, "collabAgentToolCall", 0, "sub-agent wait", None),
    (SUB, "subAgentActivity", 0, None, None),
])
def test_line_per_item(capture, kind, index, started, completed):
    assert line("item/started", item(capture, "item/started", kind, index)) == started
    assert line("item/completed", item(capture, "item/completed", kind, index)) == completed


# The command action schema allows null or omitted list paths and search fields.
@pytest.mark.parametrize("index,fields,cwd,expected", [
    (1, {"path": None}, "/work/repo/", "list repo"),
    (1, {"path": None}, None, "list"),
    (1, {}, "/", "list /"),
    (2, {"query": "blue", "path": None}, "/work/repo", "search blue"),
    (2, {"query": None, "path": "src"}, "/work/repo", "search in src"),
    (2, {"query": None, "path": None}, "/work/repo", "search"),
    (2, {}, "/work/repo", "search"),
])
def test_command_omits_unknown_action_details(index, fields, cwd, expected):
    command = item(SHAPES, "item/started", "commandExecution", index)
    action = dict(command["commandActions"][0])
    action.pop("path")
    action.pop("query", None)
    action.update(fields)
    assert line("item/started", dict(command, cwd=cwd, commandActions=[action])) == expected


def test_reasoning_content_is_never_shown():
    reasoning = dict(item(SUMMARY, "item/completed", "reasoning"), summary=[], content=["private"])
    assert line("item/started", reasoning) == "thinking"
    assert line("item/completed", reasoning) is None


def test_unknown_type_shows_its_name():
    unknown = {"type": "future", "text": "private"}
    assert line("item/started", unknown) == "future"
    assert line("item/completed", unknown) is None


def test_control_characters_become_spaces():
    comment = dict(item(APPROVED, "item/completed", "agentMessage"), text="a\x1b[2J\nb\x9b")
    assert line("item/completed", comment) == "a [2J b "


def test_lines_are_cut():
    comment = dict(item(APPROVED, "item/completed", "agentMessage"), text="a" * 2001)
    assert line("item/completed", comment) == "a" * 2000
    assert line("item/started", {"type": "x" * 301}) == "x" * 300


def test_command_shows_only_executable_and_exit():
    command = dict(item(APPROVED, "item/completed", "commandExecution"), exitCode=1)
    command["commandActions"] = [dict(command["commandActions"][0], command='/bin/zsh -c "/opt/bin/check secret"')]
    assert line("item/started", command) == "$ check"
    assert line("item/completed", command) == "✗ exit 1"


def test_after_returns_only_newer_lines():
    log = Log()
    log.add("a", "first")
    lines, cursor, gap = log.after("a", None)
    assert lines == ["first"] and not gap
    log.add("b", "other")
    log.add("a", "second")
    lines, cursor, gap = log.after("a", cursor)
    assert lines == ["second"] and not gap
    assert log.after("a", cursor) == ([], cursor, False)


def test_overflow_sets_gap():
    log = Log()
    _, cursor, _ = log.after("a", None)
    for i in range(201):
        log.add("a", str(i))
    lines, _, gap = log.after("a", cursor)
    assert gap and lines == [str(i) for i in range(1, 201)]


def test_cursor_of_another_process_sets_gap():
    _, cursor, _ = Log().after("a", None)
    log = Log()
    log.add("a", "new")
    lines, _, gap = log.after("a", cursor)
    assert gap and lines == ["new"]


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("command,expected", [
    ("TOKEN=sentinel curl example", "$"),
    ("TOKEN=/tmp/sentinel curl example", "$"),
    ("echo>sentinel", "$ echo"),
    ("cat<<<'sentinel'", "$ cat"),
    ("printf;TOKEN=sentinel curl", "$ printf"),
    ("<sentinel cat", "$"),
    ("$(cat sentinel)", "$"),
])
def test_command_word_never_displays_shell_data(command, expected, wrapped):
    captured = item(APPROVED, "item/started", "commandExecution")
    if wrapped:
        command = f'/bin/bash -lc "{command}"'
    action = dict(captured["commandActions"][0], command=command)
    display = line("item/started", dict(captured, commandActions=[action]))
    assert "sentinel" not in display
    assert display == expected


@pytest.mark.parametrize("fixture", ["decline.jsonl", "auto-review-denied.jsonl"])
def test_declined_command_has_no_exit_code(fixture):
    command = item(load_fixture(fixture), "item/completed", "commandExecution")
    assert line("item/completed", command) == "✗ declined"
    assert line("item/completed", dict(command, status="failed")) == "✗ failed"
    # The schema also permits omitting exitCode entirely.
    without_code = dict(command)
    del without_code["exitCode"]
    assert line("item/completed", without_code) == "✗ declined"


def test_old_cursor_is_a_gap_after_stop_and_resume(short_tmp):
    async def body():
        async with Rig(short_tmp) as rig:
            await rig.start_thread()
            log = rig.bridge.activity
            log.add(THREAD_ID, "old")
            _, cursor, _ = log.after(THREAD_ID, None)
            await rig.bridge.dispatch("stop", {"target": THREAD_ID}, HUMAN)
            assert log.after(THREAD_ID, None)[0] == []
            await rig.bridge.dispatch("resume", {"target": THREAD_ID}, HUMAN)
            log.add(THREAD_ID, "new")
            lines, _, gap = log.after(THREAD_ID, cursor)
            assert gap and lines == ["new"]

    run(body())
