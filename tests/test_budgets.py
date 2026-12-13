import dataclasses
import json

import pytest
from test_crew import ADMIN, Direct, end_processes, make_swarm, start
from test_shared_work import work

from f9_ai.agents.agent import WRAP_UP
from f9_ai.agents.claude import UsageLimit
from f9_ai.agents.model import Reply, ToolCall
from f9_ai.swarm import member
from f9_ai.swarm.member import run_cap
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.quota import LIMIT_EXIT, told


@pytest.fixture
def crew(config_file, tmp_path, monkeypatch):
    """Return a hub whose Admin starts agents on a local model and on Claude, each with 1000 tokens a task."""
    models = {"admin": {"model": "claude"}, "models": [{"model": "m", "agents": 2}, "claude"]}
    hub = make_swarm(config_file, tmp_path, monkeypatch, models, swarm={"agent_tokens": 1000})
    yield hub
    hub.board.close()


def turn(prompt, name, **arguments):
    """Return a reply that calls tool `name`, after reading a prompt of `prompt` tokens, none of them cached."""
    return Reply(
        tool_calls=[ToolCall(f"c-{name}", name, json.dumps(arguments))], prompt_tokens=prompt, completion_tokens=100
    )


def test_a_task_pays_for_what_it_reads_not_for_a_cache_another_task_evicted(crew, monkeypatch):
    task = start(crew, "Find the NaN")
    # Each turn the server reads the whole transcript again: its slot served another task in between.
    work(
        crew, monkeypatch, task,
        turn(20_000, "post", type="finding", title="log(0) in the loss"),
        turn(21_000, "post", type="finding", title="p underflows"),
        turn(22_000, "report", outcome="done", title="Clamp p", body="Done."),
    )  # fmt: skip
    found = crew.board.get_task(task)
    # 20,000 read at first, then 900 new each turn, and 100 written per turn: not the 63,000 read in all.
    assert 22_000 <= found["tokens"] < 23_000
    run = json.loads((crew.directory / "runs" / f"{found['run']}.json").read_text())
    assert run["prompt_tokens"] >= 63_000 and run["work_tokens"] == found["tokens"]


def test_the_agent_hears_the_budget_the_hub_holds_it_to_the_configs_but_what_its_admin_changed(crew, monkeypatch):
    task = start(crew, "Find the NaN")
    crew.crew.schedule()
    agent = crew.board.get_task(task)["assignee"]
    told = Direct(crew, Actor(agent, "agent")).get(f"/api/tasks/{task}")["budget"]
    assert told == crew.crew.budget(agent) == {"turns": 60, "tokens": 1000, "minutes": 45.0, "mode": "full"}
    answer = Direct(crew, ADMIN).post(
        "/api/start", {"name": "long-reader", "title": "Read it all", "task": "Read it all.", "model": "m",
                       "turns": 200, "tokens": 5000, "minutes": 90}
    )  # fmt: skip
    assert (answer["turns"], answer["tokens"], answer["minutes"]) == (200, 5000, 90.0)
    end_processes()
    crew.crew.schedule()
    assert Direct(crew, ADMIN).get(f"/api/tasks/{answer['task']}")["budget"]["tokens"] == 5000
    work(crew, monkeypatch, answer["task"], turn(100, "report", outcome="done", title="Read", body="All of it."))
    run = json.loads((crew.directory / "runs" / f"{crew.board.get_task(answer['task'])['run']}.json").read_text())
    assert "Your budget for this task: 5000 tokens and 90 minutes" in run["messages"][0]["content"]


def test_the_heartbeats_meter_the_requests_and_the_tool_calls_of_a_task(crew):
    task = start(crew, "Find the NaN")
    crew.crew.schedule()
    agent = Actor(crew.board.get_task(task)["assignee"], "agent")
    beat = {"task": task, "attempt": 1, "turns": 2, "prompt_tokens": 100, "completion_tokens": 10,
            "tools": {"mcp__swarm__post": 1, "Read": 2, "mcp__atlas__aos_search": 1}}  # fmt: skip
    crew.crew.heartbeat(agent, beat)
    crew.crew.heartbeat(agent, beat)  # the same again: nothing more
    tools = {"mcp__swarm__post": 1, "Read": 5, "Bash": 1, "mcp__atlas__aos_search": 1, "Mcp__atlas__aos_search": 2,
             "mcp__f9-ai__post": 2, "x": -3, "y": True}  # fmt: skip
    crew.crew.heartbeat(agent, {**beat, "prompt_tokens": 150, "turns": 3, "tools": tools})
    used = crew.board._all("SELECT input_tokens, output_tokens, requests FROM usage ORDER BY id")
    assert used == [
        {"input_tokens": 100, "output_tokens": 10, "requests": 2},
        {"input_tokens": 50, "output_tokens": 0, "requests": 1},
    ]
    calls = crew.board._all("SELECT tool, SUM(calls) AS n, via FROM tools GROUP BY tool ORDER BY tool")
    assert calls == [
        {"tool": "aos_search", "n": 3, "via": "board"}, {"tool": "bash", "n": 1, "via": "board"},
        {"tool": "post", "n": 3, "via": "board"}, {"tool": "read_file", "n": 5, "via": "board"},
    ]  # fmt: skip  # every server's tools by their own names, as the other agents call them, by any name of the server
    # and as a model may write it; Claude Code's own by the swarm agent's that does the same; no count but a whole one


def test_an_agent_hears_when_its_budget_runs_low(crew):
    task = start(crew, "Find the NaN")
    crew.crew.schedule()
    agent = Actor(crew.board.get_task(task)["assignee"], "agent")
    tokens = crew.crew.budget(agent.name)["tokens"]
    beat = {"task": task, "attempt": 1, "turns": 3}
    news = crew.crew.heartbeat(agent, {**beat, "work_tokens": int(tokens * 0.5)})["messages"]
    assert not any("You have used" in line for line in news)
    news = crew.crew.heartbeat(agent, {**beat, "work_tokens": int(tokens * 0.85)})["messages"]
    assert any(line.startswith(f"[hub] You have used {int(tokens * 0.85)} of your {tokens} tokens") for line in news)
    news = crew.crew.heartbeat(agent, {**beat, "work_tokens": int(tokens * 0.9)})["messages"]
    assert not any("You have used" in line for line in news)  # once
    stop = crew.crew.heartbeat(agent, {**beat, "work_tokens": tokens})["stop"]
    assert stop == f"Your budget of {tokens} tokens for this task is spent."


def test_a_task_stopped_at_its_budget_goes_on_without_a_blocker_for_the_admin(crew):
    task = start(crew, "Find the NaN")
    crew.crew.schedule()
    agent = Actor(crew.board.get_task(task)["assignee"], "agent")
    data = {"task": task, "outcome": "blocked", "title": "Read the loader", "body": "Half done.", "stopped": True}
    answer = crew.crew.report(agent, data, crew.post)
    post = crew.board.get_post(answer["post"])
    assert (post["type"], post["title"]) == ("finding", "Unfinished, its next run goes on: Read the loader")
    assert crew.board.get_task(task)["status"] == "assigned"
    assert crew.board.inbox() == []
    # A blocker the agent reports itself still comes to the Admin.
    end_processes()
    crew.crew.schedule()
    blocked = {**data, "stopped": False, "title": "No data", "body": "The data is gone."}
    answer = crew.crew.report(agent, blocked, crew.post)
    assert crew.board.get_post(answer["post"])["type"] == "blocker"
    assert [item["kind"] for item in crew.board.inbox()] == ["blocker"]


def test_a_blocker_reported_once_told_to_wrap_up_is_a_stop_at_the_budget(crew):
    task = start(crew, "Find the NaN")
    for left in ({"turns": crew.crew.spec_of("find-the-nan").max_turns - WRAP_UP}, {"tokens": 800}):  # of 1000
        end_processes()
        crew.crew.schedule()
        agent = Actor(crew.board.get_task(task)["assignee"], "agent")
        crew.board.update_task(task, **{"turns": 0, "tokens": 0, **left})  # its last heartbeat said to wrap up
        data = {"task": task, "outcome": "blocked", "title": "Blocked at the turn limit", "body": "Half done."}
        post = crew.board.get_post(crew.crew.report(agent, data, crew.post)["post"])
        assert (post["type"], post["title"]) == (
            "finding",
            "Unfinished, its next run goes on: Blocked at the turn limit",
        )
        assert crew.board.get_task(task)["status"] == "assigned"
    assert crew.board.inbox() == []


def test_a_claude_session_has_no_dollar_cap_unless_its_swarm_or_the_config_sets_one(crew):
    assert crew.config.claude.run_usd == 0
    assert run_cap(crew.config, budget=0.0, spent=7.0) == 0  # none: the hub stops a task at its budget of tokens
    assert run_cap(crew.config, budget=50.0, spent=48.0) == 2.0  # what the swarm has left of its cap
    assert run_cap(crew.config, budget=50.0, spent=60.0) == 0.01  # a cent at least: the hub stops the swarm
    capped = dataclasses.replace(crew.config, claude=dataclasses.replace(crew.config.claude, run_usd=0.5))
    assert run_cap(capped, budget=0.0, spent=7.0) == 0.5  # claude.run_usd, when that is set
    assert run_cap(capped, budget=50.0, spent=49.8) == 0.2  # and never more than the swarm has left


def test_a_claude_session_stopped_at_its_dollars_is_metered_and_goes_on(crew, monkeypatch):
    task = start(crew, "Find the NaN", model="claude", name="claudia")
    crew.crew.schedule()
    caps = []

    def session(
        config, model, effort, directory, client, task, run, store, beat, prompt, branch=None, scratch=None, atlas=None
    ):
        caps.append(config.claude.run_usd)
        run.cost_usd = 1.0  # what Claude Code counted, in its result
        raise RuntimeError("Claude Code ended with error_max_budget_usd: the budget is spent")

    monkeypatch.setattr(member, "claude_session", session)
    client = Direct(crew, Actor("claudia", "agent"))
    assert member.work(crew.config, crew.directory, client, task, "claude") == 0
    found = crew.board.get_task(task)
    assert crew.board.spend()["usd"] == pytest.approx(1.0)  # metered at what Claude Code counted
    assert found["status"] == "assigned"  # for its next run
    assert crew.board.get_post(found["result"])["title"].startswith("Unfinished, its next run goes on: Stopped")
    assert caps == [float(crew.board.get("budget_usd"))]  # what the swarm has left of its cap, not a price of tokens


def test_a_claude_session_at_its_logins_usage_limit_reports_nothing_and_tells_its_runner(crew, monkeypatch, tmp_path):
    task = start(crew, "Find the NaN", model="claude", name="claudia")
    crew.crew.schedule()

    def session(
        config, model, effort, directory, client, task, run, store, beat, prompt, branch=None, scratch=None, atlas=None
    ):
        run.cost_usd, run.extra_usd = 0.2, 0.05  # of it, extra usage once the subscription was spent
        raise UsageLimit("The session may pay no more.", "five_hour", 1800000000.0, extra=True)

    monkeypatch.setattr(member, "claude_session", session)
    monkeypatch.setenv("TMPDIR", str(tmp_path))  # the scratch its runner gives it
    client = Direct(crew, Actor("claudia", "agent"))
    assert member.work(crew.config, crew.directory, client, task, "claude") == LIMIT_EXIT
    assert not crew.board.get_task(task)["result"]  # no report: its task waits for its next run, as its process ends
    assert crew.board.spend()["usd"] == pytest.approx(0.2)  # metered all the same
    paid = crew.board._all("SELECT SUM(extra_usd) AS usd FROM usage")[0]["usd"]
    assert paid == pytest.approx(0.05)  # what its login paid on top of the subscription
    said = {"window": "five_hour", "resets": 1800000000.0, "extra": True, "text": "The session may pay no more."}
    assert told(tmp_path) == said  # for its runner, which tells the daemon
