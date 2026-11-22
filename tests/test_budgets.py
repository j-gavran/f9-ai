import dataclasses
import json
import os
import time

import pytest
import yaml
from test_crew import ROLES, STAFF, add_task, end_processes, make_swarm
from test_shared_work import work
from test_teamwork import Direct

from f9_ai.agents.agent import WRAP_UP
from f9_ai.agents.claude import UsageLimit
from f9_ai.agents.model import Reply, ToolCall
from f9_ai.swarm import member
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.member import run_cap
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.quota import LIMIT_EXIT, told

ADMIN = Actor("admin", "admin")


@pytest.fixture
def crew(config_file, tmp_path, monkeypatch):
    """Return a hub with two workers on a local model, a worker on Claude and a dispatcher."""
    hub = make_swarm(
        config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, {"worker": ("m", 2), "dispatcher": ("small", 1)}
    )
    hub.crew.hire("admin", "worker", "claude", name="claudia")
    yield hub
    hub.board.close()


def turn(prompt, name, **arguments):
    """Return a reply that calls tool `name`, after reading a prompt of `prompt` tokens, none of them cached."""
    return Reply(
        tool_calls=[ToolCall(f"c-{name}", name, json.dumps(arguments))], prompt_tokens=prompt, completion_tokens=100
    )


def test_a_task_pays_for_what_it_reads_not_for_a_cache_another_task_evicted(crew, monkeypatch):
    task = add_task(crew, "Find the NaN")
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


def test_the_agent_hears_the_budget_the_hub_holds_it_to(crew, monkeypatch):
    task = add_task(crew, "Find the NaN")
    crew.crew.schedule()
    agent = crew.board.get_task(task)["assignee"]
    told = Direct(crew, Actor(agent, "member")).get(f"/api/tasks/{task}")["budget"]
    assert told == crew.crew.budget(agent, "work")
    # A round on the board has a quarter of the budget: the agent hears the hub's number, not its role's.
    round_task = crew.board.add_task("hub", "Vote on and answer the new posts of others", role="worker", kind="discuss")
    crew.crew.schedule()
    other = crew.board.get_task(round_task)["assignee"]
    quarter = crew.crew.budget(other, "discuss")
    assert Direct(crew, ADMIN).get(f"/api/tasks/{round_task}")["budget"] == quarter
    assert quarter["tokens"] == crew.crew.budget(other)["tokens"] // 4
    work(crew, monkeypatch, round_task, turn(100, "report", body="Voted on two."))
    run = json.loads((crew.directory / "runs" / f"{crew.board.get_task(round_task)['run']}.json").read_text())
    stated = f"Your budget for this task: {quarter['tokens']} tokens and {quarter['minutes']:g} minutes"
    assert stated in run["messages"][0]["content"]


def test_a_changed_config_changes_the_budgets_the_hub_holds(crew, monkeypatch):
    path = crew.config_file
    before = crew.crew.budget("worker-1")["tokens"]
    data = yaml.safe_load(path.read_text())
    data["roles"]["worker"]["task_tokens"] = before * 3
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    os.utime(path, (time.time() + 5, time.time() + 5))
    crew.reload_roles()
    assert crew.crew.budget("worker-1")["tokens"] == before * 3
    assert crew.board.events()[0]["reason"].startswith("The config changed: the roles")
    path.write_text("roles: [unclosed")
    os.utime(path, (time.time() + 10, time.time() + 10))
    crew.reload_roles()  # a config half written leaves the roles as they were
    assert crew.crew.budget("worker-1")["tokens"] == before * 3
    assert crew.board.events()[0]["reason"].startswith("The changed config does not load")


def test_the_heartbeats_meter_the_requests_and_the_tool_calls_of_a_task(crew):
    task = add_task(crew, "Find the NaN")
    crew.crew.schedule()
    agent = Actor(crew.board.get_task(task)["assignee"], "member")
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
    task = add_task(crew, "Find the NaN")
    crew.crew.schedule()
    agent = Actor(crew.board.get_task(task)["assignee"], "member")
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


def test_a_planner_that_plans_nothing_is_told_to_plan(crew):
    task = crew.board.add_task("hub", "Turn the goal into tasks", role="dispatcher", kind="dispatch")
    crew.crew.schedule()
    planner = Actor(crew.board.get_task(task)["assignee"], "staff")
    beat = {"task": task, "attempt": 1, "work_tokens": 100}
    assert not any(
        "You have created no task" in line for line in crew.crew.heartbeat(planner, {**beat, "turns": 3})["messages"]
    )
    news = crew.crew.heartbeat(planner, {**beat, "turns": 4})["messages"]
    assert any(line.startswith("[hub] You have created no task in 4 turns. Plan now") for line in news)
    crew.add_task(planner, {"title": "Check the loader", "role": "worker", "parent": task})
    news = crew.crew.heartbeat(planner, {**beat, "turns": 7})["messages"]
    assert not any("You have created no task" in line for line in news)


def test_a_task_stopped_at_its_budget_goes_on_without_a_blocker_for_the_admin(crew):
    task = add_task(crew, "Find the NaN")
    crew.crew.schedule()
    agent = Actor(crew.board.get_task(task)["assignee"], "member")
    data = {"task": task, "outcome": "blocked", "title": "Read the loader", "body": "Half done.", "stopped": True}
    answer = crew.crew.report(agent, data, crew.post)
    post = crew.board.get_post(answer["post"])
    assert (post["type"], post["title"]) == ("finding", "Unfinished, its next run goes on: Read the loader")
    assert crew.board.get_task(task)["status"] == "open"
    assert [item for item in crew.board.inbox("admin") if item["kind"] == "blocker"] == []
    # A blocker the agent reports itself, that tags the Admin, still comes to it.
    end_processes()
    crew.crew.schedule()
    agent = Actor(crew.board.get_task(task)["assignee"], "member")
    blocked = {**data, "stopped": False, "title": "No data", "body": "@admin, the data is gone."}
    answer = crew.crew.report(agent, blocked, crew.post)
    assert crew.board.get_post(answer["post"])["type"] == "blocker"
    assert [item["kind"] for item in crew.board.inbox("admin")] == ["blocker"]


def test_a_blocker_reported_once_told_to_wrap_up_is_a_stop_at_the_budget(crew):
    task = add_task(crew, "Find the NaN")
    for left in ({"turns": crew.crew.spec_of("worker-1").max_turns - WRAP_UP}, {"tokens": 800}):  # of 1000
        end_processes()
        crew.crew.schedule()
        agent = Actor(crew.board.get_task(task)["assignee"], "member")
        crew.board.update_task(task, **{"turns": 0, "tokens": 0, **left})  # its last heartbeat said to wrap up
        data = {"task": task, "outcome": "blocked", "title": "Blocked at the turn limit", "body": "Half done."}
        post = crew.board.get_post(crew.crew.report(agent, data, crew.post)["post"])
        assert (post["type"], post["title"]) == (
            "finding",
            "Unfinished, its next run goes on: Blocked at the turn limit",
        )
        assert crew.board.get_task(task)["status"] == "open"
    assert [item for item in crew.board.inbox("admin") if item["kind"] == "blocker"] == []


def test_a_claude_session_has_no_dollar_cap_unless_its_swarm_or_the_config_sets_one(crew):
    assert crew.config.claude.run_usd == 0
    assert run_cap(crew.config, budget=0.0, spent=7.0) == 0  # none: the hub stops a task at its budget of tokens
    assert run_cap(crew.config, budget=50.0, spent=48.0) == 2.0  # what the swarm has left of its cap
    assert run_cap(crew.config, budget=50.0, spent=60.0) == 0.01  # a cent at least: the hub stops the swarm
    capped = dataclasses.replace(crew.config, claude=dataclasses.replace(crew.config.claude, run_usd=0.5))
    assert run_cap(capped, budget=0.0, spent=7.0) == 0.5  # claude.run_usd, when that is set
    assert run_cap(capped, budget=50.0, spent=49.8) == 0.2  # and never more than the swarm has left


def test_a_claude_session_stopped_at_its_dollars_is_metered_and_goes_on(crew, monkeypatch):
    task = crew.add_task(ADMIN, {"title": "Find the NaN", "role": "worker", "to": "claudia"})
    crew.crew.schedule()
    caps = []

    def session(
        config, model, effort, directory, client, task, run, store, beat, prompt, branch=None, scratch=None, atlas=None
    ):
        caps.append(config.claude.run_usd)
        run.cost_usd = 1.0  # what Claude Code counted, in its result
        raise RuntimeError("Claude Code ended with error_max_budget_usd: the budget is spent")

    monkeypatch.setattr(member, "claude_session", session)
    client = Direct(crew, Actor("claudia", "member"))
    assert member.work(crew.config, crew.directory, client, task, "claude") == 0
    found = crew.board.get_task(task)
    assert crew.board.spend()["usd"] == pytest.approx(1.0)  # metered at what Claude Code counted
    assert found["status"] == "open"  # open for its next attempt
    assert crew.board.get_post(found["result"])["title"].startswith("Unfinished, its next run goes on: Stopped")
    assert caps == [float(crew.board.get("budget_usd"))]  # what the swarm has left of its cap, not a price of tokens


def test_a_claude_session_at_its_logins_usage_limit_reports_nothing_and_tells_its_runner(crew, monkeypatch, tmp_path):
    task = crew.add_task(ADMIN, {"title": "Find the NaN", "role": "worker", "to": "claudia"})
    crew.crew.schedule()

    def session(
        config, model, effort, directory, client, task, run, store, beat, prompt, branch=None, scratch=None, atlas=None
    ):
        run.cost_usd, run.extra_usd = 0.2, 0.05  # of it, extra usage once the subscription was spent
        raise UsageLimit("The session may pay no more.", "five_hour", 1800000000.0, extra=True)

    monkeypatch.setattr(member, "claude_session", session)
    monkeypatch.setenv("TMPDIR", str(tmp_path))  # the scratch its runner gives it
    client = Direct(crew, Actor("claudia", "member"))
    assert member.work(crew.config, crew.directory, client, task, "claude") == LIMIT_EXIT
    assert not crew.board.get_task(task)["result"]  # no report: its task goes back to open, as its process ends
    assert crew.board.spend()["usd"] == pytest.approx(0.2)  # metered all the same
    paid = crew.board._all("SELECT SUM(extra_usd) AS usd FROM usage")[0]["usd"]
    assert paid == pytest.approx(0.05)  # what its login paid on top of the subscription
    said = {"window": "five_hour", "resets": 1800000000.0, "extra": True, "text": "The session may pay no more."}
    assert told(tmp_path) == said  # for its runner, which tells the daemon


def test_a_comment_keeps_its_text_unless_replaced(crew):
    admin = Direct(crew, ADMIN)
    admin.post("/api/closures", {"comments": [{"label": "EB1:M1", "text": "x must be two"}]})
    admin.post("/api/closures", {"comments": [{"label": "EB1:M1", "text": "x must be two"}]})  # the same: fine
    admin.post("/api/closures", {"comments": [{"label": "EB1:M1", "text": ""}]})  # no text: keeps it
    with pytest.raises(BoardError, match=r"EB1:M1 is registered already, as: x must be two\. Pass replace"):
        admin.post("/api/closures", {"comments": [{"label": "EB1:M1", "text": "y"}]})
    admin.post("/api/closures", {"comments": [{"label": "EB1:M1", "text": "y"}], "replace": True})
    assert crew.board.comments()[0]["text"] == "y"
