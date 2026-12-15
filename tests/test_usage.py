"""Codex usage counted from session files, and the `usage` verb over it."""
import json
import shutil
from pathlib import Path

import pytest

from antiphon import cli
from antiphon.codex import usage

SESSIONS = Path(__file__).parent / "fixtures" / "sessions"
RATE_LIMITS = Path(__file__).parent / "fixtures" / "rate-limits.jsonl"

REVIEWED, INTERRUPTED, OLDER = (f"00000000-0000-7000-8000-{n:012d}" for n in (1, 8, 39))
DAY = usage._epoch("2026-12-15T00:00:00Z")
EVER = (0.0, 2e10)


def read(*names):
    return [usage.read_session(SESSIONS / f"{name}.jsonl") for name in names]


def by(key):
    return lambda session, at, model: {"thread": session.root, "kind": session.kind, "model": model}[key]


def test_a_thread_is_counted_with_its_reviewer():
    rows, total = usage.tally(read("reviewed", "reviewer"), by("thread"), *EVER, [])
    assert list(rows) == [REVIEWED]
    assert rows[REVIEWED].tokens == {"input": 12624 + 12772 + 6768, "cached": 9088 + 12621 + 5888,
                                     "output": 91 + 14 + 125, "reasoning": 64}
    assert total.tokens == rows[REVIEWED].tokens
    # The reviewer worked inside the thread's turn, so it adds neither a turn nor time.
    assert rows[REVIEWED].turns == 1
    assert rows[REVIEWED].seconds == pytest.approx(8.756)


def test_the_dollar_figure_prices_cached_input_separately_and_names_what_it_leaves_out():
    rows, _ = usage.tally(read("reviewed", "reviewer"), by("model"), *EVER, [])
    uncached, cached, output = 12624 + 12772 - 9088 - 12621, 9088 + 12621, 91 + 14
    assert rows["gpt-6-luna"].dollars == pytest.approx((uncached * 0.10 + cached * 0.01 + output * 0.50) / 1e6)
    assert rows["gpt-6-luna"].unpriced == set()
    assert rows["codex-auto-review"].unpriced == {"codex-auto-review"}


def test_a_sub_agent_counts_under_its_parent_without_the_turns_copied_from_it():
    rows, _ = usage.tally(read("older", "older-subagent"), by("thread"), *EVER, [])
    assert list(rows) == [OLDER]
    assert rows[OLDER].turns == 1
    kinds, _ = usage.tally(read("older", "older-subagent"), by("kind"), *EVER, [])
    assert kinds["sub-agent"].tokens["input"] == 19637 + 24901 + 27433


def test_a_record_that_names_no_model_takes_its_turns():
    rows, _ = usage.tally(read("older"), by("model"), *EVER, [])
    assert list(rows) == ["gpt-6.1-sol"]


def test_interrupted_and_killed_turns_count_until_their_last_record(tmp_path):
    rows, _ = usage.tally(read("interrupted"), by("thread"), *EVER, [])
    assert rows[INTERRUPTED].turns == 3
    assert rows[INTERRUPTED].seconds == pytest.approx(3.828 + 43.706 + 12.319)
    killed = tmp_path / "killed.jsonl"
    lines = (SESSIONS / "reviewed.jsonl").read_text().splitlines()
    killed.write_text("\n".join(lines[:4]) + '\n{"timestamp": "2026-12-15T11:14:31.074Z", "type": "token_usage_re')
    rows, _ = usage.tally([usage.read_session(killed)], by("thread"), *EVER, [])
    assert rows[REVIEWED].turns == 1
    assert rows[REVIEWED].seconds == pytest.approx(3.228)


def test_only_calls_in_the_range_count():
    rows, total = usage.tally(read("reviewed", "older"), by("thread"), DAY, DAY + 86400, [])
    assert list(rows) == [REVIEWED]
    assert total.turns == 1


def test_a_rows_share_of_a_window_is_its_part_of_the_windows_cost():
    limits = json.loads(RATE_LIMITS.read_text().splitlines()[1])["result"]["rateLimits"]
    limits["primary"]["usedPercent"] = 40
    plan = usage.windows(limits)
    assert [w.name for w in plan] == ["30d"]
    rows, total = usage.tally(read("reviewed", "interrupted", "older"), by("thread"), *EVER, plan)
    parts = {name: usage.shares(row, plan, total.in_window) for name, row in rows.items()}
    assert parts[REVIEWED]["30d"] + parts[INTERRUPTED]["30d"] == pytest.approx(40)
    assert parts[OLDER]["30d"] == 0  # spent before the window opened
    assert usage.windows(None) == []


class Client:
    def __init__(self, home, codex_home):
        self.home = home
        limits = json.loads(RATE_LIMITS.read_text().splitlines()[1])["result"]["rateLimits"]
        self.reply = {"codex_home": str(codex_home), "limits": limits, "plan": "plus plan; 1% of the 30-day window used"}

    def call(self, op, args=None, timeout=30):
        assert op == "usage"
        return self.reply


@pytest.fixture
def client(tmp_path):
    day = tmp_path / "codex" / "sessions" / "2026" / "12" / "15"
    day.mkdir(parents=True)
    for path in SESSIONS.glob("*.jsonl"):
        shutil.copy(path, day / path.name)
    shutil.copy(SESSIONS.parent / "session-index.jsonl", tmp_path / "codex" / "session_index.jsonl")
    (tmp_path / "spawners.jsonl").write_text(
        json.dumps({"t": DAY, "thread_id": REVIEWED, "spawner": "s-1", "name": "planner"}) + "\n")
    return Client(tmp_path, tmp_path / "codex")


def run(client, *argv):
    return cli.verb_usage(cli.build_parser().parse_args(["usage", *argv]), client)


def rows_of(capsys):
    return {row["name"]: row for row in json.loads(capsys.readouterr().out)["rows"]}


ALL = ("--since", "2026-10-01", "--json")


def test_usage_lists_threads_by_name_with_who_started_them(client, capsys):
    assert run(client, *ALL) == 0
    rows = rows_of(capsys)
    assert set(rows) == {"reviewed", "older", INTERRUPTED}
    assert rows["reviewed"]["spawner"] == "planner"
    assert rows["older"]["spawner"] is None
    assert rows["reviewed"]["thread_id"] == REVIEWED


@pytest.mark.parametrize("target", ["reviewed", REVIEWED, "planner", "s-1"])
def test_usage_of_one_thread_or_one_spawner_covers_its_whole_history(client, capsys, target):
    assert run(client, target, "--json") == 0
    assert set(rows_of(capsys)) == {"reviewed"}


def resumed(client, at: str) -> None:
    with (client.home / "spawners.jsonl").open("a") as f:
        f.write(json.dumps({"t": usage._epoch(at), "thread_id": INTERRUPTED, "spawner": "s-2", "name": "checker"}) + "\n")


def test_use_from_before_a_thread_was_resumed_is_not_the_resumers(client, capsys):
    resumed(client, "2026-12-15T11:08:49Z")  # before the last of the thread's three turns
    assert run(client, *ALL, "--by", "spawner") == 0
    rows = rows_of(capsys)
    assert (rows["checker"]["turns"], rows["checker"]["input"]) == (1, 13836)
    assert run(client, "checker", "--json") == 0
    [row] = rows_of(capsys).values()
    assert (row["turns"], row["input"]) == (1, 13836)


def test_a_codex_threads_use_comes_with_that_of_the_threads_it_started(client, capsys):
    with (client.home / "spawners.jsonl").open("a") as f:
        f.write(json.dumps({"t": DAY, "thread_id": INTERRUPTED, "spawner": REVIEWED, "name": "reviewed"}) + "\n")
    assert run(client, "reviewed", "--json") == 0
    assert set(rows_of(capsys)) == {"reviewed", INTERRUPTED}


def test_an_id_prefix_that_fits_several_threads_is_refused(client, capsys):
    assert run(client, "0000") == 2
    assert "matches 3 threads" in capsys.readouterr().err


def test_the_last_spawner_before_a_call_is_the_one_it_worked_for(client, capsys):
    resumed(client, "2026-12-15T11:00:00Z")
    with (client.home / "spawners.jsonl").open("a") as f:
        f.write(json.dumps({"t": usage._epoch("2026-12-15T11:01:00Z"), "thread_id": INTERRUPTED, "spawner": "s-3", "name": "third"}) + "\n")
    assert run(client, *ALL, "--by", "spawner") == 0
    assert set(rows_of(capsys)) == {"planner", "third", "(not recorded)"}


def test_a_spawner_is_found_by_any_name_it_had(client, capsys):
    with (client.home / "spawners.jsonl").open("a") as f:
        f.write(json.dumps({"t": DAY, "thread_id": OLDER, "spawner": "s-1", "name": "renamed"}) + "\n")
        f.write(json.dumps({"t": DAY, "thread_id": INTERRUPTED, "spawner": "s-1", "name": "renamed"}) + "\n")
    assert run(client, "planner", "--json") == 0
    assert set(rows_of(capsys)) == {"reviewed", INTERRUPTED}


def test_archived_threads_count(client, capsys):
    archive = client.home / "codex" / "archived_sessions"
    archive.mkdir()
    (client.home / "codex" / "sessions" / "2026" / "12" / "15" / "reviewed.jsonl").rename(archive / "reviewed.jsonl")
    assert run(client, *ALL) == 0
    assert "reviewed" in rows_of(capsys)


def test_usage_of_an_unknown_target_says_so(client, capsys):
    assert run(client, "nobody") == 2
    assert "nobody" in capsys.readouterr().err


def test_usage_groups_by_spawner(client, capsys):
    assert run(client, *ALL, "--by", "spawner") == 0
    assert set(rows_of(capsys)) == {"planner", "(not recorded)"}


def test_the_table_shows_the_plan_the_total_and_what_is_unpriced(client, capsys):
    assert run(client, "--since", "2026-10-01") == 0
    out = capsys.readouterr().out
    assert out.startswith("plus plan; 1% of the 30-day window used\n")
    assert "total" in out
    assert "codex-auto-review" in out


def test_usage_says_when_finished_sessions_recorded_no_tokens(client, capsys):
    bare = client.home / "codex" / "sessions" / "2026" / "12" / "15" / "bare.jsonl"
    lines = (SESSIONS / "reviewed.jsonl").read_text().splitlines()
    bare.write_text("\n".join(line for line in lines if "token_usage_record" not in line) + "\n")
    assert run(client, "--since", "2026-10-01") == 0
    assert "1 session finished a turn without recording its tokens" in capsys.readouterr().out


def test_until_includes_its_day(client, capsys):
    last = usage.day(usage._epoch("2026-10-04T17:56:54Z"))  # in this machine's time zone
    assert run(client, *ALL, "--until", last) == 0
    assert set(rows_of(capsys)) == {"older"}
    # Without --since, the days counted back are the ones before --until.
    assert run(client, "--until", last, "--json") == 0
    assert set(rows_of(capsys)) == {"older"}
    assert run(client, "--since", "2026-12-01", "--until", last) == 2


def test_an_empty_range_says_there_was_nothing(client, capsys):
    assert run(client, "--since", "2026-11-01", "--until", "2026-11-02") == 0
    assert "no Codex use recorded" in capsys.readouterr().out
