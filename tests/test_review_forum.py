"""A review whose agents talk: its subforum on a real daemon, from its opening to its end, the tools with which its
agents write and read there, and the time it leaves them. The test plays the agents.
"""

import json
import os
import sqlite3
import subprocess
import sys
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
from f9_ai.review import reviews as reviews_module
from f9_ai.review import talk
from f9_ai.review.copies import make_review
from f9_ai.review.forum import ALIKE, Forums, doing, names_of, shared
from f9_ai.review.plan import Plan, plan_of
from f9_ai.review.prompts import SAID_BYTES, TASK_BYTES, again, lead_task, leading, review_task, together
from f9_ai.review.reviews import Reviews
from f9_ai.review.store import ReviewStore
from f9_ai.review.talk import LEAD_SPECS, TALK_SPECS, LeadTools, TalkTools
from f9_ai.swarm import mcp as mcp_module
from f9_ai.swarm import subagent as subagent_module
from f9_ai.swarm.board import Board, BoardError
from f9_ai.swarm.client import API_VARIABLE, HubClient, HubError
from f9_ai.swarm.codebase import CodeBase, Repo
from f9_ai.swarm.link import FORUM_HEADER
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.subagent import before_end
from f9_ai.swarm.subagents import (
    FORUM_VARIABLE,
    KEEP_VARIABLE,
    LEAD_VARIABLE,
    REVIEW_VARIABLE,
    TASK_VARIABLE,
    WOKEN_VARIABLE,
)
from f9_ai.swarm.timeline import timeline

ROOT = Path(__file__).parents[1]
TALK = {
    "agents": [{"model": "claude"}, {"model": "claude"}],
    "discuss": True, "post": False, "time_minutes": 100,
}  # fmt: skip


@pytest.fixture
def talking(swarm, runner, repo, tmp_path, monkeypatch):  # noqa: F811  the fixtures
    """Return a daemon with a review of two agents that talk and their lead, all running, and the tools of each. The two
    have their roles.
    """
    daemon, config, url = swarm
    config.daemon.subagents = str(tmp_path / "copies")
    daemon.pool.set_budget({"claude": 4})
    monkeypatch.setattr(talk, "WAIT_POLL", 0.05)
    (tmp_path / "scratch").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "scratch"))  # as its runner gives one to each agent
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

    def give(name: str, part: str, files: list[str]) -> None:
        """Have agent `name` in the role `part`, with `files`, as if it never had another."""
        [agent] = [agent for agent in daemon.subagents.active() if agent.actor == name]
        agent.part = part
        reviews.store.change_agent(review, int(name[-1]) - 1, part=part, files=files)

    give("agent-1", "The weights", ["a.txt"])
    give("agent-2", "The callers", [])
    yield SimpleNamespace(
        daemon=daemon, config=config, url=url, review=review, forum=state()["forum"], tools=tools, state=state, end=end,
        fresh=fresh, user=runner.token, runner=runner, give=give,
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
    assert crew == {"agent-1": "claude", "agent-2": "claude", "lead": "claude"}
    tasks = {agent.actor: agent.task for agent in daemon.subagents.active()}
    assert "You are agent-1." in tasks["agent-1"] and "- agent-2, on claude: no role yet" in tasks["agent-1"]
    assert "gives each of you a role" in tasks["agent-1"] and "Review the whole change" not in tasks["agent-1"]
    assert "Report by " in tasks["agent-2"] and "said before you came" not in tasks["agent-1"]
    assert "- lead, on claude: the lead" in tasks["agent-1"] and "The lead reads along" in tasks["agent-1"]
    assert "You lead this review, as lead" in tasks["lead"] and "- agent-1, on claude: no role yet" in tasks["lead"]
    assert "with assign" in tasks["lead"] and "with claim" in tasks["agent-1"]
    assert (
        ".review/changes.diff" in tasks["lead"]
        and "Write it by " in tasks["lead"]
        and "before you came" not in tasks["lead"]
    )
    wait_for(lambda: len([found for found in FakeProcess.started if TASK_VARIABLE in found.env]) == 3)
    started = {found.env.get(FORUM_VARIABLE) for found in FakeProcess.started if TASK_VARIABLE in found.env}
    assert [found.env[FORUM_VARIABLE] for found in FakeProcess.started if LEAD_VARIABLE in found.env] == ["lead"]
    assert started == {"agent-1", "agent-2", "lead"}
    one, two, lead = talking.tools("agent-1"), talking.tools("agent-2"), talking.tools("lead")
    posted = use(one, "post", type="finding", title="The weight is squared", body="a.txt:1, seen by running it")
    number = int(posted.split("#")[1].split(".")[0])
    told = use(two, "wait", seconds=5)
    assert (
        f"[#{number} finding by agent-1, for you to check] The weight is squared: a.txt:1" in told
        and "Review merge request" not in told
    )
    long = f"Seen at a.txt:7. {'x' * 900} The end."
    use(two, "post", type="finding", title="One more", body=long)
    heard = use(lead, "wait", seconds=5)
    assert long in heard and "does it go into the review?" in heard  # whole, as it checks it
    heard = use(one, "wait", seconds=5)
    assert "One more" in heard and "does it go into the review?" not in heard
    said = use(two, "post", type="finding", title="I see it too, @agent-1", reply_to=number)
    assert said.startswith("Posted #") and "New in the forum" not in said  # its own post is no news to it
    heard = use(one, "board_read")
    assert f"#{number} [finding] The weight is squared (agent-1)" in heard  # the list, and the news after it
    assert f"to your #{number}, which names you] I see it too" in heard
    assert "I see it too" in use(one, "board_read", post=number) and "squared" in use(
        one, "board_search", query="squared"
    )
    asked = use(one, "message", to="agent-2", text="Which bin?")
    assert "Sent message #" in asked
    assert "[message #" in use(two, "wait", seconds=5)
    assert "such as the lead" in use(one, "message", to="admin", text="Help")
    assert "Error: " in use(one, "message", to="nobody", text="Hi") and "Error: " in use(one, "wait", seconds=0)
    talking.end("agent-1", "**Verdict:** The weight is squared.")
    wait_for(lambda: hub.board.actor("agent-1")["status"] == "retired")
    gone = use(two, "wait", seconds=5)
    assert "[agent-1 reported in #" in gone and "The weight is squared." in gone
    heard = use(lead, "wait", seconds=5)
    assert "[agent-1 reported in #" in heard and "Every other agent" not in heard and "I see it too" in heard
    talking.end("agent-2", f"**Verdict:** Squared, yes. {long}")
    wait_for(lambda: talking.state()["status"] == "merging")
    heard = use(lead, "wait", seconds=5)
    assert f"**Verdict:** Squared, yes. {long}" in heard and heard.endswith("and write the review.")
    assert "No other agent works any more" in use(lead, "wait", seconds=60)  # at once
    talking.end("lead", "**Verdict:** Wrong.")
    wait_for(lambda: talking.state()["status"] == "done")
    board = daemon.board.scope(forum)
    wait_for(lambda: board.get("closed"))
    assert board.get("status") == "stopped" and forum not in daemon.hubs
    last = board.latest_posts(limit=1)[0]
    assert (last["author"], last["type"], last["body"]) == ("lead", "conclusion", "**Verdict:** Wrong.")
    drawn = timeline(board, talking.config, False)
    lanes = {lane["agent"]: lane for lane in drawn["lanes"]}
    assert list(lanes) == ["agent-1", "agent-2", "lead"] and drawn["review"] is True and drawn["sessions"] == []
    for lane in lanes.values():
        [run] = lane["runs"]
        assert lane["created"] <= run["start"] <= run["end"] == lane["end"] <= drawn["closed"]
        assert (lane["outcome"], lane["tier"], lane["task"]) == ("done", "claude", None)
    assert lanes["lead"]["report"] == last["id"] and lanes["lead"]["created"] < lanes["agent-1"]["end"]
    answer = next(post["id"] for post in drawn["posts"] if post["title"].startswith("I see it too"))
    assert drawn["links"] == [{"from": number, "post": answer}]
    assert [(sent["from"], sent["to"]) for sent in drawn["messages"]] == [("agent-1", "agent-2")]
    again = httpx.post(
        f"{talking.url}/api/posts", json={"type": "comment", "title": "And now?", "reply_to": last["id"]},
        headers={"Authorization": f"Bearer {talking.user}", FORUM_HEADER: forum},
    )  # fmt: skip
    assert again.status_code == 400 and "The review of this subforum is over" in again.text, again.text


def test_an_agent_waits_for_no_one_who_waits_too(talking):
    one, two = talking.tools("agent-1"), talking.tools("agent-2")
    agents = {agent.actor: agent for agent in talking.daemon.subagents.active()}
    assert use(one, "wait", seconds=0.2) == "Nothing new in 0 s: 2 other agent(s) work."
    assert agents["agent-1"].waited == 0.0  # its wait is over: it works again
    agents["agent-1"].waited = agents["lead"].waited = time.time()
    said = use(two, "wait", seconds=60)
    assert said.startswith("Nobody else works now: agent-1 waits too, lead waits too.")
    agents["agent-1"].waited, agents["agent-1"].status = 0.0, "waiting"  # for a slot of its model
    assert "agent-1 has not started" in use(two, "wait", seconds=60)


def test_the_lead_waits_on_while_all_others_wait_and_they_hear_that_it_does(talking):
    agents = {agent.actor: agent for agent in talking.daemon.subagents.active()}
    agents["agent-1"].waited = agents["agent-2"].waited = time.time()
    lead, said = talking.tools("lead"), []
    waiting = threading.Thread(target=lambda: said.append(use(lead, "wait", seconds=30)))
    waiting.start()
    wait_for(lambda: agents["lead"].waited)
    agents["agent-2"].waited = 0.0  # its next look
    assert "agent-1 waits too, lead waits too" in use(talking.tools("agent-2"), "wait", seconds=60)
    assert not said
    use(talking.tools("agent-2"), "post", type="finding", title="Then this")
    waiting.join(timeout=10)
    assert "Then this" in said[0]
    number = talking.daemon.hubs[talking.forum].board.latest_posts("finding")[0]["id"]
    use(lead, "post", type="finding", title="It holds, and goes in as low", reply_to=number)
    quiet = use(lead, "wait", seconds=0.2).splitlines()  # with what each does
    assert quiet[0] == "Nothing new in 0 s: 2 other agent(s) work."
    assert quiet[1:] == [
        "- agent-1 (The weights), on claude, 0 turns: waits for news",
        "- agent-2 (The callers), on claude, 0 turns: starts",
    ]


def test_the_lead_reads_what_a_quiet_agent_does(talking):
    [agent] = [agent for agent in talking.daemon.subagents.active() if agent.actor == "agent-1"]
    agent.used, now = (10, 0, 5, 0.0, 7, 0.0), time.time()
    agent.now = {"line": "The gateway gave no whole answer,\n retry 1/5", "draft": "", "since": now - 40}
    said = doing(agent)
    assert said.startswith("- agent-1 (The weights), on claude, 7 turns: its last step was 4")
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
    agents["agent-2"].model = "m"  # not Claude's
    for agent in (agents["agent-1"], agents["agent-2"]):
        assert daemon.progress(agent.token, {"prompt_tokens": 10, "turns": 3})["messages"] == []
    for name in ("agent-1", "agent-2"):
        said = use(lead, "stop_agent", name=name, reason="All is covered.")
        assert said == f"{name} was asked for its report, and is reminded until it is in: wait for it."
    assert "is reminded until it is in" in use(lead, "stop_agent", name="agent-1", reason="Again.")
    assert [agent["status"] for agent in talking.state()["agents"]] == ["running"] * 3
    assert talking.state()["agents"][0]["why"] == "lead stopped it: All is covered."
    asked = (
        "[stop] lead asks for your report: All is covered. Finish the step you are on, and write it from what you have."
    )
    heard = {name: use(talking.tools(name), "wait", seconds=60) for name in ("agent-1", "agent-2")}  # at once
    assert all(asked in said for said in heard.values())
    assert "agent-2 writes its report now: All is covered." in heard["agent-1"]  # all of them read why
    for turns in (4, 5, 60):  # at each beat, and nothing ends it
        for name in ("agent-1", "agent-2"):
            beat = daemon.progress(agents[name].token, {"prompt_tokens": 10 * turns, "turns": turns})
            assert beat == {"stop": None, "messages": [asked], "gate": ""}
    for name, report in (("agent-2", "**Verdict:** Fine."), ("agent-1", "**Verdict:** Squared.")):
        talking.end(name, report)
    wait_for(lambda: talking.state()["status"] == "merging")
    kept = [(agent["status"], agent["report"], agent["why"]) for agent in talking.state()["agents"][:2]]
    assert kept == [("done", "**Verdict:** Squared.", ""), ("done", "**Verdict:** Fine.", "")]


def test_every_agent_is_reminded_of_the_forum_every_five_turns(talking):
    daemon = talking.daemon
    agents = {agent.actor: agent for agent in daemon.subagents.active()}
    agents["agent-2"].model = "m"  # not Claude's

    def beat(name: str, turns: int, **tools: int) -> list[str]:
        told = {"prompt_tokens": turns, "turns": turns, "tools": tools}
        return list(daemon.progress(agents[name].token, told)["messages"])

    use(talking.tools("lead"), "post", type="question", title="Which bin?")
    assert beat("agent-1", 4) == [] and "Which bin?" in beat("agent-2", 4)[0]  # the news, no reminder yet
    for name in ("agent-1", "agent-2"):
        [said] = beat(name, 7)  # a beat comes at most every 30 s: some turns later
        assert said.startswith("[forum] You have posted nothing for 7 turns") and "Your next call is post" in said
        assert beat(name, 11) == []
        [said] = beat(name, 12, post=1)  # it posted since
        assert said.startswith("[forum] 5 turns since the last reminder: the others know only what you post.")
        assert "board_read" in said and "reply_to" in said and "what you do now" in said
        assert beat(name, 17, post=1)[0].startswith("[forum] You have posted nothing for 5 turns")
        assert beat(name, 22, post=1, message=1)[0].startswith("[forum] 5 turns since")
    [said] = beat("lead", 5)
    assert "Ask those who posted nothing what they do" in said
    assert "Which bin?" in use(talking.tools("agent-1"), "board_search", query="bin")  # its tools bring it the news
    daemon.hubs[talking.forum].board.set("remind_every", "0")
    assert beat("agent-1", 90) == [] and beat("lead", 90) == []


def test_another_lead_takes_the_place_of_one_that_ends_too_early_at_once(talking):
    daemon = talking.daemon
    [first] = [agent for agent in daemon.subagents.active() if agent.leads]
    use(talking.tools("lead"), "post", type="finding", title="The weight is squared")
    daemon.progress(first.token, {"prompt_tokens": 100, "turns": 7, "usd": 4.0})
    use(talking.tools("agent-1"), "message", to="lead", text="Is bin 3 mine?")
    talking.end("lead", f"I took all my turns.{' And then?' * 200}")  # longer than a post may be
    wait_for(lambda: [agent for agent in daemon.subagents.active() if agent.leads and agent is not first])
    [lead] = [agent for agent in daemon.subagents.active() if agent.leads]
    assert talking.state()["status"] == "reviewing" and len(daemon.subagents.active()) == 3
    assert "You lead this review, as lead" in lead.task and "- agent-1, on claude: The weights" in lead.task
    assert "or of who had your place before you" in lead.task and "The weight is squared" in lead.task
    assert "Another lead takes its place. It said last: I took all my turns." in lead.task
    board = daemon.hubs[talking.forum].board
    assert board.actor("lead")["status"] == "active" and len(board.waiting_messages("lead")) == 1  # it answers now
    wait_for(lambda: lead.status == "running")
    daemon.progress(lead.token, {"prompt_tokens": 50, "turns": 2, "usd": 1.0})
    for _ in range(2):  # while it works, and once its review is in
        shown = talking.state()["agents"][-1]
        assert (shown["usd"], shown["stats"]["turns"], shown["stats"]["prompt"]) == (5.0, 9, 150)
        if lead.status == "running":
            for name in ("agent-1", "agent-2"):
                talking.end(name, "**Verdict:** Fine.")
            wait_for(lambda: talking.state()["status"] == "merging")
            assert lead.status == "running"  # the same one writes the review
            talking.end("lead", "**Verdict:** Wrong.")
            wait_for(lambda: talking.state()["status"] == "done")
    assert talking.state()["final"] == "**Verdict:** Wrong."


def test_leads_that_end_too_early_again_and_again_leave_the_review_to_one_at_the_end(talking, monkeypatch):
    daemon, ended = talking.daemon, []
    monkeypatch.setattr(reviews_module, "LEADS", 1)

    def leads() -> list[Any]:
        return [agent for agent in daemon.subagents.active() if agent.leads and agent.id not in ended]

    for _ in range(2):
        wait_for(lambda: [agent for agent in leads() if agent.status == "running"])
        ended.append(leads()[0].id)
        talking.end("lead", "I wait for their findings.")
    wait_for(lambda: talking.state()["agents"][-1]["status"] == "failed")
    daemon.reviews.step()
    assert talking.state()["status"] == "reviewing" and len(daemon.subagents.active()) == 2
    use(talking.tools("agent-1"), "post", type="finding", title="The weight is squared")
    talking.end("agent-1", "**Verdict:** Squared.")
    wait_for(lambda: daemon.hubs[talking.forum].board.actor("agent-1")["status"] == "retired")
    assert "Every other agent has reported" in use(talking.tools("agent-2"), "board_read") + use(
        talking.tools("agent-2"), "wait", seconds=60
    )
    talking.end("agent-2", "")  # it fails: only the lead starts again
    wait_for(lambda: talking.state()["status"] == "merging" and daemon.subagents.active())
    [lead] = daemon.subagents.active()
    assert "1 agents reviewed" in lead.task and lead.task.count("**Verdict:** Squared.") == 1 and lead.forum == ""
    assert "What was said in the forum" in lead.task and "The weight is squared" in lead.task
    daemon.subagents.report(lead.token, {"status": "done", "final": "**Verdict:** Wrong."})
    wait_for(lambda: talking.state()["status"] == "done")
    assert talking.state()["final"] == "**Verdict:** Wrong." and talking.state()["why"] == ""


def test_an_agent_that_its_user_kills_is_gone_and_leaves_its_files_but_not_its_place(talking):
    daemon, reviews = talking.daemon, talking.daemon.reviews
    use(talking.tools("agent-2"), "message", to="agent-1", text="Is bin 3 yours?")
    [agent] = [agent for agent in daemon.subagents.active() if agent.actor == "agent-1"]
    daemon.progress(agent.token, {"turns": 3})
    use(talking.tools("lead"), "stop_agent", name="agent-1", reason="Twice the same.")
    assert agent.ending and agent.status == "running"  # asked for its report
    reviews.kill(ME, False, talking.review, 0)
    assert agent.status == "stopped" and talking.state()["agents"][0]["status"] == "killed"
    heard = use(talking.tools("agent-2"), "board_read")
    assert "agent-1 ended without a report" in heard and f"{ME} killed it." in heard
    [other] = [agent for agent in daemon.subagents.active() if agent.actor == "agent-2"]
    assert reviews.free(other) == ["a.txt"]
    lead = talking.tools("lead")
    assert "ended without a report" in use(lead, "wake_agent", name="agent-1", task="Go on.")
    assert Plan(**talking.state()["plan"]).left(reviews.store.review(talking.review)["agents"]) == []
    daemon.reviews.step()
    assert len(daemon.subagents.active()) == 2 and talking.state()["status"] == "reviewing"


def test_no_other_lead_takes_the_place_of_one_that_its_user_kills(talking):
    daemon = talking.daemon
    daemon.reviews.kill(ME, False, talking.review, 2)
    for _ in range(3):
        daemon.reviews.step()
    assert talking.state()["agents"][-1]["status"] == "killed" and len(daemon.subagents.active()) == 2
    assert "No other lead takes its place." in use(talking.tools("agent-1"), "board_read")
    talking.end("agent-1", "**Verdict:** Squared.")
    talking.end("agent-2", "**Verdict:** Fine.")
    wait_for(lambda: talking.state()["status"] == "done")
    assert "Squared." in talking.state()["final"] and "Fine." in talking.state()["final"]
    assert "Its lead gave no review" in talking.state()["why"] and daemon.subagents.active() == []


def test_a_user_kills_an_agent_that_waits_for_its_copy(talking, monkeypatch):
    daemon, made, pool_git = talking.daemon, threading.Event(), talking.daemon.pool.git

    def git(user: str, job: dict[str, Any], timeout: float) -> Any:
        made.wait(20)
        return pool_git(user, job, timeout)

    monkeypatch.setattr(daemon.pool, "git", git)
    talking.end("lead", "I took all my turns.")
    wait_for(lambda: talking.state()["agents"][-1]["status"] == "waiting")  # another takes its place
    daemon.reviews.kill(ME, False, talking.review, 2)
    assert f"{ME} killed it." in use(talking.tools("agent-1"), "board_read")
    made.set()
    wait_for(lambda: not daemon.reviews._busy)
    for _ in range(3):
        daemon.reviews.step()
    assert talking.state()["agents"][-1]["status"] == "killed"
    assert [agent.actor for agent in daemon.subagents.active()] == ["agent-1", "agent-2"]


def test_the_lead_writes_the_review_alone_when_the_others_fail(talking):
    talking.end("agent-1", "")
    talking.end("agent-2", "")
    wait_for(lambda: talking.state()["status"] == "merging")
    heard = use(talking.tools("lead"), "wait", seconds=60)
    assert "agent-1 ended without a report" in heard and "No other agent works any more" in heard
    talking.end("lead", "**Verdict:** Wrong.")
    wait_for(lambda: talking.state()["status"] == "done")
    assert talking.state()["final"] == "**Verdict:** Wrong."


def test_a_review_with_no_report_at_all_fails(talking):
    for name in ("agent-1", "agent-2"):
        talking.end(name, "")
    wait_for(lambda: talking.state()["status"] == "merging")
    talking.end("lead", "")
    wait_for(lambda: talking.state()["status"] == "failed")
    assert "No agent gave a report" in talking.state()["why"]
    wait_for(lambda: talking.daemon.subagents.active() == [])


def test_the_lead_starts_agents_and_stops_them(talking):
    daemon, lead, one = talking.daemon, talking.tools("lead"), talking.tools("agent-1")
    daemon.pool.set_budget({"claude": 9})
    give_more(talking, 1)
    use(one, "post", type="finding", title="The weight is squared")
    assert use(lead, "start_agent", role="run", task="Run the tests of a.txt.").startswith("agent-3 starts")
    assert "guidance by lead] agent-3 joins, on claude: run: Run the tests of a.txt." in use(one, "wait", seconds=5)
    talking.tools("agent-3")  # once it runs
    [added] = [agent for agent in daemon.subagents.active() if agent.actor == "agent-3"]
    assert "Look at this above all: Run the tests of a.txt." in added.task and "You are agent-3." in added.task
    assert "The weight is squared" in added.task and "said before you came" in added.task and added.copy
    assert "- lead, on claude: the lead" in added.task and "Your role: run." in added.task and not added.leads
    assert [agent["title"] for agent in talking.state()["agents"]] == [
        "Agent 1: The weights", "Agent 2: The callers", "Agent 3: run", "Lead",
    ]  # fmt: skip
    wait_for(lambda: talking.state()["agents"][2]["status"] == "running")
    assert "agent-3 is stopped" in use(lead, "stop_agent", name="agent-3", reason="It repeats agent-1.")
    assert added.status == "stopped" and added.id not in [agent.id for agent in daemon.subagents.active()]
    gone = talking.state()["agents"][2]
    assert (gone["status"], gone["why"]) == ("stopped", "lead stopped it: It repeats agent-1.")
    assert "agent-3 ended without a report: lead stopped it: It repeats" in use(one, "wait", seconds=5)
    assert "agent-3 has ended already" in use(lead, "stop_agent", name="agent-3", reason="Again.")
    assert "agent-4 starts" in use(lead, "start_agent", role="run", task="Again.", model="claude")
    talking.tools("agent-4")
    assert talking.state()["status"] == "reviewing"
    logs = {agent["position"]: agent["title"] for agent in talking.state()["agents"]}
    assert list(logs) == [0, 1, 3, 4, 2] and (logs[2], logs[4]) == ("Lead", "Agent 4: run")
    for position, title in logs.items():
        assert daemon.reviews.log(talking.review, position, 0)["agent"]["title"] == title


def give_more(talking: SimpleNamespace, number: int) -> None:
    """Have the user of the review have put `number` agents up for hire, as its first one."""
    plan = talking.daemon.reviews.store.review(talking.review)["plan"]
    first = plan["agents"][0]
    plan["extra"] += [{"model": first["model"], "effort": first["effort"]} for _ in range(number)]
    talking.daemon.reviews.store._do("UPDATE reviews SET plan = ? WHERE id = ?", json.dumps(plan), talking.review)


def processes(name: str) -> list[FakeProcess]:
    """Return the processes that agent `name` of a review had, the first one first."""
    return [found for found in FakeProcess.started if found.env.get(FORUM_VARIABLE) == name]


def test_the_lead_hears_once_of_each_agent_that_reported_and_can_go_on(talking, monkeypatch):
    daemon, lead = talking.daemon, talking.tools("lead")
    assert "can go on" not in use(lead, "wait", seconds=0.1)
    monkeypatch.setattr(daemon.subagents, "lasts", lambda agent: not agent.leads)  # as on a model not Claude's
    talking.end("agent-1", "**Verdict:** Squared.")
    board = daemon.hubs[talking.forum].board
    wait_for(lambda: board.actor("agent-1")["status"] == "retired")
    said = use(lead, "wait", seconds=60)
    assert "**Verdict:** Squared." in said and "[forum] agent-1 reported, and can go on" in said
    assert "At work now:\n- agent-2 (The callers), on claude, 0 turns: starts\nBefore you wait on" in said
    assert "can go on" not in use(lead, "wait", seconds=0.1)  # once
    assert "agent-1 goes on" in use(lead, "wake_agent", name="agent-1", task="Also for a < 0?")
    wait_for(lambda: [found for found in daemon.subagents.active() if found.actor == "agent-1"])
    assert "can go on" not in use(lead, "wait", seconds=0.1)
    talking.end("agent-1", "**Verdict:** Also then.")
    wait_for(lambda: board.actor("agent-1")["status"] == "retired")
    said = use(lead, "wait", seconds=5)
    assert "Also then." in said and "can go on" not in said  # not for ever
    board.set("started", str(time.time() - 85 * 60))  # no agent goes on any more
    talking.end("agent-2", "**Verdict:** Fine.")
    wait_for(lambda: board.actor("agent-2")["status"] == "retired")
    assert "can go on" not in use(lead, "wait", seconds=5)


def test_the_lead_is_not_told_to_have_one_go_on_that_cannot(talking, monkeypatch):
    lead, board = talking.tools("lead"), talking.daemon.hubs[talking.forum].board
    monkeypatch.setattr(talking.daemon.subagents, "lasts", lambda agent: agent.actor == "agent-2")
    talking.end("agent-1", "**Verdict:** Squared.")  # as on a model of Claude's
    talking.end("agent-2", "")  # no report
    wait_for(lambda: all(board.actor(name)["status"] == "retired" for name in ("agent-1", "agent-2")))
    assert "can go on" not in use(lead, "wait", seconds=5)


def test_the_lead_has_an_agent_go_on_after_its_report(talking, monkeypatch):
    daemon, lead = talking.daemon, talking.tools("lead")
    monkeypatch.setattr(daemon.subagents, "lasts", lambda agent: not agent.leads)  # as on a model not Claude's
    [live] = [agent for agent in daemon.subagents.active() if agent.actor == "agent-1"]
    wait_for(lambda: len(processes("agent-1")) == 1 and lanes_of(talking)["agent-1"]["runs"])  # it runs
    assert "agent-1 works still: ask it with message" in use(lead, "wake_agent", name="agent-1", task="Is it so?")
    daemon.subagents.progress(live.token, {"prompt_tokens": 100, "completion_tokens": 10, "turns": 4})
    assert "asked for its report" in use(lead, "stop_agent", name="agent-1", reason="It is enough.")
    talking.end("agent-1", "**Verdict:** Squared.")
    talking.end("agent-2", "**Verdict:** Fine.")
    wait_for(lambda: talking.state()["status"] == "merging")
    assert "with wake_agent where one of them knows it best" in use(lead, "wait", seconds=5)
    assert use(lead, "wake_agent", name="agent-1", task="Also for a < 0?").startswith("agent-1 goes on, and answers")
    assert talking.state()["status"] == "reviewing"  # its lead has it to wait for again
    agent = talking.state()["agents"][0]
    assert (agent["status"], agent["report"]) == ("waiting", "**Verdict:** Squared.")
    assert 0 < live.spent < 60  # what it worked until its report
    assert live.ending == ""  # though its lead had stopped it
    live.spent += 60  # as if it had worked a minute until its report
    daemon.subagents.step()
    assert live.status == "waiting" and len(processes("agent-1")) == 1  # its process of before ends first
    assert "Nothing new in 0 s: 1 other agent(s) work" in use(lead, "wait", seconds=0.1)
    processes("agent-1")[0].code = 0
    wait_for(lambda: live.status == "running")
    wait_for(lambda: len(processes("agent-1")) == 2)
    env = processes("agent-1")[1].env
    assert "Also for a < 0?" in env[TASK_VARIABLE] and "lead, who leads it, asks of you" in env[TASK_VARIABLE]
    assert "Report by " in env[TASK_VARIABLE] and env[WOKEN_VARIABLE] == env[KEEP_VARIABLE] == "1"
    assert WOKEN_VARIABLE not in processes("agent-1")[0].env and WOKEN_VARIABLE not in processes("agent-2")[0].env
    assert "agent-1 goes on: Also for a < 0?" in use(talking.tools("agent-1"), "wait", seconds=5)
    wait_for(lambda: len(lanes_of(talking)["agent-1"]["runs"]) == 2)
    lane = lanes_of(talking)["agent-1"]
    assert lane["runs"][0]["end"] < lane["runs"][1]["start"] and lane["runs"][1]["end"] is None and not lane["outcome"]
    daemon.subagents.progress(live.token, {"prompt_tokens": 150, "completion_tokens": 15, "turns": 6})
    talking.end("agent-1", "It holds there too.")
    wait_for(lambda: talking.state()["status"] == "merging")
    agent = talking.state()["agents"][0]
    assert agent["report"] == "**Verdict:** Squared.\n\n---\n\nIt holds there too." and agent["status"] == "done"
    assert agent["stats"]["prompt"] == 150 and 60 <= agent["stats"]["seconds"] < 90  # of both times
    heard = use(lead, "wait", seconds=5)
    assert "agent-1 reported in" in heard and "It holds there too." in heard and "Squared" not in heard
    assert lanes_of(talking)["agent-1"]["outcome"] == "done" and lanes_of(talking)["agent-1"]["runs"][1]["end"]
    dropped: list[dict[str, Any]] = []
    monkeypatch.setattr(talking.runner, "handle", dropped.append)
    copies = [found["copy"] for found in daemon.reviews.store.review(talking.review)["agents"]]
    talking.end("lead", "**Verdict:** Squared, always.")
    wait_for(lambda: talking.state()["status"] == "done")
    wait_for(lambda: {"kind": "drop", "copies": copies} in dropped)  # which its runner kept until now


def test_an_agent_that_goes_on_at_once_starts_when_its_old_process_is_gone(talking, monkeypatch):
    daemon, lead = talking.daemon, talking.tools("lead")
    monkeypatch.setattr(daemon.subagents, "lasts", lambda agent: not agent.leads)
    [live] = [agent for agent in daemon.subagents.active() if agent.actor == "agent-1"]
    wait_for(lambda: len(processes("agent-1")) == 1)
    talking.end("agent-1", "**Verdict:** Squared.")  # its report is in, while its process still ends
    wait_for(lambda: daemon.hubs[talking.forum].board.actor("agent-1")["status"] == "retired")
    assert "agent-1 goes on" in use(lead, "wake_agent", name="agent-1", task="Also for a < 0?")
    time.sleep(1.0)
    assert live.status == "waiting" and len(processes("agent-1")) == 1
    processes("agent-1")[0].code = 0
    wait_for(lambda: len(processes("agent-1")) == 2 and live.status == "running")


def test_what_an_agent_said_before_stands_when_it_does_not_answer(talking, monkeypatch):
    daemon, lead = talking.daemon, talking.tools("lead")
    monkeypatch.setattr(daemon.subagents, "lasts", lambda agent: not agent.leads)
    talking.end("agent-1", "**Verdict:** Squared.")
    talking.end("agent-2", "**Verdict:** Fine.")
    wait_for(lambda: talking.state()["status"] == "merging")
    for name in ("agent-1", "agent-2"):
        assert "goes on" in use(lead, "wake_agent", name=name, task="Are you sure?")
    assert "agent-1 is stopped" in use(lead, "stop_agent", name="agent-1", reason="I saw it.")
    agent = talking.state()["agents"][0]
    assert (agent["status"], agent["report"]) == ("stopped", "**Verdict:** Squared.")
    assert "it ended without a report" in use(lead, "wake_agent", name="agent-1", task="And now?")
    daemon.subagents.agents.clear()  # a restart of the daemon
    wait_for(lambda: talking.state()["status"] == "merging" and len(daemon.subagents.active()) == 1)
    agent = talking.state()["agents"][1]
    assert (agent["status"], agent["report"]) == ("done", "**Verdict:** Fine.")
    assert daemon.hubs[talking.forum].board.actor("agent-2")["status"] == "retired"  # nobody waits for it
    [again] = daemon.subagents.active()
    assert (
        "You lead this review" in again.task
        and "**Verdict:** Fine." in again.task
        and "**Verdict:** Squared." in again.task
    )


def test_whom_the_lead_cannot_have_go_on(talking, monkeypatch):
    daemon, lead = talking.daemon, talking.tools("lead")
    wait_for(lambda: len(processes("agent-1")) == 1)
    talking.end("agent-1", "**Verdict:** Squared.")
    wait_for(lambda: daemon.hubs[talking.forum].board.actor("agent-1")["status"] == "retired")  # its report is kept

    def said(task: str = "Is it so?", name: str = "agent-1") -> str:
        return use(lead, "wake_agent", name=name, task=task)

    assert "agent-1 cannot go on, as it runs on claude: ask another agent" in said()
    monkeypatch.setattr(daemon.subagents, "lasts", lambda agent: not agent.leads)
    assert "Say what you ask of it" in said(" ") and "Say what you ask of it" in said("x" * 2001)
    assert "no agent lead" in said(name="lead") and "it has agent-1, agent-2" in said(name="x")
    daemon.pool.set_budget({"claude": 2})
    assert "at most 2 agents at once on claude, and this review has 2" in said()
    daemon.pool.set_budget({"claude": 4})
    monkeypatch.setattr(daemon.reviews.forums, "closes", lambda forum: True)
    assert "no agent goes on any more" in said()
    [one] = [agent for agent in daemon.subagents.agents.values() if agent.actor == "agent-1"]
    del daemon.subagents.agents[one.id]
    assert "F9 AI restarted since" in said()
    assert talking.state()["agents"][0]["status"] == "done" and len(processes("agent-1")) == 1


def test_which_agents_can_go_on(talking):
    subagents = talking.daemon.subagents
    [one] = [agent for agent in subagents.active() if agent.actor == "agent-1"]
    [lead] = [agent for agent in subagents.active() if agent.leads]
    assert not subagents.lasts(one)  # Claude Code keeps no transcript of its sessions here
    one.model = lead.model = "m"
    assert subagents.lasts(one) and not subagents.lasts(lead)
    one.forum = ""  # one that works apart from the others has nobody to ask it
    assert not subagents.lasts(one)


def test_a_restart_starts_an_agent_that_joined_just_before_it_once(talking, monkeypatch):
    daemon = talking.daemon
    daemon.pool.set_budget({"claude": 9})
    give_more(talking, 1)
    monkeypatch.setattr(daemon.reviews, "_join", lambda found: None)  # the daemon stops before its copy is made
    assert "agent-3 starts" in use(talking.tools("lead"), "start_agent", role="run", task="Run the tests.")
    daemon.reviews = talking.fresh()
    daemon.subagents.agents.clear()
    wait_for(lambda: talking.state()["status"] == "reviewing" and len(daemon.subagents.active()) == 4)
    assert sorted(agent.actor for agent in daemon.subagents.active()) == ["agent-1", "agent-2", "agent-3", "lead"]


def test_what_the_lead_may_not_do(talking):
    lead = talking.tools("lead")
    give_more(talking, 1)
    for wrong, said in (
        ({"role": " ", "task": "Go."}, "Say in a few words, at most 120 characters"),
        ({"role": "x" * 121, "task": "Go."}, "Say in a few words, at most 120 characters"),
        ({"role": "the Weights", "task": "Go."}, "agent-1 has that role already"),
        ({"role": "run", "task": "Go.", "files": ["b.txt"]}, "The change has no file b.txt: it changes a.txt"),
        ({"role": "run", "task": " "}, "Say what it does"),
        ({"role": "run", "task": "x" * 2001}, "Say what it does"),
        ({"role": "run", "task": "Go.", "model": "nope"}, "You may start 1 on claude, not nope: jang chose"),
        ({"role": "run", "task": "Go.", "model": "small"}, "You may start 1 on claude, not small"),
    ):
        assert said in use(lead, "start_agent", **wrong), wrong
    for name, reason, said in (("lead", "Me.", "no agent lead"), ("x", "It.", "it has agent-1, agent-2"),
                               ("agent-1", " ", "Say why")):  # fmt: skip
        assert said in use(lead, "stop_agent", name=name, reason=reason)
    for name in ("agent-1", "agent-2"):
        [agent] = [agent for agent in talking.daemon.subagents.active() if agent.actor == name]
        with pytest.raises(HubError, match="Only the lead of a review stops"):
            asked = {"stop": "agent-1", "reason": "Enough."}
            HubClient(0, agent.token, base=talking.url).post("/api/subagents/crew", asked)
    assert len(talking.state()["agents"]) == 3


def test_every_agent_starts_others_when_a_place_is_free_and_has_finished_ones_go_on(talking, monkeypatch):
    daemon, one = talking.daemon, talking.tools("agent-1")
    monkeypatch.setattr(daemon.subagents, "lasts", lambda agent: not agent.leads)  # as on a model not Claude's
    copy, made = daemon.pool.git, threading.Event()

    def git(*job: Any) -> tuple[str, int | None, str]:
        made.wait(20)
        return copy(*job)

    monkeypatch.setattr(daemon.pool, "git", git)
    daemon.pool.set_budget({"claude": 9})
    give_more(talking, 2)
    supply, free = daemon.pool.supply, [1]
    monkeypatch.setattr(daemon.pool, "supply", lambda: {"claude": {**supply()["claude"], "free": free[0]}})
    assert "agent-3 starts" in use(one, "start_agent", role="run", task="Run the tests of a.txt.")
    assert "agent-3 joins, on claude: run: Run the tests of a.txt." in use(talking.tools("agent-2"), "wait", seconds=5)
    said = use(one, "start_agent", role="performance", task="Go.")
    assert "No place is free on claude now" in said  # the one before has not started, and takes the last
    made.set()
    talking.tools("agent-3")  # once it runs
    talking.end("agent-2", "**Verdict:** Fine.")
    wait_for(lambda: talking.state()["agents"][1]["report"])
    [live] = [agent for agent in daemon.subagents.agents.values() if agent.actor == "agent-2"]
    process = processes("agent-2")[0]
    free[0] = 0
    assert "No place is free" in use(one, "wake_agent", name="agent-2", task="Also for a < 0?")
    free[0] = 1
    assert "agent-2 goes on" in use(one, "wake_agent", name="agent-2", task="Also for a < 0?")
    assert "agent-1, who reviews it too, asks of you:\nAlso for a < 0?" in live.task
    process.code = 0
    wait_for(lambda: live.status == "running")
    assert "agent-1 works still" in use(talking.tools("agent-3"), "wake_agent", name="agent-1", task="Go on.")
    assert "stop_agent" not in one.forum and "Error" in use(one, "stop_agent", name="agent-3", reason="Enough.")
    said = use(talking.tools("lead"), "stop_agent", name="agent-3", reason="Enough.")
    assert said.startswith("agent-3 is stopped.")  # at once: it did nothing yet
    assert [agent["status"] for agent in talking.state()["agents"]] == ["running", "running", "stopped", "running"]


def test_one_that_was_asked_for_its_report_starts_nobody(talking):
    talking.daemon.pool.set_budget({"claude": 9})
    give_more(talking, 1)
    [agent] = [agent for agent in talking.daemon.subagents.active() if agent.actor == "agent-1"]
    talking.daemon.subagents.progress(agent.token, {"prompt_tokens": 10, "turns": 1})
    use(talking.tools("lead"), "stop_agent", name="agent-1", reason="Enough.")
    said = use(talking.tools("agent-1"), "start_agent", role="run", task="Go.")
    assert "You were asked for your report: write it" in said and len(talking.state()["agents"]) == 3


def test_no_agent_starts_that_its_user_did_not_pick(talking):
    talking.daemon.pool.set_budget({"claude": 9})
    lead, one = talking.tools("lead"), talking.tools("agent-1")
    for tools in (lead, one):
        assert "No agent is left to start: jang chose" in use(tools, "start_agent", role="run", task="Go.")
    talking.end("agent-2", "**Verdict:** Fine.")
    wait_for(lambda: talking.state()["agents"][1]["ended"])
    assert "No agent is left to start" in use(lead, "start_agent", role="run", task="Go.")  # it did its work
    assert len(talking.state()["agents"]) == 3 and talking.state()["hire"] == ""


def test_one_for_hire_starts_once_and_one_without_a_report_is_replaced(talking):
    talking.daemon.pool.set_budget({"claude": 9})
    give_more(talking, 1)
    lead, one = talking.tools("lead"), talking.tools("agent-1")
    assert talking.state()["hire"] == "1 on claude" and len(talking.state()["agents"]) == 3
    assert "agent-3 starts" in use(one, "start_agent", role="run", task="Go.")
    assert talking.state()["hire"] == ""
    assert "No agent is left to start" in use(lead, "start_agent", role="run once more", task="Go.")
    talking.tools("agent-3")
    wait_for(lambda: talking.state()["agents"][2]["status"] == "running")
    use(lead, "stop_agent", name="agent-3", reason="Enough.")
    wait_for(lambda: "agent-4 starts" in use(lead, "start_agent", role="run once more", task="Go."))
    assert "No agent is left to start" in use(lead, "start_agent", role="run a third time", task="Go.")


def test_agents_start_on_the_models_and_efforts_their_user_chose_not_on_that_of_the_lead(talking):
    talking.daemon.pool.set_budget({"claude": 9})
    store = talking.daemon.reviews.store
    plan = store.review(talking.review)["plan"]
    plan["extra"], plan["lead"] = [{"model": "claude", "effort": "high"}], {"model": "small", "effort": ""}
    store._do("UPDATE reviews SET plan = ? WHERE id = ?", json.dumps(plan), talking.review)
    lead = talking.tools("lead")
    said = use(lead, "start_agent", role="run", task="Go.", model="small")
    assert "You may start 1 on claude (high), not small" in said
    assert "agent-3 starts" in use(lead, "start_agent", role="run", task="Go.", model="claude")
    talking.tools("agent-3")
    [added] = [agent for agent in talking.daemon.subagents.active() if agent.actor == "agent-3"]
    assert (added.model, added.effort) == ("claude", "high")


def test_the_lead_starts_no_more_agents_of_a_model_than_run_at_once(talking):
    give_more(talking, 9)
    lead = talking.tools("lead")  # with it, three of the four that the masters allow
    assert "starts" in use(lead, "start_agent", role="run", task="Go.")
    said = use(lead, "start_agent", role="run once more", task="Go.")
    assert "at most 4 agents at once on claude, and this review has 4" in said and len(talking.state()["agents"]) == 4
    talking.end("agent-1", "Nothing.")
    wait_for(lambda: "starts" in use(lead, "start_agent", role="run once more", task="Go."))


def test_all_are_told_who_is_for_hire_and_to_start_them_only_when_needed(talking):
    for agent in talking.daemon.subagents.active():
        assert "for hire" not in agent.task  # nobody is
    alone = [("agent-1", {"role": "agent", "part": "", "focus": "", "model": "m", "status": "running"})]
    led, said = leading("lead", [], ME, 0, "2 on m (high) and 1 on n"), together("agent-1", alone, ME, 0, "1 on n")
    assert "jang also put agents up for hire: 2 on m (high) and 1 on n. Each starts once" in led
    assert "only when it is needed" in led and "those that jang put up for hire, each once: 1 on n." in said
    for told in (said, led, again("lead, who leads it,", "Is it so?", 0)):
        assert "Before anything else, call board_read" in told  # at its first start, after a restart and once woken
    assert "for hire" not in leading("lead", [], ME, 0, "")
    none = together("agent-1", alone, ME, 0, "")
    assert "start_agent" not in none and "wake_agent" in none


def test_the_lead_starts_none_as_the_time_runs_out(talking):
    board = talking.daemon.hubs[talking.forum].board
    board.set("started", str(time.time() - 85 * 60))
    said = use(talking.tools("lead"), "start_agent", role="run", task="Go.")
    assert "runs out" in said and len(talking.state()["agents"]) == 3


def test_an_agent_that_starts_once_all_have_reported_is_waited_for(talking):
    talking.daemon.pool.set_budget({"claude": 9})
    give_more(talking, 1)
    lead = talking.tools("lead")
    for name in ("agent-1", "agent-2"):
        talking.end(name, "**Verdict:** Squared.")
    wait_for(lambda: talking.state()["status"] == "merging")
    assert "No other agent works any more" in use(lead, "wait", seconds=60)
    use(lead, "start_agent", role="run", task="Run the tests.")
    assert talking.state()["status"] == "reviewing"
    assert "No other agent works" not in use(lead, "wait", seconds=0.2)
    talking.tools("agent-3")
    wait_for(lambda: talking.state()["agents"][2]["status"] == "running")
    talking.end("agent-3", "**Verdict:** All pass.")
    wait_for(lambda: talking.state()["status"] == "merging")
    heard = use(lead, "wait", seconds=60)
    assert "All pass." in heard and "No other agent works any more" in heard
    talking.end("lead", "**Verdict:** Wrong.")
    wait_for(lambda: talking.state()["status"] == "done")
    assert talking.state()["final"] == "**Verdict:** Wrong."


def test_an_agent_without_its_copy_fails_or_stops_and_the_review_goes_on(talking, monkeypatch):
    talking.daemon.pool.set_budget({"claude": 5})
    give_more(talking, 2)
    lead, made = talking.tools("lead"), threading.Event()

    def git(user: str, job: dict[str, Any], timeout: float) -> tuple[str, int | None, str]:
        made.wait(20)
        return "failed", 1, "No space left."

    monkeypatch.setattr(talking.daemon.pool, "git", git)
    use(lead, "start_agent", role="run", task="Go.")
    use(lead, "start_agent", role="performance", task="Go.")
    assert "agent-3 is stopped" in use(lead, "stop_agent", name="agent-3", reason="Not needed.")
    made.set()
    wait_for(lambda: talking.state()["agents"][3]["status"] == "failed")
    states = [(agent["part"] or agent["role"], agent["status"]) for agent in talking.state()["agents"]]
    assert states[2:] == [("run", "stopped"), ("performance", "failed"), ("lead", "running")]
    assert "No space left." in use(lead, "board_read") and talking.state()["status"] == "reviewing"
    for name in ("agent-1", "agent-2"):
        talking.end(name, "**Verdict:** Squared.")
    wait_for(lambda: talking.state()["status"] == "merging")


def test_a_claude_session_hears_the_news_from_its_tools_alone_and_the_others_between_their_turns(talking):
    use(talking.tools("agent-1"), "post", type="question", title="Which bin?")
    use(talking.tools("agent-2"), "post", type="finding", title="The last one")
    tokens = {agent.actor: agent.token for agent in talking.daemon.subagents.active()}
    [local] = [agent for agent in talking.daemon.subagents.active() if agent.actor == "agent-2"]
    local.model = "m"

    def beat(name: str) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {tokens[name]}"}
        return dict(httpx.post(f"{talking.url}/api/subagents/progress", json={"turns": 1}, headers=headers).json())

    assert beat("agent-1") == {
        "stop": None,
        "messages": [],
        "gate": "",
    }  # nothing reads them there: they stay for its next tool
    assert "The last one" in use(talking.tools("agent-1"), "board_search", query="last")
    use(talking.tools("agent-1"), "post", type="finding", title="Bin 3")
    news, check = beat("agent-2")["messages"]
    assert "for you to check] Bin 3" in news and check.startswith("Check what is for you to check now")
    assert beat("agent-2")["messages"] == []


def test_the_lead_has_no_turn_limit_while_another_agent_works(talking):
    daemon = talking.daemon
    agents = {agent.actor: agent for agent in daemon.subagents.active()}
    lead, other = agents["lead"], agents["agent-1"]

    def stops(agent: Any, turns: int) -> bool:
        """Return whether `agent` is told to stop after `turns` turns."""
        return "as many as you were given" in (daemon.progress(agent.token, {"turns": turns})["stop"] or "")

    assert lead.limits["compact_tokens"] == 256000 and "compact_tokens" not in other.limits  # the lead's alone
    for agent in (lead, other):
        agent.limits["max_turns"] = 3
    assert not stops(other, 2) and stops(other, 3) and not stops(lead, 3) and not stops(lead, 500)
    talking.end("agent-1", "**Verdict:** Squared.")
    assert not stops(lead, 510)  # agent-2 works still
    talking.end("agent-2", "**Verdict:** Fine.")
    assert not stops(lead, 512) and stops(lead, 513)  # its limit starts once it is alone
    lead.model = "m"
    assert stops(lead, 513)  # a local one too: its own loop has no limit


def test_an_agent_that_does_not_answer_has_no_other_tool_from_the_third_reminder_on(talking):
    daemon, one = talking.daemon, talking.tools("agent-1")
    [live] = [agent for agent in daemon.subagents.active() if agent.actor == "agent-1"]

    def beat(turns: int) -> dict[str, Any]:
        """Have agent-1 tell that it took `turns` turns, as its process does, and return what it hears."""
        found = dict(daemon.progress(live.token, {"prompt_tokens": turns, "turns": turns}))
        talk.gate(found["gate"])
        return found

    use(talking.tools("lead"), "message", to="agent-1", text="What does bin 3 hold?")
    for turns in (5, 10):
        found = beat(turns)
        assert "Answer lead" in found["messages"][-1] and found["gate"] == ""
        assert "Error" not in use(one, "board_read")
    use(talking.tools("agent-2"), "message", to="agent-1", text="Is it squared?")
    found = beat(15)
    assert found["messages"][-1].startswith("[forum] Answer first") and "What does bin 3 hold?" in found["gate"]
    assert "Is it squared?" not in found["gate"]  # reminded of that one once
    for name, given in (("board_read", {}), ("post", {"type": "finding", "title": "Bin 3"}), ("wait", {"seconds": 5})):
        said = use(one, name, **given)
        assert said.startswith("Error: Answer first: until you have, no tool of yours works but message."), name
        assert "with message to lead and reply_to=" in said
    assert beat(16)["gate"] and beat(16)["messages"] == []  # it holds between the reminders
    use(one, "message", to="agent-2", text="Yes, it is.")
    assert use(one, "board_read").startswith("Error: Answer first")  # that answers another
    use(one, "message", to="lead", text="Two of its three events so far.")
    assert "Error" not in use(one, "board_read") and beat(17)["gate"] == ""  # at once


def test_a_lead_that_has_roles_to_give_is_not_held_for_messages_it_was_not_reminded_of(talking):
    daemon = talking.daemon
    [lead] = [agent for agent in daemon.subagents.active() if agent.leads]
    [one] = [agent for agent in daemon.subagents.active() if agent.actor == "agent-1"]
    one.part = ""
    use(talking.tools("agent-1"), "message", to="lead", text="Which part is mine?")

    def heard(turns: int) -> dict[str, Any]:
        return dict(daemon.progress(lead.token, {"prompt_tokens": turns, "turns": turns}))

    for turns in (5, 10, 15, 20):
        found = heard(turns)
        assert "Give each of these a role" in found["messages"][-1] and found["gate"] == ""
    one.part = "The weights"
    assert [bool(heard(turns)["gate"]) for turns in (25, 30, 35)] == [False, False, True]


def test_no_answer_is_waited_for_from_who_writes_its_report_or_by_who_is_gone(talking):
    daemon, one = talking.daemon, talking.tools("agent-1")
    [live] = [agent for agent in daemon.subagents.active() if agent.actor == "agent-1"]

    def gate(turns: int) -> str:
        return str(daemon.progress(live.token, {"prompt_tokens": turns, "turns": turns})["gate"])

    use(talking.tools("agent-2"), "message", to="agent-1", text="Is it squared?")
    assert [bool(gate(turns)) for turns in (5, 10, 15)] == [False, False, True]
    live.ending = "lead asks for your report: It is enough."
    assert gate(16) == ""
    live.ending = ""
    assert "Is it squared?" in gate(17)
    board = daemon.hubs[talking.forum].board
    started = str(board.get("started"))
    board.set("started", str(time.time() - 91 * 60))  # of 100 minutes: it is to report
    assert gate(17) == ""
    board.set("started", started)
    assert "Is it squared?" in gate(17)
    talk.gate(gate(17))
    talking.end("agent-2", "**Verdict:** Fine.")
    wait_for(lambda: board.actor("agent-2")["status"] == "retired")
    assert gate(18) == ""
    talk.gate("")
    assert "**Verdict:** Fine." in use(one, "board_read")


def test_the_agents_report_before_the_time_of_the_review_is_over(talking):
    board = talking.daemon.hubs[talking.forum].board
    due, last = (Forums(talking.daemon).due(talking.forum, leads) for leads in (False, True))
    assert board.get("time_limit_minutes").startswith(("99.", "100")) and 88 < (due - time.time()) / 60 <= 90
    assert 93 < (last - time.time()) / 60 <= 95  # what a lead writes once it is stopped still counts
    board.set("created", str(time.time() - 85 * 60))
    board.set("started", str(time.time() - 85 * 60))
    said = use(talking.tools("agent-1"), "board_read")
    assert "[time] 1" in said and "[time]" not in use(talking.tools("agent-1"), "board_read")  # once
    agents = {agent.actor: agent for agent in talking.daemon.subagents.active()}
    assert talking.daemon.progress(agents["agent-1"].token, {})["stop"] is None
    board.set("started", str(time.time() - 91 * 60))
    assert "is over" in talking.daemon.progress(agents["agent-1"].token, {})["stop"]
    assert "is over" in talking.daemon.progress(agents["agent-2"].token, {})["stop"]
    assert talking.daemon.progress(agents["lead"].token, {})["stop"] is None
    assert "write it as soon as all of them have" in use(talking.tools("lead"), "board_read")
    assert "write now" in use(talking.tools("agent-1"), "wait", seconds=60)  # at once
    board.set("started", str(time.time() - 96 * 60))
    assert "is over" in talking.daemon.progress(agents["lead"].token, {})["stop"]
    assert "write now" in use(talking.tools("lead"), "wait", seconds=60)
    talking.end("agent-1", "**Verdict:** Squared.")  # the other hangs in a command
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
    use(talking.tools("agent-1"), "post", type="finding", title="The weight is squared")
    talking.end("agent-1", "**Verdict:** Squared.")
    wait_for(lambda: daemon.hubs[talking.forum].board.actor("agent-1")["status"] == "retired")  # its report is kept
    daemon.subagents.agents.clear()  # a new daemon knows no agent of the old one
    wait_for(lambda: talking.state()["status"] == "reviewing" and len(daemon.subagents.active()) == 2)
    again, lead = daemon.subagents.active()
    assert (
        lead.actor == "lead" and lead.task.count("**Verdict:** Squared.") == 1 and ".review/changes.diff" in lead.task
    )
    assert "said before you came" in lead.task and "finding by agent-1: The weight is squared" in lead.task
    assert "- agent-1, on claude: The weights, whose report is in" in lead.task
    assert "Your role: The callers." in again.task and again.part == "The callers"
    assert (again.forum, again.actor) == (talking.forum, "agent-2") and talking.state()["forum"] == talking.forum
    assert "said before you came" in again.task and "#" in again.task and "whose report is in" in again.task
    assert "finding by agent-1: The weight is squared" in again.task
    assert daemon.hubs[talking.forum].board.actor("agent-1")["status"] == "retired"
    wait_for(lambda: len(lanes_of(talking)["agent-2"]["runs"]) == 2)  # the one that was cut, and this
    lanes = lanes_of(talking)
    assert lanes["agent-2"]["runs"][0]["end"] == lanes["agent-2"]["runs"][1]["start"]
    assert (lanes["agent-2"]["runs"][1]["end"], lanes["agent-2"]["outcome"]) == (None, "")
    assert len(lanes["agent-1"]["runs"]) == 1 and lanes["agent-1"]["outcome"] == "done"
    talking.daemon.subagents.report(again.token, {"status": "failed", "final": ""})
    wait_for(lambda: lanes_of(talking)["agent-2"]["outcome"] == "failed")
    assert lanes_of(talking)["agent-2"]["runs"][1]["end"] is not None


def test_the_timeline_shows_who_waits_for_its_model_and_the_boards_of_before(tmp_path, config_file):
    board = Board(tmp_path / "board.db")
    board.set("review", "r1")
    board.add_actor("agent-1", "agent", model="claude")
    assert timeline(board, load_config(config_file()), False)["lanes"][0]["runs"] == []  # it waits for its turn
    board.post("agent-1", "conclusion", "Report: Physics", "Fine.")
    board.set_status("agent-1", "retired")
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
    for path in ("posts", "crew"):
        assert httpx.post(f"{talking.url}/api/subagents/{path}", json={"claim": True}, headers=own).status_code == 403
    assert httpx.post(f"{talking.url}/api/subagents/news", json={}, headers=own).status_code == 403
    assert httpx.post(f"{talking.url}/api/posts", json={"type": "finding", "title": "Hi"}, headers=own).status_code in (
        400, 401, 403,
    )  # fmt: skip


def test_one_agent_has_nobody_to_talk_to(config_file):
    config = load_config(config_file(agent={"models": ["m"]}))
    alone = {**TALK, "agents": [{"model": "m"}]}
    assert plan_of(alone, config, True).discuss is False
    two = {**TALK, "agents": [{"model": "m"}, {"model": "m"}]}
    assert plan_of(two, config, True).discuss is True


def test_each_agent_has_a_name_of_its_own():
    roles = ["agent", "agent", "lead", "agent", "tests", "tests"]  # the last two of a review of before
    agents = [{"role": role, "position": place} for place, role in enumerate(roles)]
    names = names_of({"user": "agent-2", "agents": agents})
    assert list(names.values()) == ["agent-1", "agent-3", "lead", "agent-4", "tests", "tests-2"]


def test_what_was_said_fits_in_a_task():
    said = [f"#{number} finding by agent-1: Long\n{'x' * 4000}" for number in range(40)]
    crew = [("agent-1", {"role": "agent", "part": "", "focus": "the bins", "model": "m", "status": "running"})]
    told = together("agent-1", crew, "ann", 0.0, "1 on m")
    assert "- agent-1 (you), on m: no role yet, asked by its user to look above all at: the bins" in told
    assert "Report by" not in told and "ann, who asked" in told
    change = {**CHANGE, "stat": "a.txt | 1 +\n" * 300}
    for task in (
        review_task(PROJECT, DETAILS, change, "", True, 60, [], False, told, said),
        lead_task(PROJECT, DETAILS, change, [("Physics", "r" * 90_000)], True, 60, [], False, "", said),
        lead_task(PROJECT, DETAILS, change, [("Physics", "r" * 90_000)], True, 60, [], False, told, said),
    ):
        assert len(task.encode()) <= TASK_BYTES and "#39 finding by agent-1" in task and "#0 finding" in task
        assert task.count("x" * 100) and len(task.encode()) > SAID_BYTES


def test_the_tools_say_what_they_take():
    for name, (text, properties, required) in LEAD_SPECS.items():
        assert set(required) <= set(properties) and len(text) > 40, name


def test_the_reviews_of_before_get_the_new_column(tmp_path):
    path = tmp_path / "reviews.db"
    ReviewStore(path).close()
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE reviews DROP COLUMN forum")
        db.execute("ALTER TABLE agents DROP COLUMN part")
        db.execute("ALTER TABLE agents DROP COLUMN files")
        db.execute(
            "INSERT INTO agents (review, position, role, model, effort, focus) VALUES ('old', 0, 'physics', 'm', '', '')"
        )
        for project, minutes in (("long", 30), ("short", 2)):
            plan = json.dumps({"checks": 3, "more_agents": 4, "confine": False, "command_minutes": minutes})
            db.execute(
                "INSERT INTO rules (project, user, plan, drafts, since) VALUES (?, 'ann', ?, 0, 0)", (project, plan)
            )
        since = json.dumps({"checks": 3, "command_minutes": 30})  # its user's own choice, made later
        db.execute("INSERT INTO rules (project, user, plan, drafts, since) VALUES ('since', 'ann', ?, 0, 0)", (since,))
    for _ in range(2):  # once, and then it is there
        store = ReviewStore(path)
        assert store.open_reviews() == []
        store.change_review("nope", forum="f")
        store.change_agent("old", 0, part="The weights", files=["a.txt"])
        plans = {rule["project"]: rule["plan"] for rule in store.rules()}
        for project, minutes in (("long", 3), ("short", 2), ("since", 30)):
            assert plans[project] == {"checks": 3, "command_minutes": minutes}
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
    monkeypatch.setenv(FORUM_VARIABLE, "agent-1")
    subagent_module.main(["a2", "claude", "none", "-", "-", "."])
    monkeypatch.setenv(LEAD_VARIABLE, "1")
    subagent_module.main(["a3", "claude", "none", "-", "-", "."])
    for notes, settings in told[1:]:
        assert (
            notes is not None
            and notes.parent == tmp_path
            and settings == note_hook(notes, subagent_module.HOLD, talk.gate_file())
        )
    own = {"mcp__f9-ai__stop_agent", "mcp__f9-ai__assign"}
    assert own <= set(seen[2][0]) and own.isdisjoint(seen[1][0]) and seen[2][1][LEAD_VARIABLE] == "1"
    assert {"start_agent", "stop_agent"} <= set(mcp_module.sources_of(client).upfront)
    monkeypatch.delenv(LEAD_VARIABLE)
    assert "mcp__f9-ai__claim" not in seen[2][0]  # it gives the roles
    assert names <= set(seen[1][0]) and seen[1][1][FORUM_VARIABLE] == "agent-1"
    served = mcp_module.sources_of(client)  # by the server of its session
    offered = {schema["function"]["name"] for schema in served.schemas()}
    assert set(TALK_SPECS) | {"knowledge_search"} <= offered and set(TALK_SPECS) <= set(served.upfront)
    monkeypatch.setattr(subagent_module, "PROGRESS_SECONDS", 0.0)
    run = SimpleNamespace(**dict.fromkeys(("prompt_tokens", "cached_tokens", "completion_tokens", "turns", "usd"), 0))
    monkeypatch.setattr(subagent_module, "used", lambda run: {})
    assert subagent_module.progress(HubClient(0, "t"))(run).messages == ["News"]  # told between the turns
    said = {"messages": [], "stop": None, "gate": "Answer first."}
    monkeypatch.setattr(HubClient, "post", lambda self, path, data, timeout=60.0: said)
    subagent_module.progress(HubClient(0, "t"))(run)
    assert talk.gate_file().read_text() == "Answer first." and talk.gate_file().parent == tmp_path  # its scratch
    said["gate"] = ""
    subagent_module.progress(HubClient(0, "t"))(run)
    assert not talk.gate_file().exists()


def test_a_local_lead_ends_when_the_daemon_says_so_and_not_by_its_own_count(config_file, tmp_path, monkeypatch):
    given: list[int] = []

    class Loop:
        def __init__(self, run: Any, chat: Any, tools: Any, store: Any, limits: Any, *hooks: Any) -> None:
            given.append(limits.max_turns)

        def execute(self) -> str:
            return "Done."

    monkeypatch.setattr(subagent_module, "Agent", Loop)
    monkeypatch.setattr(subagent_module, "local_client", lambda *args: None)
    monkeypatch.setattr(subagent_module, "relayed", lambda client: (None, None, None, None))
    monkeypatch.setattr(HubClient, "post", lambda self, path, data, timeout=60.0: {})
    for name, value in (("F9_AI_CONFIG", str(config_file())), ("F9_AI_TOKEN", "t"), ("F9_AI_API", "http://127.0.0.1:1"),
                        (TASK_VARIABLE, "Review."), ("TMPDIR", str(tmp_path)), (FORUM_VARIABLE, "agent-1"),
                        ("F9_AI_SUBAGENT_LIMITS", '{"max_turns": 30}')):  # fmt: skip
        monkeypatch.setenv(name, value)
    subagent_module.main(["a1", "m", "none", "-", "-", "."])
    monkeypatch.setenv(LEAD_VARIABLE, "1")
    subagent_module.main(["a2", "m", "none", "-", "-", "."])
    assert given == [30, sys.maxsize]


def test_the_agents_of_a_review_alone_tell_what_they_do_and_every_user_reads_it(talking):
    daemon, url = talking.daemon, talking.url
    [one] = [agent for agent in daemon.subagents.active() if agent.actor == "agent-1"]
    wait_for(lambda: len([found for found in FakeProcess.started if TASK_VARIABLE in found.env]) == 3)
    started = [found.env for found in FakeProcess.started if TASK_VARIABLE in found.env]
    assert all(env[REVIEW_VARIABLE] == "1" for env in started)
    event = {"kind": "user", "text": "Review it."}
    told = {"from": 0, "events": [event], "now": {"line": "Waiting for m to load on pc16", "draft": "", "since": 1.0}}
    HubClient(0, one.token, base=url).post("/api/subagents/events", told)
    assert lanes_of(talking)["agent-1"]["compactions"] == []
    told["now"]["compactions"] = 1
    for _ in range(2):  # it says so each time, and is marked once
        HubClient(0, one.token, base=url).post("/api/subagents/events", told)
    lanes = lanes_of(talking)
    assert len(lanes["agent-1"]["compactions"]) == 1 and lanes["agent-2"]["compactions"] == []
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
    one.review = False  # an agent that a user hired
    with pytest.raises(HubError, match="Only the agents of a review"):
        HubClient(0, one.token, base=url).post("/api/subagents/events", told)


def bare(talking: SimpleNamespace, files: list[str]) -> dict[str, Any]:
    """Take the roles of the agents of `talking`, whose change has `files`, and return its agents, by name."""
    talking.daemon.reviews.store.change_review(talking.review, change={"stat": "", "files": files})
    for name in ("agent-1", "agent-2"):
        talking.give(name, "", [])
    return {agent.actor: agent for agent in talking.daemon.subagents.active()}


def kept(talking: SimpleNamespace) -> list[tuple[str, list[str]]]:
    """Return the role and the files of each agent of `talking` but its lead."""
    return [(agent["part"], agent["files"]) for agent in talking.state()["agents"] if agent["role"] != "lead"]


def test_the_lead_gives_each_agent_its_role(talking):
    bare(talking, ["fit.py", "src/a.cc", "src/b.cc"])
    lead, one = talking.tools("lead"), talking.tools("agent-1")
    said = use(lead, "wait", seconds=60)  # at once
    assert "for this from you:\n- Give each of these a role, with assign: agent-1, agent-2\nDo it now" in said
    use(one, "post", type="finding", title="Seen as it read")  # roles come before verdicts
    said = use(lead, "wait", seconds=60)
    assert "Seen as it read" in said and "- Give each of these a role" in said and "your verdict on" not in said
    assert "Name the files of the change that agent-1 looks at" in use(
        lead, "assign", name="agent-1", role="The weights", task="Run it."
    )
    task = f"Run fit() of before and now on the same input. {'x' * 600} The end."
    said = use(lead, "assign", name="agent-1", role="The weights\nafter the cut", task=task, files=["fit.py"])
    assert said == "agent-1 has it. No role yet: agent-2."
    heard = use(one, "wait", seconds=5)
    assert "guidance by lead, which names you] @agent-1: The weights after the cut: Run fit()" in heard
    assert "The end.\n\nIts files: fit.py" in heard  # whole, long as it is
    brief = use(talking.tools("agent-2"), "wait", seconds=5)
    assert "@agent-1: The weights after the cut" in brief and "The end." not in brief
    assert "has that role already" in use(lead, "assign", name="agent-2", role="the weights after the cut", task="Go.")
    said = use(lead, "assign", name="agent-2", role="The build", task="Build it.", files=["src/a.cc"])
    free = "nobody has these files: src/b.cc. Give them out too, with assign: a folder stands for all its files."
    assert said == f"agent-2 has it. Everyone has a role, and {free}"
    assert "[forum] Nobody has these files of the change: src/b.cc." in use(lead, "wait", seconds=60)  # at once, once
    assert "Nobody has these files" not in use(lead, "wait", seconds=0.1)
    assert (
        use(lead, "assign", name="agent-2", role="The callers", task="Find them.", files=["src"]) == "agent-2 has it."
    )
    assert kept(talking) == [
        ("The weights after the cut", ["fit.py"]),
        ("The build; The callers", ["src/a.cc", "src/b.cc"]),
    ]
    assert [agent["title"] for agent in talking.state()["agents"]][1:] == ["Agent 2: The build; The callers", "Lead"]
    [live] = [agent for agent in talking.daemon.subagents.active() if agent.actor == "agent-2"]
    assert live.part == "The build; The callers" and "no role yet" not in use(lead, "wait", seconds=0.1)
    for wrong, why in (
        ({"name": "lead", "role": "All", "task": "Go."}, "no agent lead"),
        ({"name": "agent-1", "role": "", "task": "Go."}, "in a few words"),
        ({"name": "agent-1", "role": "All", "task": " "}, "Say what it finds out"),
        ({"name": "agent-1", "role": "All", "task": "Go.", "files": ["gone.py"]}, "The change has no file gone.py"),
        ({"name": "agent-1", "role": "All", "task": "Go.", "partner": "agent-2"}, "and what agent-1 settles with it"),
        ({"name": "agent-1", "role": "All", "task": "Go.", "partner": "agent-1", "settle": "It."}, "another agent"),
        ({"name": "agent-1", "role": "All", "task": "Go.", "partner": "lead", "settle": "It."}, "no agent lead"),
    ):
        assert why in use(lead, "assign", **wrong), wrong
    asked = {"assign": "agent-2", "role": "All", "task": "Go."}
    with pytest.raises(HubError, match="Only the lead of a review gives"):
        one.client.post("/api/subagents/crew", asked)
    talking.end("agent-1", "**Verdict:** Fine.")
    wait_for(lambda: talking.state()["agents"][0]["report"])
    assert "agent-1 has ended" in use(lead, "assign", name="agent-1", role="All", task="Go.")


def test_an_agent_waits_for_its_role_and_claims_a_part_when_none_comes(talking):
    agents = bare(talking, ["fit.py", "b.py"])
    one, two = talking.tools("agent-1"), talking.tools("agent-2")
    claim = {"role": "The weights", "files": ["fit.py"]}
    [first] = before_end(one.client)  # it is not sent to claim what it may not yet
    assert "- The lead is about to give you a role: call wait" in first and "Nobody has these files" not in first
    assert "the lead reads the change, and gives you your role" in use(one, "claim", **claim)
    assert use(one, "post", type="finding", title="The weight is squared").startswith("Posted #")  # seen as it read
    talking.daemon.progress(agents["lead"].token, {"prompt_tokens": 1, "turns": 1})  # its first: its model has loaded
    assert "Not yet" in use(one, "claim", **claim)
    agents["lead"].began -= 301
    said = use(one, "post", type="finding", title="The bin edges are open on the wrong side")
    assert "You have no role yet: claim the part" in said
    assert use(one, "post", type="question", title="Who has the bins?").startswith("Posted #")
    agents["agent-1"].model, turns = "m", {"prompt_tokens": 1, "turns": 9}
    assert talking.daemon.progress(agents["agent-1"].token, turns)["messages"][-1].endswith("with claim.")
    assert use(one, "claim", **claim) == "It is yours: The weights. Your files: fit.py. Nobody has these yet: b.py."
    assert use(one, "claim", role="the Weights", files=["fit.py"]) == (
        "You have that already: The weights. Go on with it. Nobody has these yet: b.py."
    )
    assert "You have that already: The weights." in use(one, "claim", role="Its bins", files=["./fit.py"])
    takes = [post for post in talking.daemon.hubs[talking.forum].board.latest_posts("guidance")]
    assert len(takes) == 1 and kept(talking)[0] == ("The weights", ["fit.py"])  # nobody reads it twice
    assert "Your files: fit.py, b.py." in use(one, "claim", role="the weights", files=["fit.py", "b.py"])  # one more
    assert kept(talking)[0] == ("The weights", ["fit.py", "b.py"])
    talking.give("agent-1", "The weights", ["fit.py"])
    assert use(one, "post", type="finding", title="The bin edges are open on the wrong side").startswith("Posted #")
    assert "guidance by agent-1] agent-1 takes on: The weights: fit.py" in use(two, "wait", seconds=5)
    agents["lead"].status = "waiting"  # for its turn on its model: no role comes from it
    said = use(two, "claim", role="The weights too", files=["fit.py"])
    assert "Others have that (fit.py: agent-1). Claim what nobody has: b.py." in said and kept(talking)[1] == ("", [])
    agents["lead"].status = "running"
    with pytest.raises(HubError, match="give the others their roles"):
        talking.tools("lead").client.post("/api/subagents/crew", {"claim": True, **claim})


def test_each_file_is_one_agents_until_every_file_has_one(talking):
    files = [f"src/{name}.py" for name in "abcd"]
    bare(talking, files)["lead"].began = 1.0
    give_more(talking, 1)
    one, two = talking.tools("agent-1"), talking.tools("agent-2")
    assert "Name the files" in use(one, "claim", role="Something", files=[]) and kept(talking)[0] == ("", [])
    use(one, "claim", role="The reader", files=["a.py", "./src/b.py"])  # by its last part too
    use(two, "wait", seconds=5)
    said = use(two, "claim", role="The writer", files=["src/b.py", "src/c.py"])
    assert said == (
        "It is yours: The writer. Your files: src/c.py. Leave these to who has them: src/b.py: agent-1. Nobody has these yet: src/d.py."
    )
    assert "Your files: src/d.py." in use(two, "claim", role="The tests", files=["src/d.py"])  # once done with its own
    said = use(one, "claim", role="What the writer drops", files=["src/c.py"])  # nobody lacks an owner: a second look
    assert said.startswith("It is yours") and "Every file has somebody by now (src/c.py: agent-2)" in said
    assert kept(talking) == [
        ("The reader; What the writer drops", ["src/a.py", "src/b.py", "src/c.py"]),
        ("The writer; The tests", ["src/c.py", "src/d.py"]),
    ]
    talking.end("agent-2", "")  # it ends without a report: its files and its role are nobody's
    wait_for(lambda: talking.state()["agents"][1]["ended"])
    assert "Your files: src/d.py." in use(one, "claim", role="The tests", files=["src/d.py"])
    assert "agent-1 has that role already" in use(
        talking.tools("lead"), "start_agent", role="The tests", task="Run them."
    )


def test_a_finding_that_is_there_already_is_shown_and_not_posted_again(talking):
    one, two = talking.tools("agent-1"), talking.tools("agent-2")
    body = "`fit()` in seesaw/fit.py:12 multiplies each event by weight**2, so the yields are wrong."
    first = use(one, "post", type="finding", title="The event weight is squared", body=body).split("#")[1].split(".")[0]
    posts = talking.daemon.hubs[talking.forum].board.latest_posts
    for title, text in (
        ("Yields come out too large", "See fit.py:12, the factor there."),  # the same line
        ("Each event weight is squared in fit()", "The yields are wrong, it multiplies by weight twice."),  # as words
    ):
        said = use(two, "post", type="finding", title=title, body=text)
        assert said.startswith(f"Not posted: #{first} by agent-1 says the same: The event weight is squared\n`fit()`")
        assert f"reply_to={first}" in said and f"differs_from={first}" in said
    assert len(posts("finding")) == 1
    for more in ({"reply_to": int(first)}, {"differs_from": int(first)}):
        said = use(two, "post", type="finding", title="The event weight is squared", body=body, **more)
        assert said.startswith("Posted #"), said
    assert use(two, "post", type="question", title="Is the event weight squared in fit()?").startswith("Posted #")
    said = use(one, "post", type="finding", title="The event weight is squared", body=f"{body} Again.")
    assert "by agent-2 says the same" in said  # its own is no repeat: that of the other is
    assert use(two, "post", type="finding", title="The config lacks a default", body="config.yaml:9").startswith(
        "Posted"
    )


def test_what_repeats_a_finding():
    def finding(title: str, body: str = "") -> dict[str, Any]:
        return {"title": title, "body": body}

    one = finding(
        "Symlinked folders are left out without a word", "flat_names() walks chain/names.py:44 with followlinks off"
    )
    assert shared(one, finding("Something else", "at names.py:44")) > 1.0
    assert shared(one, finding("Something else", "at names.py:45")) < ALIKE
    other = "The help text of the new option names a default that argparse never sets, see also names.py:44"
    assert shared(one, finding(other)) < ALIKE  # it names the line in passing
    assert (
        shared(one, finding("flat_names() walks past symlinked folders", "followlinks is off, without a word")) > ALIKE
    )
    assert shared(one, finding("symlinked folders")) == 0.0  # too short to tell
    assert shared(finding(""), finding("")) == 0.0


def number_of(said: str) -> int:
    """Return the number of the post that `said`, the answer of the tool post, tells of."""
    return int(said.split("#")[1].split(".")[0])


def test_each_finding_goes_to_another_agent_to_check_at_once(talking):
    store = talking.daemon.reviews.store
    change = {**store.review(talking.review)["change"], "files": ["a.py", "b.py", "c.py"]}
    store.change_review(talking.review, change=change)
    give_more(talking, 1)
    third = use(talking.tools("lead"), "start_agent", role="The build", task="Build it.", files=["c.py"])
    assert third.startswith("agent-3 starts")
    wait_for(lambda: len(talking.daemon.subagents.active()) == 4)
    talking.give("agent-1", "The weights", ["a.py"])
    talking.give("agent-2", "The callers", ["b.py"])
    agents = {agent.actor: agent for agent in talking.daemon.subagents.active()}
    lead, one, two = (talking.tools(name) for name in ("lead", "agent-1", "agent-2"))
    of_c = number_of(use(one, "post", type="finding", title="Bins overlap", body="In src/c.py the edges are shared."))
    assert agents["agent-3"].checks == [of_c] and agents["agent-2"].checks == []  # who has the file
    own = number_of(use(one, "post", type="finding", title="Cuts differ", body="a.py: its own file"))
    assert agents["agent-2"].checks == [own]  # who has the fewest
    use(one, "post", type="finding", title="More on it", reply_to=own)
    use(one, "post", type="question", title="Who has the seeds?")
    assert len(agents["agent-2"].checks + agents["agent-3"].checks) == 2  # answers and questions are nobody's to check
    heard = use(two, "wait", seconds=5)
    assert f"[#{own} finding by agent-1, for you to check] Cuts differ" in heard
    assert f"[#{of_c} finding by agent-1] Bins overlap" in heard
    assert "Check what is for you to check now, while who found it is here." in heard
    agents["agent-3"].ending = "lead asks for your report: Enough."
    for title in ("Seeds repeat", "Files leak", "Names clash", "Loops end early", "Units mix", "Logs vanish"):
        assert use(lead, "post", type="finding", title=title, body="c.py").startswith("Posted #")
    assert [len(agents[name].checks) for name in ("agent-1", "agent-2")] == [3, 3]  # the last one is one too many
    assert agents["agent-3"].checks == [of_c] and agents["lead"].checks == []  # it leaves, and the lead has them all


def test_what_an_agent_owes_comes_before_its_report_and_in_place_of_the_reminder(talking):
    agents = {agent.actor: agent for agent in talking.daemon.subagents.active()}
    lead, one, two = (talking.tools(name) for name in ("lead", "agent-1", "agent-2"))
    assert before_end(one.client) == []  # it owes nothing
    number = number_of(use(two, "post", type="finding", title="Bins overlap", body="In a.txt"))
    asked = number_of(use(two, "post", type="question", title="@agent-1 which seed?", body="In your part."))
    use(two, "post", type="question", title="Who has the seeds?")  # it names nobody
    use(two, "message", to="agent-1", text="Do the weights stay above 0?")
    settle = {"partner": "agent-2", "settle": "Whether the callers scale the weights again."}
    use(lead, "assign", name="agent-1", role="The cuts", task="Run it.", files=["a.txt"], **settle)
    assert agents["agent-1"].partner == ("agent-2", "Whether the callers scale the weights again.")
    assert "It settles with @agent-2: Whether the callers" in use(two, "wait", seconds=5)  # both hear it
    [first] = before_end(one.client)
    assert first.startswith("[forum] Not yet. Do this first:\n- Answer agent-2, with message to agent-2 and reply_to=1")
    assert "Do the weights stay above 0?" in first and f"- Check #{number} by agent-2: Bins overlap: In a.txt" in first
    assert f"- Answer #{asked} by agent-2: @agent-1 which seed?" in first and "Who has the seeds?" not in first
    assert "- Settle with agent-2, with message: Whether the callers scale the weights again." in first
    assert "give your report again, whole" in first
    used = {"prompt_tokens": 9, "turns": 9}
    [reminded] = talking.daemon.progress(agents["agent-1"].token, used)["messages"]  # a session of Claude: its hook
    assert reminded.startswith("[forum] The others wait for this from you:\n- Answer agent-2")
    use(one, "message", to="agent-2", text="They do. Do your callers scale them again?")  # its answer, and its question
    use(one, "post", type="finding", title="It holds, I ran it", reply_to=number)
    [again] = before_end(one.client)
    assert f"- Answer #{asked}" in again and again.count("\n- ") == 1  # what is left
    use(one, "post", type="finding", title="Seed 7", reply_to=asked)
    assert before_end(one.client) == []
    use(two, "post", type="question", title="@agent-1 and which bins?", reply_to=asked)  # after its answer there
    assert "which bins?" in before_end(one.client)[0]
    use(one, "post", type="finding", title="Those of the config", reply_to=asked)
    use(two, "message", to="agent-1", text="And the edges?")
    assert "And the edges?" in before_end(one.client)[0]
    talking.end("agent-2", "**Verdict:** Fine.")
    wait_for(lambda: talking.daemon.hubs[talking.forum].board.actor("agent-2")["status"] == "retired")
    assert before_end(one.client) == []  # no answer reaches it any more


def test_nobody_settles_anything_with_an_agent_that_is_gone(talking):
    lead, one = talking.tools("lead"), talking.tools("agent-1")
    settle = {"partner": "agent-2", "settle": "Which seed?"}
    use(lead, "assign", name="agent-1", role="The cuts", task="Run it.", files=["a.txt"], **settle)
    assert "Settle with agent-2" in before_end(one.client)[0]
    talking.end("agent-2", "**Verdict:** Fine.")
    wait_for(lambda: talking.daemon.hubs[talking.forum].board.actor("agent-2")["status"] == "retired")
    assert before_end(one.client) == []


def test_an_agent_with_many_long_roles_still_reports(talking):
    lead, board = talking.tools("lead"), talking.daemon.hubs[talking.forum].board
    for letter in "xyz":
        role = f"The {letter * 110}"
        assert "agent-1 has it" in use(lead, "assign", name="agent-1", role=role, task="Run it.", files=["a.txt"])
    talking.end("agent-1", "**Verdict:** Fine.")
    wait_for(lambda: board.actor("agent-1")["status"] == "retired")
    [report] = board.latest_posts("conclusion")
    assert (
        report["title"].startswith("Report: Agent 1: The weights; The xxx") and report["body"] == "**Verdict:** Fine."
    )
    assert len(report["title"]) == board.title_chars and talking.state()["status"] == "reviewing"


def test_of_two_findings_on_one_line_the_closer_one_is_shown(talking):
    one, two = talking.tools("agent-1"), talking.tools("agent-2")
    use(
        one,
        "post",
        type="finding",
        title="Units of the luminosity differ",
        body="a.txt:7 multiplies femtobarn, picobarn",
    )
    use(one, "post", type="finding", title="Variation keeps the nominal scale factor", body="a.txt:7 counts it twice")
    said = use(two, "post", type="finding", title="The variation counts the nominal factor twice", body="See a.txt:7")
    assert "says the same: Variation keeps the nominal scale factor" in said


def test_the_lead_does_not_wait_while_it_owes_its_verdict(talking):
    lead, one, two = (talking.tools(name) for name in ("lead", "agent-1", "agent-2"))
    number = number_of(use(one, "post", type="finding", title="Bins overlap"))
    use(two, "post", type="finding", title="It holds", reply_to=number)  # an answer needs no verdict
    agents = {agent.actor: agent for agent in talking.daemon.subagents.active()}
    agents["lead"].used = (9, 0, 0, 0.0, 7, 0.0)
    said = use(lead, "wait", seconds=60)
    assert agents["lead"].reminded == 7  # it is not told the same between its turns right after
    assert said.endswith(
        f"[forum] The others wait for this from you:\n- Give your verdict on #{number} by agent-1: Bins overlap\n"
        "Do it now, before you go on with anything else."
    )
    for _ in range(2):
        assert "Give your verdict" in use(lead, "wait", seconds=60)  # at once
    assert use(lead, "wait", seconds=0.1).startswith("Nothing new")  # it was told often enough
    use(two, "post", type="finding", title="I ran it too", reply_to=number)
    assert "does it go into the review?" not in use(lead, "wait", seconds=60)
    second = number_of(use(one, "post", type="finding", title="Cuts differ"))
    assert f"#{second} by agent-1" in use(lead, "wait", seconds=60)
    for answered in (number, second):
        use(lead, "post", type="finding", title="It goes in as low", reply_to=answered)
    assert use(lead, "wait", seconds=0.1).startswith("Nothing new")


def test_an_agent_is_offered_the_files_that_nobody_has_before_it_leaves(talking):
    files = [f"src/{name}.py" for name in "abcdefghijklmnop"] + ["README.md"]
    talking.daemon.reviews.store.change_review(talking.review, change={"stat": "", "files": files})
    talking.give("agent-1", "The weights", ["src/a.py"])
    one = talking.tools("agent-1")
    [first] = before_end(one.client)
    assert "- Nobody has these files of the change: src/ (15 files), README.md. A folder stands for all" in first
    assert "Your files: src/ (16 files)." in use(one, "claim", role="The rest", files=["src"])
    assert "README.md" in before_end(one.client)[0]
    assert before_end(one.client) == []  # twice is enough: the others get them too


def test_an_agent_that_leaves_checks_three_findings_that_no_other_agent_has(talking):
    agents = {agent.actor: agent for agent in talking.daemon.subagents.active()}
    lead, one, two = (talking.tools(name) for name in ("lead", "agent-1", "agent-2"))
    agents["agent-1"].checks = [0, 0, 0]  # full: what comes now is given to nobody
    titles = ["Bins overlap", "Cuts differ", "Seeds repeat", "Files leak", "Names clash"]
    number = [number_of(use(two, "post", type="finding", title=title)) for title in titles]
    agents["agent-1"].checks = []
    use(lead, "post", type="finding", title="It holds", reply_to=number[1])  # the lead's answer: that one comes last
    use(two, "post", type="finding", title="More on it", reply_to=number[2])  # by its author: no check
    use(one, "post", type="finding", title="I see it too", reply_to=number[0])  # it counts
    [first] = before_end(one.client)
    assert agents["agent-1"].checks == number[2:4] and "Seeds repeat" in first and "Bins overlap" not in first
    agents["agent-1"].checks += [0]
    late = number_of(use(two, "post", type="finding", title="Late one"))
    for answered in number[2:4]:
        use(one, "post", type="finding", title="It holds, I ran it", reply_to=answered)
    assert before_end(one.client) == [] and late not in agents["agent-1"].checks  # after it wanted to go
    assert before_end(two.client) == [] and before_end(lead.client) == []  # its own alone, and the lead
    agents["agent-2"].leaving, agents["agent-1"].checks = False, []
    three = [number_of(use(lead, "post", type="finding", title=title)) for title in ("One bug", "Two bugs")]
    assert set(agents["agent-1"].checks) | set(agents["agent-2"].checks) >= set(three)
    assert not set(agents["agent-1"].checks) & set(agents["agent-2"].checks)  # no two get the same


def test_when_an_agent_may_leave_without_a_check(talking):
    agents = {agent.actor: agent for agent in talking.daemon.subagents.active()}
    lead, one = talking.tools("lead"), talking.tools("agent-1")
    board, agent = talking.daemon.hubs[talking.forum].board, agents["agent-1"]
    use(lead, "post", type="finding", title="Bins overlap", body="a.txt")
    for _ in range(3):  # some models only write their report again
        assert "Bins overlap" in before_end(one.client)[0]
    assert before_end(one.client) == []
    agent.held, agent.ending = 0, "lead asks for your report: Enough."
    assert before_end(one.client) == []
    agent.ending = ""
    assert len(before_end(one.client)) == 1
    board.set("started", str(time.time() - 85 * 60))  # the time of the review runs out
    assert before_end(one.client) == []
    board.set("started", str(time.time()))
    board.set("checks", "0")
    agent.checks, agent.leaving = [], False
    use(lead, "post", type="finding", title="Cuts differ", body="a.txt")
    assert before_end(one.client) == [] and agent.checks == []
    talking.daemon.hubs.pop(talking.forum).stop()  # and with its forum gone, it hears an error and goes
    assert before_end(one.client) == []


def test_a_claude_session_is_held_back_by_its_stop_hook(talking):
    def stop() -> str:
        """Return what the hook of agent-1 says as its session is about to end."""
        env = {**os.environ, "F9_AI_TOKEN": one.client.token, API_VARIABLE: talking.url, "PYTHONPATH": str(ROOT)}
        done = subprocess.run(["sh", "-c", subagent_module.HOLD], env=env, capture_output=True, text=True, check=True)
        return done.stdout

    one = talking.tools("agent-1")
    assert stop() == ""
    use(talking.tools("lead"), "post", type="finding", title="Bins overlap", body="a.txt")
    said = json.loads(stop())
    assert said["decision"] == "block" and "Bins overlap" in said["reason"]
