"""A review whose agents talk: its subforum on a real daemon, from its opening to its end, the tools with which its
agents write and read there, and the time it leaves them. The test plays the agents.
"""

import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from test_daemon import ME, FakeProcess, runner, swarm, wait_for  # noqa: F401  the fixtures
from test_review import CHANGE, DETAILS, PROJECT, REQUEST, repo  # noqa: F401  the fixture

from f9_ai.agents.claude import note_hook
from f9_ai.agents.tools import ToolsConfig
from f9_ai.config import load_config
from f9_ai.review import talk
from f9_ai.review.copies import make_review
from f9_ai.review.forum import Forums, doing, names_of
from f9_ai.review.plan import plan_of
from f9_ai.review.prompts import SAID_BYTES, TASK_BYTES, again, lead_task, leading, review_task, together
from f9_ai.review.reviews import Reviews
from f9_ai.review.store import ReviewStore
from f9_ai.review.talk import LEAD_SPECS, TALK_SPECS, LeadTools, TalkTools
from f9_ai.swarm import mcp as mcp_module
from f9_ai.swarm import subagent as subagent_module
from f9_ai.swarm.board import Board, BoardError
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.codebase import CodeBase, Repo
from f9_ai.swarm.link import FORUM_HEADER
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.subagents import (
    FORUM_VARIABLE,
    KEEP_VARIABLE,
    LEAD_VARIABLE,
    REVIEW_VARIABLE,
    TASK_VARIABLE,
    WOKEN_VARIABLE,
)
from f9_ai.swarm.timeline import timeline

TALK = {
    "agents": [{"role": "physics", "model": "claude"}, {"role": "correctness", "model": "claude"}],
    "discuss": True, "post": False, "time_minutes": 100,
}  # fmt: skip


@pytest.fixture
def talking(swarm, runner, repo, tmp_path, monkeypatch):  # noqa: F811  the fixtures
    """Return a daemon with a review of two agents that talk and their lead, all running, and the tools of each."""
    daemon, config, url = swarm
    config.daemon.subagents = str(tmp_path / "copies")
    daemon.pool.set_budget({"claude": 4})
    monkeypatch.setattr(talk, "WAIT_POLL", 0.05)
    daemon.code = CodeBase(repo.code, daemon.board, daemon.pool, None)
    remote = "ssh://git@gitlab.cern.ch:7999/grp/proj.git"
    daemon.code.repos[PROJECT] = Repo(PROJECT, f"https://gitlab.cern.ch/{PROJECT}", remote, "main", ME, time.time())

    def git(user: str, job: dict[str, Any], timeout: float) -> tuple[str, int | None, str]:
        status, code, said = make_review({**job, "remote": str(repo.remote)}, str(repo.code), str(repo.shared))
        return status, code, said

    def fresh() -> Reviews:
        """Return the reviews as a daemon that starts has them."""
        reviews = Reviews(config, tmp_path, daemon.code, daemon.pool, daemon.board, daemon.subagents, Forums(daemon))
        reviews.clean_seconds = 0.0
        monkeypatch.setattr(reviews, "readers", lambda project, user: [ME])
        monkeypatch.setattr(reviews, "ask", lambda *_: {**DETAILS, "head": repo.head, "base": repo.base})
        return reviews

    monkeypatch.setattr(daemon.pool, "git", git)
    reviews = fresh()
    reviews.store.keep(PROJECT, [dict(REQUEST)])
    reviews.store.refreshed(PROJECT, time.time(), "")
    daemon.reviews = reviews
    review = reviews.start(ME, PROJECT, 7, TALK)["id"]

    def tools(name: str) -> TalkTools:
        """Return the tools of agent `name`, once it runs."""
        wait_for(lambda: [agent for agent in daemon.subagents.active() if agent.actor == name])
        [agent] = [agent for agent in daemon.subagents.active() if agent.actor == name]
        kind = LeadTools if agent.leads else TalkTools
        return kind(tmp_path, "none", ToolsConfig(), HubClient(0, agent.token, base=url), None)

    def state() -> dict[str, Any]:
        return dict(daemon.reviews.shown(review))

    def end(name: str, final: str) -> None:
        """Have agent `name` report `final`."""
        [agent] = [agent for agent in daemon.subagents.active() if agent.actor == name]
        daemon.subagents.report(agent.token, {"status": "done", "final": final})

    wait_for(lambda: state()["status"] == "reviewing" and len(daemon.subagents.active()) == 3)
    wait_for(lambda: all(agent.status == "running" for agent in daemon.subagents.active()))
    yield SimpleNamespace(
        daemon=daemon, config=config, url=url, review=review, forum=state()["forum"], tools=tools, state=state, end=end,
        fresh=fresh, user=runner.token, runner=runner,
    )  # fmt: skip
    daemon.reviews = None


def lanes_of(talking: SimpleNamespace) -> dict[str, dict[str, Any]]:
    """Return the lanes of the timeline of the review of `talking`, by agent."""
    drawn = timeline(talking.daemon.board.scope(talking.forum), talking.config, False)
    return {lane["agent"]: lane for lane in drawn["lanes"]}


def use(tools: TalkTools, name: str, /, **arguments: Any) -> str:
    """Return the answer of tool `name` of `tools`."""
    return tools.call(name, json.dumps(arguments))


def test_the_agents_talk_in_a_subforum_until_the_lead_wrote_the_review(talking):
    daemon, forum = talking.daemon, talking.forum
    hub = daemon.hubs[forum]
    assert forum.startswith("review-proj-7-") and hub.board.get("owner") == ME
    assert hub.board.get("crew") is None or hub.board.get("crew") == ""
    crew = {actor["name"]: actor["model"] for actor in hub.board.actors() if actor["rank"] == "agent"}
    assert crew == {"physics": "claude", "correctness": "claude", "lead": "claude"}
    tasks = {agent.actor: agent.task for agent in daemon.subagents.active()}
    assert "You are physics." in tasks["physics"] and "- correctness: Correctness, on claude" in tasks["physics"]
    assert "organize yourselves" in tasks["physics"] and "stay with your side" not in tasks["physics"]
    assert "Report by " in tasks["correctness"] and "said before you came" not in tasks["physics"]
    assert "- lead: Lead, on claude" in tasks["physics"] and "The lead reads along" in tasks["physics"]
    assert "You lead this review, as lead" in tasks["lead"] and "- physics: Physics and" in tasks["lead"]
    assert (
        ".review/changes.diff" in tasks["lead"]
        and "Write it by " in tasks["lead"]
        and "before you came" not in tasks["lead"]
    )
    wait_for(lambda: len([found for found in FakeProcess.started if TASK_VARIABLE in found.env]) == 3)
    started = {found.env.get(FORUM_VARIABLE) for found in FakeProcess.started if TASK_VARIABLE in found.env}
    assert [found.env[FORUM_VARIABLE] for found in FakeProcess.started if LEAD_VARIABLE in found.env] == ["lead"]
    assert started == {"physics", "correctness", "lead"}
    physics, correctness, lead = talking.tools("physics"), talking.tools("correctness"), talking.tools("lead")
    posted = use(physics, "post", type="finding", title="The weight is squared", body="a.txt:1, seen by running it")
    number = int(posted.split("#")[1].split(".")[0])
    told = use(correctness, "wait", seconds=5)
    assert (
        f"[#{number} finding by physics] The weight is squared: a.txt:1" in told and "Review merge request" not in told
    )
    long = f"Seen at a.txt:1. {'x' * 900} The end."
    use(correctness, "post", type="finding", title="One more", body=long)
    heard = use(lead, "wait", seconds=5)
    assert long in heard and heard.endswith("does it hold?")  # whole, as it checks it
    heard = use(physics, "wait", seconds=5)
    assert "One more" in heard and "does it hold?" not in heard
    said = use(correctness, "post", type="finding", title="I see it too, @physics", reply_to=number)
    assert said.startswith("Posted #") and "New in the forum" not in said  # its own post is no news to it
    heard = use(physics, "board_read")
    assert f"#{number} [finding] The weight is squared (physics)" in heard  # the list, and the news after it
    assert f"to your #{number}, which names you] I see it too" in heard
    assert "I see it too" in use(physics, "board_read", post=number) and "squared" in use(
        physics, "board_search", query="squared"
    )
    asked = use(physics, "message", to="correctness", text="Which bin?")
    assert "Sent message #" in asked
    assert "[message #" in use(correctness, "wait", seconds=5)
    assert "such as the lead" in use(physics, "message", to="admin", text="Help")
    assert "Error: " in use(physics, "message", to="nobody", text="Hi") and "Error: " in use(physics, "wait", seconds=0)
    talking.end("physics", "**Verdict:** The weight is squared.")
    wait_for(lambda: hub.board.actor("physics")["status"] == "retired")
    gone = use(correctness, "wait", seconds=5)
    assert "[physics reported in #" in gone and "The weight is squared." in gone
    heard = use(lead, "wait", seconds=5)
    assert "[physics reported in #" in heard and "Every other agent" not in heard and "I see it too" in heard
    talking.end("correctness", f"**Verdict:** Squared, yes. {long}")
    wait_for(lambda: talking.state()["status"] == "merging")
    heard = use(lead, "wait", seconds=5)
    assert f"**Verdict:** Squared, yes. {long}" in heard and heard.endswith("and write the review.")
    assert "No other agent works any more" in use(lead, "wait", seconds=60)  # at once
    talking.end("lead", "**Verdict:** Wrong.")
    wait_for(lambda: talking.state()["status"] == "done")
    wait_for(lambda: forum not in daemon.hubs)
    board = daemon.board.scope(forum)
    assert board.get("status") == "stopped"
    last = board.latest_posts(limit=1)[0]
    assert (last["author"], last["type"], last["body"]) == ("lead", "conclusion", "**Verdict:** Wrong.")
    drawn = timeline(board, talking.config, False)
    lanes = {lane["agent"]: lane for lane in drawn["lanes"]}
    assert list(lanes) == ["physics", "correctness", "lead"] and drawn["review"] is True and drawn["sessions"] == []
    for lane in lanes.values():
        [run] = lane["runs"]
        assert lane["created"] <= run["start"] <= run["end"] == lane["end"] <= drawn["closed"]
        assert (lane["outcome"], lane["tier"], lane["task"]) == ("done", "claude", None)
    assert lanes["lead"]["report"] == last["id"] and lanes["lead"]["created"] < lanes["physics"]["end"]
    answer = next(post["id"] for post in drawn["posts"] if post["title"].startswith("I see it too"))
    assert drawn["links"] == [{"from": number, "post": answer}]
    assert [(sent["from"], sent["to"]) for sent in drawn["messages"]] == [("physics", "correctness")]
    again = httpx.post(
        f"{talking.url}/api/posts", json={"type": "comment", "title": "And now?", "reply_to": last["id"]},
        headers={"Authorization": f"Bearer {talking.user}", FORUM_HEADER: forum},
    )  # fmt: skip
    assert again.status_code == 400 and "The review of this subforum is over" in again.text, again.text


def test_an_agent_waits_for_no_one_who_waits_too(talking):
    physics, correctness = talking.tools("physics"), talking.tools("correctness")
    agents = {agent.actor: agent for agent in talking.daemon.subagents.active()}
    assert use(physics, "wait", seconds=0.2) == "Nothing new in 0 s: 2 other agent(s) work."
    assert agents["physics"].waited == 0.0  # its wait is over: it works again
    agents["physics"].waited = agents["lead"].waited = time.time()
    said = use(correctness, "wait", seconds=60)
    assert said.startswith("Nobody else works now: physics waits too, lead waits too.")
    agents["physics"].waited, agents["physics"].status = 0.0, "waiting"  # for a slot of its model
    assert "physics has not started" in use(correctness, "wait", seconds=60)


def test_the_lead_waits_on_while_all_others_wait_and_they_hear_that_it_does(talking):
    agents = {agent.actor: agent for agent in talking.daemon.subagents.active()}
    agents["physics"].waited = agents["correctness"].waited = time.time()
    lead, said = talking.tools("lead"), []
    waiting = threading.Thread(target=lambda: said.append(use(lead, "wait", seconds=30)))
    waiting.start()
    wait_for(lambda: agents["lead"].waited)
    agents["correctness"].waited = 0.0  # its next look
    assert "physics waits too, lead waits too" in use(talking.tools("correctness"), "wait", seconds=60)
    assert not said
    use(talking.tools("correctness"), "post", type="finding", title="Then this")
    waiting.join(timeout=10)
    assert "Then this" in said[0]
    quiet = use(lead, "wait", seconds=0.2).splitlines()  # with what each does
    assert quiet[0] == "Nothing new in 0 s: 2 other agent(s) work."
    assert quiet[1:] == ["- physics, on claude, 0 turns: waits for news", "- correctness, on claude, 0 turns: starts"]


def test_the_lead_reads_what_a_quiet_agent_does(talking):
    [agent] = [agent for agent in talking.daemon.subagents.active() if agent.actor == "physics"]
    agent.used, now = (10, 0, 5, 0.0, 7, 0.0), time.time()
    agent.now = {"line": "The gateway gave no whole answer,\n retry 1/5", "draft": "", "since": now - 40}
    said = doing(agent)
    assert said.startswith("- physics, on claude, 7 turns: its last step was 4")
    assert said.endswith(" s ago: The gateway gave no whole answer, retry 1/5")
    agent.now = {**agent.now, "line": "x" * 500, "since": now + 5}  # its pc's clock is ahead
    assert "was 0 s ago: xxx" in doing(agent) and len(doing(agent)) < 200
    agent.now = {**agent.now, "draft": "So the weight"}
    assert doing(agent).endswith("7 turns: its model writes")
    agent.ending = "lead asks for your report: It is enough."
    assert doing(agent).endswith("its model writes, and was asked for its report")
    agent.ending, agent.status = "", "waiting"
    assert doing(agent).endswith("waits for its turn on its model")


def test_an_agent_at_work_that_the_lead_stops_is_asked_for_its_report_until_it_is_in(talking):
    daemon, lead = talking.daemon, talking.tools("lead")
    agents = {agent.actor: agent for agent in daemon.subagents.active()}
    agents["correctness"].model = "m"  # not Claude's
    for agent in (agents["physics"], agents["correctness"]):
        assert daemon.progress(agent.token, {"prompt_tokens": 10, "turns": 3})["messages"] == []
    for name in ("physics", "correctness"):
        said = use(lead, "stop_agent", name=name, reason="All is covered.")
        assert said == f"{name} was asked for its report, and is reminded until it is in: wait for it."
    assert "is reminded until it is in" in use(lead, "stop_agent", name="physics", reason="Again.")
    assert [agent["status"] for agent in talking.state()["agents"]] == ["running"] * 3
    assert talking.state()["agents"][0]["why"] == "lead stopped it: All is covered."
    asked = (
        "[stop] lead asks for your report: All is covered. Finish the step you are on, and write it from what you have."
    )
    heard = {name: use(talking.tools(name), "wait", seconds=60) for name in ("physics", "correctness")}  # at once
    assert all(asked in said for said in heard.values())
    assert "correctness writes its report now: All is covered." in heard["physics"]  # all of them read why
    for turns in (4, 5, 60):  # at each beat, and nothing ends it
        for name in ("physics", "correctness"):
            beat = daemon.progress(agents[name].token, {"prompt_tokens": 10 * turns, "turns": turns})
            assert beat == {"stop": None, "messages": [asked]}
    for name, report in (("correctness", "**Verdict:** Fine."), ("physics", "**Verdict:** Squared.")):
        talking.end(name, report)
    wait_for(lambda: talking.state()["status"] == "merging")
    kept = [(agent["status"], agent["report"], agent["why"]) for agent in talking.state()["agents"][:2]]
    assert kept == [("done", "**Verdict:** Squared.", ""), ("done", "**Verdict:** Fine.", "")]


def test_every_agent_is_reminded_of_the_forum_every_five_turns(talking):
    daemon = talking.daemon
    agents = {agent.actor: agent for agent in daemon.subagents.active()}
    agents["correctness"].model = "m"  # not Claude's

    def beat(name: str, turns: int) -> list[str]:
        return list(daemon.progress(agents[name].token, {"prompt_tokens": turns, "turns": turns})["messages"])

    use(talking.tools("lead"), "post", type="question", title="Which bin?")
    assert beat("physics", 4) == [] and "Which bin?" in beat("correctness", 4)[0]  # the news, no reminder yet
    for name in ("physics", "correctness"):
        [said] = beat(name, 7)  # a beat comes at most every 30 s: some turns later
        assert said.startswith("[forum] 7 turns since the last reminder: the others know only what you post.")
        assert "board_read" in said and "reply_to" in said and "what you do now" in said
        assert beat(name, 11) == []
        assert beat(name, 12)[0].startswith("[forum] 5 turns since")
    [said] = beat("lead", 5)
    assert "Ask those who posted nothing what they do" in said
    assert "Which bin?" in use(talking.tools("physics"), "board_search", query="bin")  # its tools bring it the news
    daemon.hubs[talking.forum].board.set("remind_every", "0")
    assert beat("physics", 90) == [] and beat("lead", 90) == []


def test_a_lead_that_ends_too_early_writes_no_review_and_another_does_at_the_end(talking):
    daemon = talking.daemon
    talking.end("lead", "I wait for their findings.")
    wait_for(lambda: talking.state()["agents"][-1]["status"] == "failed")
    assert talking.state()["status"] == "reviewing" and len(daemon.subagents.active()) == 2
    use(talking.tools("physics"), "post", type="finding", title="The weight is squared")
    talking.end("physics", "**Verdict:** Squared.")
    wait_for(lambda: daemon.hubs[talking.forum].board.actor("physics")["status"] == "retired")
    assert "Every other agent has reported" in use(talking.tools("correctness"), "board_read") + use(
        talking.tools("correctness"), "wait", seconds=60
    )
    talking.end("correctness", "")  # it fails: only the lead starts again
    wait_for(lambda: talking.state()["status"] == "merging" and daemon.subagents.active())
    [lead] = daemon.subagents.active()
    assert "1 agents reviewed" in lead.task and lead.task.count("**Verdict:** Squared.") == 1 and lead.forum == ""
    assert "What was said in the forum" in lead.task and "The weight is squared" in lead.task
    daemon.subagents.report(lead.token, {"status": "done", "final": "**Verdict:** Wrong."})
    wait_for(lambda: talking.state()["status"] == "done")
    assert talking.state()["final"] == "**Verdict:** Wrong." and talking.state()["why"] == ""


def test_the_lead_writes_the_review_alone_when_the_others_fail(talking):
    talking.end("physics", "")
    talking.end("correctness", "")
    wait_for(lambda: talking.state()["status"] == "merging")
    heard = use(talking.tools("lead"), "wait", seconds=60)
    assert "physics ended without a report" in heard and "No other agent works any more" in heard
    talking.end("lead", "**Verdict:** Wrong.")
    wait_for(lambda: talking.state()["status"] == "done")
    assert talking.state()["final"] == "**Verdict:** Wrong."


def test_a_review_with_no_report_at_all_fails(talking):
    for name in ("physics", "correctness"):
        talking.end(name, "")
    wait_for(lambda: talking.state()["status"] == "merging")
    talking.end("lead", "")
    wait_for(lambda: talking.state()["status"] == "failed")
    assert "No agent gave a report" in talking.state()["why"]
    wait_for(lambda: talking.daemon.subagents.active() == [])


def test_the_lead_starts_agents_and_stops_them(talking):
    daemon, lead, physics = talking.daemon, talking.tools("lead"), talking.tools("physics")
    daemon.pool.set_budget({"claude": 9})
    use(physics, "post", type="finding", title="The weight is squared")
    assert use(lead, "start_agent", role="run", task="Run the tests of a.txt.").startswith("run starts")
    assert "guidance by lead] run joins, on claude: Run the tests of a.txt." in use(physics, "wait", seconds=5)
    talking.tools("run")  # once it runs
    [added] = [agent for agent in daemon.subagents.active() if agent.actor == "run"]
    assert "Look at this above all: Run the tests of a.txt." in added.task and "You are run." in added.task
    assert "The weight is squared" in added.task and "said before you came" in added.task and added.copy
    assert "- lead: Lead, on claude" in added.task and not added.leads
    assert [agent["role"] for agent in talking.state()["agents"]] == ["physics", "correctness", "run", "lead"]
    wait_for(lambda: talking.state()["agents"][2]["status"] == "running")
    assert "run is stopped" in use(lead, "stop_agent", name="run", reason="It repeats physics.")
    assert added.status == "stopped" and added.id not in [agent.id for agent in daemon.subagents.active()]
    gone = talking.state()["agents"][2]
    assert (gone["status"], gone["why"]) == ("stopped", "lead stopped it: It repeats physics.")
    assert "run ended without a report: lead stopped it: It repeats" in use(physics, "wait", seconds=5)
    assert "run has ended already" in use(lead, "stop_agent", name="run", reason="Again.")
    assert "run-2 starts" in use(lead, "start_agent", role="run", task="Again.", model="claude")
    talking.tools("run-2")
    assert talking.state()["status"] == "reviewing"
    logs = {agent["position"]: agent["role"] for agent in talking.state()["agents"]}
    assert logs == {0: "physics", 1: "correctness", 2: "lead", 3: "run", 4: "run"}
    for position, role in logs.items():
        assert daemon.reviews.log(talking.review, position, 0)["agent"]["role"] == role


def processes(name: str) -> list[FakeProcess]:
    """Return the processes that agent `name` of a review had, the first one first."""
    return [found for found in FakeProcess.started if found.env.get(FORUM_VARIABLE) == name]


def test_the_lead_has_an_agent_go_on_after_its_report(talking, monkeypatch):
    daemon, lead = talking.daemon, talking.tools("lead")
    monkeypatch.setattr(daemon.subagents, "lasts", lambda agent: not agent.leads)  # as on a model not Claude's
    [live] = [agent for agent in daemon.subagents.active() if agent.actor == "physics"]
    wait_for(lambda: len(processes("physics")) == 1 and lanes_of(talking)["physics"]["runs"])  # it runs
    assert "physics works still: ask it with message" in use(lead, "wake_agent", name="physics", task="Is it so?")
    daemon.subagents.progress(live.token, {"prompt_tokens": 100, "completion_tokens": 10, "turns": 4})
    assert "asked for its report" in use(lead, "stop_agent", name="physics", reason="It is enough.")
    talking.end("physics", "**Verdict:** Squared.")
    talking.end("correctness", "**Verdict:** Fine.")
    wait_for(lambda: talking.state()["status"] == "merging")
    assert "with wake_agent where one of them knows it best" in use(lead, "wait", seconds=5)
    assert use(lead, "wake_agent", name="physics", task="Also for a < 0?").startswith("physics goes on, and answers")
    assert talking.state()["status"] == "reviewing"  # its lead has it to wait for again
    agent = talking.state()["agents"][0]
    assert (agent["status"], agent["report"]) == ("waiting", "**Verdict:** Squared.")
    assert 0 < live.spent < 60  # what it worked until its report
    assert live.ending == ""  # though its lead had stopped it
    live.spent += 60  # as if it had worked a minute until its report
    daemon.subagents.step()
    assert live.status == "waiting" and len(processes("physics")) == 1  # its process of before ends first
    assert "Nothing new in 0 s: 1 other agent(s) work" in use(lead, "wait", seconds=0.1)
    processes("physics")[0].code = 0
    wait_for(lambda: live.status == "running")
    wait_for(lambda: len(processes("physics")) == 2)
    env = processes("physics")[1].env
    assert "Also for a < 0?" in env[TASK_VARIABLE] and "lead, who leads it, asks of you" in env[TASK_VARIABLE]
    assert "Report by " in env[TASK_VARIABLE] and env[WOKEN_VARIABLE] == env[KEEP_VARIABLE] == "1"
    assert WOKEN_VARIABLE not in processes("physics")[0].env and WOKEN_VARIABLE not in processes("correctness")[0].env
    assert "physics goes on: Also for a < 0?" in use(talking.tools("physics"), "wait", seconds=5)
    wait_for(lambda: len(lanes_of(talking)["physics"]["runs"]) == 2)
    lane = lanes_of(talking)["physics"]
    assert lane["runs"][0]["end"] < lane["runs"][1]["start"] and lane["runs"][1]["end"] is None and not lane["outcome"]
    daemon.subagents.progress(live.token, {"prompt_tokens": 150, "completion_tokens": 15, "turns": 6})
    talking.end("physics", "It holds there too.")
    wait_for(lambda: talking.state()["status"] == "merging")
    agent = talking.state()["agents"][0]
    assert agent["report"] == "**Verdict:** Squared.\n\n---\n\nIt holds there too." and agent["status"] == "done"
    assert agent["stats"]["prompt"] == 150 and 60 <= agent["stats"]["seconds"] < 90  # of both times
    heard = use(lead, "wait", seconds=5)
    assert "physics reported in" in heard and "It holds there too." in heard and "Squared" not in heard
    assert lanes_of(talking)["physics"]["outcome"] == "done" and lanes_of(talking)["physics"]["runs"][1]["end"]
    dropped: list[dict[str, Any]] = []
    monkeypatch.setattr(talking.runner, "handle", dropped.append)
    copies = [found["copy"] for found in daemon.reviews.store.review(talking.review)["agents"]]
    talking.end("lead", "**Verdict:** Squared, always.")
    wait_for(lambda: talking.state()["status"] == "done")
    wait_for(lambda: {"kind": "drop", "copies": copies} in dropped)  # which its runner kept until now


def test_what_an_agent_said_before_stands_when_it_does_not_answer(talking, monkeypatch):
    daemon, lead = talking.daemon, talking.tools("lead")
    monkeypatch.setattr(daemon.subagents, "lasts", lambda agent: not agent.leads)
    talking.end("physics", "**Verdict:** Squared.")
    talking.end("correctness", "**Verdict:** Fine.")
    wait_for(lambda: talking.state()["status"] == "merging")
    for name in ("physics", "correctness"):
        assert "goes on" in use(lead, "wake_agent", name=name, task="Are you sure?")
    assert "physics is stopped" in use(lead, "stop_agent", name="physics", reason="I saw it.")
    agent = talking.state()["agents"][0]
    assert (agent["status"], agent["report"]) == ("stopped", "**Verdict:** Squared.")
    assert "it ended without a report" in use(lead, "wake_agent", name="physics", task="And now?")
    daemon.subagents.agents.clear()  # a restart of the daemon
    wait_for(lambda: talking.state()["status"] == "merging" and len(daemon.subagents.active()) == 1)
    agent = talking.state()["agents"][1]
    assert (agent["status"], agent["report"]) == ("done", "**Verdict:** Fine.")
    assert daemon.hubs[talking.forum].board.actor("correctness")["status"] == "retired"  # nobody waits for it
    [again] = daemon.subagents.active()
    assert (
        "You lead this review" in again.task
        and "**Verdict:** Fine." in again.task
        and "**Verdict:** Squared." in again.task
    )


def test_whom_the_lead_cannot_have_go_on(talking, monkeypatch):
    daemon, lead = talking.daemon, talking.tools("lead")
    wait_for(lambda: len(processes("physics")) == 1)
    talking.end("physics", "**Verdict:** Squared.")
    wait_for(lambda: daemon.hubs[talking.forum].board.actor("physics")["status"] == "retired")  # its report is kept

    def said(task: str = "Is it so?", name: str = "physics") -> str:
        return use(lead, "wake_agent", name=name, task=task)

    assert "physics cannot go on, as it runs on claude: start another agent" in said()
    monkeypatch.setattr(daemon.subagents, "lasts", lambda agent: not agent.leads)
    assert "Say what you ask of it" in said(" ") and "Say what you ask of it" in said("x" * 2001)
    assert "no agent lead" in said(name="lead") and "it has physics, correctness" in said(name="x")
    daemon.pool.set_budget({"claude": 2})
    assert "at most 2 agents at once on claude, and this review has 2" in said()
    daemon.pool.set_budget({"claude": 4})
    monkeypatch.setattr(daemon.reviews.forums, "closes", lambda forum: True)
    assert "no agent goes on any more" in said()
    [physics] = [agent for agent in daemon.subagents.agents.values() if agent.actor == "physics"]
    del daemon.subagents.agents[physics.id]
    assert "F9 AI restarted since" in said()
    assert talking.state()["agents"][0]["status"] == "done" and len(processes("physics")) == 1


def test_which_agents_can_go_on(talking):
    subagents = talking.daemon.subagents
    [physics] = [agent for agent in subagents.active() if agent.actor == "physics"]
    [lead] = [agent for agent in subagents.active() if agent.leads]
    assert not subagents.lasts(physics)  # Claude Code keeps no transcript of its sessions here
    physics.model = lead.model = "m"
    assert subagents.lasts(physics) and not subagents.lasts(lead)
    physics.forum = ""  # one that works apart from the others has nobody to ask it
    assert not subagents.lasts(physics)


def test_a_restart_starts_an_agent_that_joined_just_before_it_once(talking, monkeypatch):
    daemon = talking.daemon
    daemon.pool.set_budget({"claude": 9})
    monkeypatch.setattr(daemon.reviews, "_join", lambda found: None)  # the daemon stops before its copy is made
    assert "run starts" in use(talking.tools("lead"), "start_agent", role="run", task="Run the tests.")
    daemon.reviews = talking.fresh()
    daemon.subagents.agents.clear()
    wait_for(lambda: talking.state()["status"] == "reviewing" and len(daemon.subagents.active()) == 4)
    assert sorted(agent.actor for agent in daemon.subagents.active()) == ["correctness", "lead", "physics", "run"]


def test_what_the_lead_may_not_do(talking):
    lead = talking.tools("lead")
    for wrong, said in (
        ({"role": "boss", "task": "Go."}, "The role of an agent is one of"),
        ({"role": "run", "task": " "}, "Say what it does"),
        ({"role": "run", "task": "x" * 2001}, "Say what it does"),
        ({"role": "run", "task": "Go.", "model": "nope"}, "no chat model nope"),
        ({"role": "run", "task": "Go.", "model": "small"}, "run on claude, not small"),
        ({"role": "run", "task": "Go.", "effort": "wild"}, "wild"),
    ):
        assert said in use(lead, "start_agent", **wrong), wrong
    for name, reason, said in (("lead", "Me.", "no agent lead"), ("x", "It.", "it has physics, correctness"),
                               ("physics", " ", "Say why")):  # fmt: skip
        assert said in use(lead, "stop_agent", name=name, reason=reason)
    for name in ("physics", "correctness"):
        [agent] = [agent for agent in talking.daemon.subagents.active() if agent.actor == name]
        with pytest.raises(HubError, match="Only the lead of a review stops"):
            asked = {"stop": "physics", "reason": "Enough."}
            HubClient(0, agent.token, base=talking.url).post("/api/subagents/crew", asked)
    assert len(talking.state()["agents"]) == 3


def test_every_agent_starts_others_when_a_place_is_free_and_has_finished_ones_go_on(talking, monkeypatch):
    daemon, physics = talking.daemon, talking.tools("physics")
    monkeypatch.setattr(daemon.subagents, "lasts", lambda agent: not agent.leads)  # as on a model not Claude's
    copy, made = daemon.pool.git, threading.Event()

    def git(*job: Any) -> tuple[str, int | None, str]:
        made.wait(20)
        return copy(*job)

    monkeypatch.setattr(daemon.pool, "git", git)
    daemon.pool.set_budget({"claude": 9})
    supply, free = daemon.pool.supply, [1]
    monkeypatch.setattr(daemon.pool, "supply", lambda: {"claude": {**supply()["claude"], "free": free[0]}})
    assert "run starts" in use(physics, "start_agent", role="run", task="Run the tests of a.txt.")
    assert "run joins, on claude: Run the tests of a.txt." in use(talking.tools("correctness"), "wait", seconds=5)
    said = use(physics, "start_agent", role="performance", task="Go.")
    assert "No place is free on claude now" in said  # the one before has not started, and takes the last
    made.set()
    talking.tools("run")  # once it runs
    talking.end("correctness", "**Verdict:** Fine.")
    wait_for(lambda: talking.state()["agents"][1]["report"])
    [live] = [agent for agent in daemon.subagents.agents.values() if agent.actor == "correctness"]
    process = processes("correctness")[0]
    free[0] = 0
    assert "No place is free" in use(physics, "wake_agent", name="correctness", task="Also for a < 0?")
    free[0] = 1
    assert "correctness goes on" in use(physics, "wake_agent", name="correctness", task="Also for a < 0?")
    assert "physics, who reviews it too, asks of you:\nAlso for a < 0?" in live.task
    process.code = 0
    wait_for(lambda: live.status == "running")
    assert "physics works still" in use(talking.tools("run"), "wake_agent", name="physics", task="Go on.")
    assert "stop_agent" not in physics.forum and "Error" in use(physics, "stop_agent", name="run", reason="Enough.")
    said = use(talking.tools("lead"), "stop_agent", name="run", reason="Enough.")
    assert said.startswith("run is stopped.")  # at once: it did nothing yet
    assert [agent["status"] for agent in talking.state()["agents"]] == ["running", "running", "stopped", "running"]


def test_one_that_was_asked_for_its_report_starts_nobody(talking):
    talking.daemon.pool.set_budget({"claude": 9})
    [agent] = [agent for agent in talking.daemon.subagents.active() if agent.actor == "physics"]
    talking.daemon.subagents.progress(agent.token, {"prompt_tokens": 10, "turns": 1})
    use(talking.tools("lead"), "stop_agent", name="physics", reason="Enough.")
    said = use(talking.tools("physics"), "start_agent", role="run", task="Go.")
    assert "You were asked for your report: write it" in said and len(talking.state()["agents"]) == 3


def test_the_lead_starts_no_more_agents_of_a_model_than_run_at_once(talking):
    lead = talking.tools("lead")  # with it, three of the four that the masters allow
    assert "starts" in use(lead, "start_agent", role="run", task="Go.")
    said = use(lead, "start_agent", role="run", task="Go.")
    assert "at most 4 agents at once on claude, and this review has 4" in said and len(talking.state()["agents"]) == 4
    talking.end("physics", "Nothing.")
    wait_for(lambda: "starts" in use(lead, "start_agent", role="run", task="Go."))


def test_the_lead_starts_any_number_of_agents_unless_its_user_sets_a_limit(talking):
    talking.daemon.pool.set_budget({"claude": 100})
    lead = talking.tools("lead")
    [leader] = [agent for agent in talking.daemon.subagents.active() if agent.leads]
    assert "as many as the work needs, on claude." in leader.task
    for _ in range(25):
        assert "starts" in use(lead, "start_agent", role="run", task="Go.")
    assert len(talking.state()["agents"]) == 28
    limited = "UPDATE reviews SET plan = json_set(plan, '$.more_agents', ?) WHERE id = ?"
    talking.daemon.reviews.store._do(limited, 26, talking.review)
    assert "starts" in use(lead, "start_agent", role="run", task="Go.")
    assert "lets you start 26 agents, and no more" in use(lead, "start_agent", role="run", task="Go.")
    assert "3 at most, on m or n." in leading("lead", [], ME, 0, 3, ["m", "n"])
    assert "start_agent" not in leading("lead", [], ME, 0, 0, ["m"])
    said = together("physics", [], ME, 0, 3, ["m", "n"])
    assert "start_agent starts another agent, on m or n, when a place is free there: 3 at most." in said
    for start in (said, leading("lead", [], ME, 0, 3, ["m"]), again("lead, who leads it,", "Is it so?", 0)):
        assert "Before anything else, call board_read" in start  # at its first start, after a restart and once woken
    none = together("physics", [], ME, 0, 0, ["m"])
    assert "start_agent" not in none and "wake_agent" in none


def test_the_lead_starts_none_as_the_time_runs_out(talking):
    board = talking.daemon.hubs[talking.forum].board
    board.set("started", str(time.time() - 85 * 60))
    said = use(talking.tools("lead"), "start_agent", role="run", task="Go.")
    assert "runs out" in said and len(talking.state()["agents"]) == 3


def test_an_agent_that_starts_once_all_have_reported_is_waited_for(talking):
    talking.daemon.pool.set_budget({"claude": 9})
    lead = talking.tools("lead")
    for name in ("physics", "correctness"):
        talking.end(name, "**Verdict:** Squared.")
    wait_for(lambda: talking.state()["status"] == "merging")
    assert "No other agent works any more" in use(lead, "wait", seconds=60)
    use(lead, "start_agent", role="run", task="Run the tests.")
    assert talking.state()["status"] == "reviewing"
    assert "No other agent works" not in use(lead, "wait", seconds=0.2)
    talking.tools("run")
    wait_for(lambda: talking.state()["agents"][2]["status"] == "running")
    talking.end("run", "**Verdict:** All pass.")
    wait_for(lambda: talking.state()["status"] == "merging")
    heard = use(lead, "wait", seconds=60)
    assert "All pass." in heard and "No other agent works any more" in heard
    talking.end("lead", "**Verdict:** Wrong.")
    wait_for(lambda: talking.state()["status"] == "done")
    assert talking.state()["final"] == "**Verdict:** Wrong."


def test_an_agent_without_its_copy_fails_or_stops_and_the_review_goes_on(talking, monkeypatch):
    talking.daemon.pool.set_budget({"claude": 5})
    lead, made = talking.tools("lead"), threading.Event()

    def git(user: str, job: dict[str, Any], timeout: float) -> tuple[str, int | None, str]:
        made.wait(20)
        return "failed", 1, "No space left."

    monkeypatch.setattr(talking.daemon.pool, "git", git)
    use(lead, "start_agent", role="run", task="Go.")
    use(lead, "start_agent", role="performance", task="Go.")
    assert "run is stopped" in use(lead, "stop_agent", name="run", reason="Not needed.")
    made.set()
    wait_for(lambda: talking.state()["agents"][3]["status"] == "failed")
    states = [(agent["role"], agent["status"]) for agent in talking.state()["agents"]]
    assert states[2:] == [("run", "stopped"), ("performance", "failed"), ("lead", "running")]
    assert "No space left." in use(lead, "board_read") and talking.state()["status"] == "reviewing"
    for name in ("physics", "correctness"):
        talking.end(name, "**Verdict:** Squared.")
    wait_for(lambda: talking.state()["status"] == "merging")


def test_a_claude_session_hears_the_news_from_its_tools_alone_and_the_others_between_their_turns(talking):
    use(talking.tools("physics"), "post", type="question", title="Which bin?")
    use(talking.tools("correctness"), "post", type="finding", title="The last one")
    tokens = {agent.actor: agent.token for agent in talking.daemon.subagents.active()}
    [local] = [agent for agent in talking.daemon.subagents.active() if agent.actor == "correctness"]
    local.model = "m"

    def beat(name: str) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {tokens[name]}"}
        return dict(httpx.post(f"{talking.url}/api/subagents/progress", json={"turns": 1}, headers=headers).json())

    assert beat("physics") == {"stop": None, "messages": []}  # nothing reads them there: they stay for its next tool
    assert "The last one" in use(talking.tools("physics"), "board_search", query="last")
    use(talking.tools("physics"), "post", type="finding", title="Bin 3")
    [news] = beat("correctness")["messages"]
    assert "Bin 3" in news and beat("correctness")["messages"] == []


def test_the_agents_report_before_the_time_of_the_review_is_over(talking):
    board = talking.daemon.hubs[talking.forum].board
    due, last = (Forums(talking.daemon).due(talking.forum, leads) for leads in (False, True))
    assert board.get("time_limit_minutes").startswith(("99.", "100")) and 88 < (due - time.time()) / 60 <= 90
    assert 93 < (last - time.time()) / 60 <= 95  # what a lead writes once it is stopped still counts
    board.set("created", str(time.time() - 85 * 60))
    board.set("started", str(time.time() - 85 * 60))
    said = use(talking.tools("physics"), "board_read")
    assert "[time] 1" in said and "[time]" not in use(talking.tools("physics"), "board_read")  # once
    agents = {agent.actor: agent for agent in talking.daemon.subagents.active()}
    assert talking.daemon.progress(agents["physics"].token, {})["stop"] is None
    board.set("started", str(time.time() - 91 * 60))
    assert "is over" in talking.daemon.progress(agents["physics"].token, {})["stop"]
    assert "is over" in talking.daemon.progress(agents["correctness"].token, {})["stop"]
    assert talking.daemon.progress(agents["lead"].token, {})["stop"] is None
    assert "write it as soon as all of them have" in use(talking.tools("lead"), "board_read")
    assert "write now" in use(talking.tools("physics"), "wait", seconds=60)  # at once
    board.set("started", str(time.time() - 96 * 60))
    assert "is over" in talking.daemon.progress(agents["lead"].token, {})["stop"]
    assert "write now" in use(talking.tools("lead"), "wait", seconds=60)
    talking.end("physics", "**Verdict:** Squared.")  # the other hangs in a command
    talking.end("lead", "**Verdict:** Wrong.")
    wait_for(lambda: talking.state()["status"] == "done")
    assert (talking.state()["final"], talking.state()["why"]) == ("**Verdict:** Wrong.", "")
    assert [agent["status"] for agent in talking.state()["agents"]] == ["done", "stopped", "done"]
    wait_for(lambda: talking.daemon.subagents.active() == [])


def test_the_review_of_a_lead_that_ends_while_others_are_taken_in_counts(talking, monkeypatch):
    daemon = talking.daemon
    daemon.hubs[talking.forum].board.set("started", str(time.time() - 96 * 60))
    real, asked = daemon.reviews._wrote_in_time, []

    def late(found: dict[str, Any]) -> bool:
        """Say no at the first look at a lead that has ended, as if it ended right after."""
        said = real(found)
        asked.append(said)
        return said and asked.count(True) > 1

    monkeypatch.setattr(daemon.reviews, "_wrote_in_time", late)
    talking.end("lead", "**Verdict:** Wrong.")  # the others hang
    wait_for(lambda: talking.state()["status"] == "done")
    assert (talking.state()["final"], talking.state()["why"]) == ("**Verdict:** Wrong.", "")


def test_closing_the_subforum_stops_the_review_and_the_other_way_round(talking):
    daemon = talking.daemon
    wait_for(lambda: all(lane["runs"] for lane in lanes_of(talking).values()))
    with pytest.raises(BoardError, match="organize themselves"):
        daemon.hubs[talking.forum].set_crew(Actor(ME, "user"), {})
    stopped = httpx.post(
        f"{talking.url}/api/stop", json={"reason": "enough"},
        headers={"Authorization": f"Bearer {talking.user}", FORUM_HEADER: talking.forum},
    )  # fmt: skip
    assert stopped.status_code == 200, stopped.text
    wait_for(lambda: talking.state()["status"] == "stopped")
    assert "was closed" in talking.state()["why"]
    wait_for(lambda: talking.forum not in daemon.hubs)
    drawn = timeline(daemon.board.scope(talking.forum), talking.config, False)
    assert {(lane["outcome"], lane["report"]) for lane in drawn["lanes"]} == {("stopped", None)}
    assert all(lane["runs"][-1]["end"] == lane["end"] == drawn["closed"] for lane in drawn["lanes"])
    wait_for(lambda: daemon.subagents.active() == [])
    second = daemon.reviews.start(ME, PROJECT, 7, TALK)["id"]
    wait_for(lambda: daemon.reviews.shown(second)["forum"] in daemon.hubs)
    forum = daemon.reviews.shown(second)["forum"]
    daemon.reviews.stop(ME, False, second)
    wait_for(lambda: forum not in daemon.hubs)
    assert daemon.board.scope(forum).get("status") == "stopped"


def test_a_restart_goes_on_in_the_same_subforum(talking):
    daemon = talking.daemon
    use(talking.tools("physics"), "post", type="finding", title="The weight is squared")
    talking.end("physics", "**Verdict:** Squared.")
    wait_for(lambda: daemon.hubs[talking.forum].board.actor("physics")["status"] == "retired")  # its report is kept
    daemon.subagents.agents.clear()  # a new daemon knows no agent of the old one
    wait_for(lambda: talking.state()["status"] == "reviewing" and len(daemon.subagents.active()) == 2)
    again, lead = daemon.subagents.active()
    assert (
        lead.actor == "lead" and lead.task.count("**Verdict:** Squared.") == 1 and ".review/changes.diff" in lead.task
    )
    assert "said before you came" in lead.task and "finding by physics: The weight is squared" in lead.task
    assert "- physics: Physics and statistics, on claude, whose report is in" in lead.task
    assert (again.forum, again.actor) == (talking.forum, "correctness") and talking.state()["forum"] == talking.forum
    assert "said before you came" in again.task and "#" in again.task and "whose report is in" in again.task
    assert "finding by physics: The weight is squared" in again.task
    assert daemon.hubs[talking.forum].board.actor("physics")["status"] == "retired"
    wait_for(lambda: len(lanes_of(talking)["correctness"]["runs"]) == 2)  # the one that was cut, and this
    lanes = lanes_of(talking)
    assert lanes["correctness"]["runs"][0]["end"] == lanes["correctness"]["runs"][1]["start"]
    assert (lanes["correctness"]["runs"][1]["end"], lanes["correctness"]["outcome"]) == (None, "")
    assert len(lanes["physics"]["runs"]) == 1 and lanes["physics"]["outcome"] == "done"
    talking.daemon.subagents.report(again.token, {"status": "failed", "final": ""})
    wait_for(lambda: lanes_of(talking)["correctness"]["outcome"] == "failed")
    assert lanes_of(talking)["correctness"]["runs"][1]["end"] is not None


def test_the_timeline_shows_who_waits_for_its_model_and_the_boards_of_before(tmp_path, config_file):
    board = Board(tmp_path / "board.db")
    board.set("review", "r1")
    board.add_actor("physics", "agent", model="claude")
    assert timeline(board, load_config(config_file()), False)["lanes"][0]["runs"] == []  # it waits for its turn
    board.post("physics", "conclusion", "Report: Physics", "Fine.")
    board.set_status("physics", "retired")
    [lane] = timeline(board, load_config(config_file()), False)["lanes"]  # its start was not kept: it ran since it came
    assert lane["runs"] == [{"start": lane["created"], "end": lane["end"]}] and lane["outcome"] == "done"


def test_the_subforum_of_a_review_that_is_over_closes(talking):
    daemon = talking.daemon
    daemon.reviews.store.change_review(talking.review, was="reviewing", status="failed")  # as the daemon stopped
    Forums(daemon).sweep(daemon.reviews.store.open_reviews())
    wait_for(lambda: talking.forum not in daemon.hubs)


def test_no_user_makes_an_agent_speak_in_a_subforum(talking):
    asked = {"task": "Read.", "model": "claude", "mode": "none", "forum": talking.forum, "actor": "admin"}
    headers = {"Authorization": f"Bearer {talking.user}"}
    talking.daemon.pool.set_budget({"claude": 5})
    started = httpx.post(f"{talking.url}/api/subagents", json=asked, headers=headers)
    assert started.status_code == 200, started.text
    agent = talking.daemon.subagents.agents[started.json()["id"]]
    assert agent.forum == agent.actor == ""
    own = {"Authorization": f"Bearer {agent.token}"}
    assert httpx.post(f"{talking.url}/api/subagents/news", json={}, headers=own).status_code == 403
    assert httpx.post(f"{talking.url}/api/posts", json={"type": "finding", "title": "Hi"}, headers=own).status_code in (
        400, 401, 403,
    )  # fmt: skip


def test_one_agent_has_nobody_to_talk_to(config_file):
    config = load_config(config_file(agent={"models": ["m"]}))
    alone = {**TALK, "agents": [{"role": "physics", "model": "m"}]}
    assert plan_of(alone, config, True).discuss is False
    two = {**TALK, "agents": [{"role": "physics", "model": "m"}, {"role": "physics", "model": "m"}]}
    assert plan_of(two, config, True).discuss is True


def test_each_agent_has_a_name_of_its_own():
    agents = [{"role": role, "position": place} for place, role in enumerate(["tests", "tests", "physics", "lead"])]
    assert names_of({"user": "physics", "agents": agents}) == {0: "tests", 1: "tests-2", 2: "physics-2", 3: "lead"}


def test_what_was_said_fits_in_a_task():
    said = [f"#{number} finding by physics: Long\n{'x' * 4000}" for number in range(40)]
    crew = [("physics", {"role": "physics", "model": "m", "status": "running"})]
    told = together("physics", crew, "ann", 0.0, None, ["m"])
    assert (
        "- physics (you): Physics and statistics, on m" in told and "Report by" not in told and "ann, who asked" in told
    )
    change = {**CHANGE, "stat": "a.txt | 1 +\n" * 300}
    for task in (
        review_task(PROJECT, DETAILS, change, "physics", "", True, 60, [], False, told, said),
        lead_task(PROJECT, DETAILS, change, [("Physics", "r" * 90_000)], True, 60, [], False, "", said),
        lead_task(PROJECT, DETAILS, change, [("Physics", "r" * 90_000)], True, 60, [], False, told, said),
    ):
        assert len(task.encode()) <= TASK_BYTES and "#39 finding by physics" in task and "#0 finding" in task
        assert task.count("x" * 100) and len(task.encode()) > SAID_BYTES


def test_the_tools_say_what_they_take():
    for name, (text, properties, required) in LEAD_SPECS.items():
        assert set(required) <= set(properties) and len(text) > 40, name


def test_the_reviews_of_before_get_the_new_column(tmp_path):
    path = tmp_path / "reviews.db"
    ReviewStore(path).close()
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE reviews DROP COLUMN forum")
    for _ in range(2):  # once, and then it is there
        store = ReviewStore(path)
        assert store.open_reviews() == []
        store.change_review("nope", forum="f")
        store.close()


def test_the_process_of_an_agent_has_the_tools_of_the_forum_when_its_review_talks(config_file, tmp_path, monkeypatch):
    path = config_file()
    monkeypatch.setattr(subagent_module, "relayed", lambda client: (None, None, None, None))
    monkeypatch.setattr(mcp_module, "relayed", lambda client: (None, None, None, None))
    monkeypatch.setattr(HubClient, "post", lambda self, path, data, timeout=60.0: {"messages": ["News"], "stop": None})
    seen: list[tuple[list[str], dict[str, str]]] = []
    told: list[tuple[Path | None, dict[str, Any]]] = []  # where it finds what it is told, and its settings

    class Session:
        def __init__(self, claude: Any, model: Any, effort: Any, options: Any, before_turn: Any = None) -> None:
            [server] = json.loads(options.mcp_config.read_text())["mcpServers"].values()
            seen.append((options.mcp_tools, server["env"]))
            told.append((options.notes, json.loads(options.settings.read_text()) if options.settings else {}))

        def execute(self, run: Any, store: Any) -> str:
            return "Done."

    monkeypatch.setattr(subagent_module, "ClaudeSession", Session)
    for name, value in (("F9_AI_CONFIG", str(path)), ("F9_AI_TOKEN", "t"), ("F9_AI_API", "http://127.0.0.1:1"),
                        (TASK_VARIABLE, "Review."), ("TMPDIR", str(tmp_path))):  # fmt: skip
        monkeypatch.setenv(name, value)
    names = {f"mcp__f9-ai__{name}" for name in TALK_SPECS}
    client = SimpleNamespace(get=lambda path: {})
    subagent_module.main(["a1", "claude", "none", "-", "-", "."])
    assert names.isdisjoint(seen[0][0]) and FORUM_VARIABLE not in seen[0][1] and told == [(None, {})]
    assert not isinstance(mcp_module.sources_of(client), TalkTools)
    monkeypatch.setenv(FORUM_VARIABLE, "physics")
    subagent_module.main(["a2", "claude", "none", "-", "-", "."])
    monkeypatch.setenv(LEAD_VARIABLE, "1")
    subagent_module.main(["a3", "claude", "none", "-", "-", "."])
    for notes, settings in told[1:]:
        assert notes is not None and notes.parent == tmp_path and settings == note_hook(notes)
    own = {"mcp__f9-ai__stop_agent"}
    assert own <= set(seen[2][0]) and own.isdisjoint(seen[1][0]) and seen[2][1][LEAD_VARIABLE] == "1"
    assert {"start_agent", "stop_agent"} <= set(mcp_module.sources_of(client).upfront)
    monkeypatch.delenv(LEAD_VARIABLE)
    assert names <= set(seen[1][0]) and seen[1][1][FORUM_VARIABLE] == "physics"
    served = mcp_module.sources_of(client)  # by the server of its session
    offered = {schema["function"]["name"] for schema in served.schemas()}
    assert set(TALK_SPECS) | {"knowledge_search"} <= offered and set(TALK_SPECS) <= set(served.upfront)
    monkeypatch.setattr(subagent_module, "PROGRESS_SECONDS", 0.0)
    run = SimpleNamespace(**dict.fromkeys(("prompt_tokens", "cached_tokens", "completion_tokens", "turns", "usd"), 0))
    monkeypatch.setattr(subagent_module, "used", lambda run: {})
    assert subagent_module.progress(HubClient(0, "t"))(run).messages == ["News"]  # told between the turns


def test_the_agents_of_a_review_alone_tell_what_they_do_and_every_user_reads_it(talking):
    daemon, url = talking.daemon, talking.url
    [physics] = [agent for agent in daemon.subagents.active() if agent.actor == "physics"]
    wait_for(lambda: len([found for found in FakeProcess.started if TASK_VARIABLE in found.env]) == 3)
    started = [found.env for found in FakeProcess.started if TASK_VARIABLE in found.env]
    assert all(env[REVIEW_VARIABLE] == "1" for env in started)
    event = {"kind": "user", "text": "Review it."}
    told = {"from": 0, "events": [event], "now": {"line": "Waiting for m to load on pc16", "draft": "", "since": 1.0}}
    HubClient(0, physics.token, base=url).post("/api/subagents/events", told)
    assert lanes_of(talking)["physics"]["compactions"] == []
    told["now"]["compactions"] = 1
    for _ in range(2):  # it says so each time, and is marked once
        HubClient(0, physics.token, base=url).post("/api/subagents/events", told)
    lanes = lanes_of(talking)
    assert len(lanes["physics"]["compactions"]) == 1 and lanes["correctness"]["compactions"] == []
    user = {"params": {"token": talking.user}}
    [mine, other, _] = httpx.get(f"{url}/api/reviews/{talking.review}", **user).json()["agents"]
    assert mine["now"]["line"] == "Waiting for m to load on pc16" and mine["steps"][0]["text"] == "Review it."
    assert other["steps"] == [] and other["now"] == {}
    log = httpx.get(f"{url}/api/reviews/{talking.review}/log/0", **user).json()
    assert log["events"][0]["text"] == "Review it." and log["agent"]["title"] == mine["title"]
    later = {"token": talking.user, "start": 1}
    assert httpx.get(f"{url}/api/reviews/{talking.review}/log/0", params=later).json()["events"] == []
    assert httpx.get(f"{url}/api/reviews/{talking.review}/log/0", params={"token": "nobody"}).status_code in (401, 403)
    for token in (talking.user, "nobody"):  # no agent
        with pytest.raises(HubError):
            HubClient(0, token, base=url).post("/api/subagents/events", told)
    physics.review = False  # an agent that a user hired
    with pytest.raises(HubError, match="Only the agents of a review"):
        HubClient(0, physics.token, base=url).post("/api/subagents/events", told)
