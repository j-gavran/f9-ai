import json
import threading
import time

import pytest
from test_crew import ROLES, add_task, make_swarm
from test_teamwork import Direct, number

from f9_swarm.agents.model import Reply, ToolCall
from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.compute import hosts
from f9_swarm.compute.hosts import HostState
from f9_swarm.swarm import member
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.client import HubClient
from f9_swarm.swarm.hub import Hub
from f9_swarm.swarm.powers import Actor, Forbidden
from f9_swarm.swarm.tools import SwarmTools

W1, W2, W3 = Actor("worker-1", "member"), Actor("worker-2", "member"), Actor("worker-3", "member")


@pytest.fixture
def crew(config_file, tmp_path, monkeypatch):
    """Return a hub with three workers that change files, and a reviewer."""
    roles = {**ROLES, "worker": {"mode": "full", "task_tokens": 1000, "task_minutes": 30}}
    hub = make_swarm(config_file, tmp_path, monkeypatch, roles, {"worker": ("claude", 3), "reviewer": ("small", 1)})
    yield hub
    hub.board.close()


def vote(hub, actor, post, value):
    return Direct(hub, actor).post(f"/api/posts/{post}/vote", {"value": value})


def working(hub, title):
    """Add a task, start it, and return it with its agent."""
    task = add_task(hub, title)
    hub.crew.schedule()
    return task, Actor(hub.board.get_task(task)["assignee"], "member")


def test_agents_vote_on_the_posts_of_others_and_their_authors_hear_it(crew):
    finding = crew.post(W1, {"type": "finding", "title": "The loss is NaN at epoch 3"})
    noise = crew.post(W1, {"type": "finding", "title": "Looking around"})
    assert vote(crew, W2, finding, "up") == {"up": 1, "down": 0}
    vote(crew, W3, finding, "up")
    vote(crew, W2, noise, "down")
    with pytest.raises(BoardError, match="Vote on the posts of others, not on your own"):
        vote(crew, W1, finding, "up")
    with pytest.raises(BoardError, match=f"You voted on #{finding} already"):
        vote(crew, W2, finding, "down")
    with pytest.raises(BoardError, match="A vote is up or down, not 'sideways'"):
        vote(crew, W3, noise, "sideways")
    with pytest.raises(Forbidden):
        vote(crew, Actor("viewer", "viewer"), noise, "down")
    for actor in crew.board.actors():
        if actor["rank"] == "user":
            vote(crew, Actor(actor["name"], "user"), noise, "down")  # the owner votes on the website
    assert crew.board.actor("worker-1")["score"] == 0.5 + 0.5 - 0.5 - 0.5
    root = crew.board.thread(noise)[0]
    assert (root["ups"], root["downs"]) == (0, 2)
    news = crew.crew.standing_news("worker-1")
    assert news == [f"[votes on your #{finding}: 2 up, 0 down]", f"[votes on your #{noise}: 0 up, 2 down]"]  # even
    assert crew.crew.standing_news("worker-1") == []  # heard once
    vote(crew, W3, noise, "down")
    assert crew.crew.standing_news("worker-1") == [
        f"[votes on your #{noise}: 0 up, 1 down]",
        "[hub] Your posts of the last hour got more votes down than up (-1): post less, and only what others can use.",
        "[hub] You moved down to rank 4 of 4 on the leaderboard.",
    ]


def test_every_agent_reads_the_leaderboard_and_hears_its_rank_move(crew):
    task, agent = working(crew, "Find where the loss becomes NaN")
    crew.crew.standing_news(agent.name)  # where it stands now: the ties of score 0 are in the order of names
    others = []
    for actor in (W3, W2, W1):
        if actor != agent:
            others.append(actor)  # others[0] is after the agent by name, so it passes the agent
    good = crew.post(others[0], {"type": "finding", "title": "The loss is NaN at epoch 3"})
    vote(crew, agent, good, "up")
    vote(crew, others[1], good, "up")
    leaders = crew.board.leaderboard()
    assert leaders[0]["name"] == others[0].name and leaders[0]["rank"] == 1 and len(leaders) == 4
    assert (leaders[0]["ups"], leaders[0]["posts"]) == (2, 1)
    tools = SwarmTools(crew.directory, "read", ToolsConfig(), Direct(crew, agent), crew.board.get_task(task))
    board = tools.call("leaderboard", "{}")
    assert board.startswith(f"1. {others[0].name} (worker on claude): score 1, 2 up and 0 down on its 1 posts")
    assert f"{agent.name} (worker on claude)" in board and board.count("<- you") == 1
    rank = 0
    for leader in leaders:
        if leader["name"] == agent.name:
            rank = leader["rank"]
    assert f"rank {rank} of 4 on the leaderboard. Aim to rank as high as you can" in crew.crew.digest(agent, task)
    assert f"[hub] You moved down to rank {rank} of 4 on the leaderboard." in crew.crew.standing_news(agent.name)


def test_an_agent_that_works_without_posting_is_told_to_share_unless_voted_down(crew):
    task, agent = working(crew, "Find where the loss becomes NaN")

    def nudged(turns):
        news = crew.crew.heartbeat(agent, {"task": task, "turns": turns})["messages"]
        return [line for line in news if "without a post" in line]

    assert nudged(4) == []
    assert nudged(5) == [
        "[hub] You worked 5 turns without a post. Share what you found so far that others can use, as a finding, "
        "or reply to the news."
    ]
    finding = crew.post(agent, {"type": "finding", "title": "The loss is NaN at epoch 3", "task": task})
    assert nudged(6) == [] and nudged(10) == []  # it counts from the post
    assert nudged(11) != []
    for actor in (W1, W2, W3):
        if actor != agent:
            vote(crew, actor, finding, "down")
    assert nudged(16) == []  # voted down: it backs off


def test_a_worker_splits_its_task_into_a_few_subtasks_for_others(crew):
    task, agent = working(crew, "Fix the three bugs")
    tools = SwarmTools(crew.directory, "full", ToolsConfig(), Direct(crew, agent), crew.board.get_task(task))
    sub = crew.board.get_task(
        number(tools.call("split_task", json.dumps({"title": "Fix is_leap", "detail": "Tests pass"})))
    )
    assert (sub["parent"], sub["role"], sub["created_by"], sub["kind"]) == (task, "worker", agent.name, "work")
    for title in ("Fix discount", "Fix slug"):
        tools.call("split_task", json.dumps({"title": title, "detail": "Tests pass"}))
    with pytest.raises(BoardError, match="Your task has 3 subtasks, as many as it may"):  # over HTTP, an Error: line
        tools.call("split_task", json.dumps({"title": "More", "detail": "x"}))
    with pytest.raises(BoardError, match="Split only the task you work on"):
        Direct(crew, agent).post("/api/tasks", {"title": "Another job", "role": "worker", "parent": task + 99})
    review = SwarmTools(
        crew.directory, "read", ToolsConfig(), Direct(crew, agent), {**crew.board.get_task(task), "kind": "review"}
    )
    assert "split_task" not in json.dumps(review.schemas())  # only work is split


def test_an_idle_agent_gets_a_round_on_the_new_posts_of_others(crew):
    finding = crew.post(W1, {"type": "finding", "title": "The loss is NaN at epoch 3"})
    question = crew.post(W2, {"type": "question", "title": "Which optimizer runs?"})
    crew.crew.check_discussion()
    rounds = {}
    for task in crew.board.tasks():
        if task["kind"] == "discuss":
            rounds[task["assignee"]] = task
    assert set(rounds) == {"worker-1", "worker-2", "worker-3", "reviewer-1"}
    assert (
        f"#{question} [question]" in rounds["worker-1"]["detail"] and f"#{finding} " not in rounds["worker-1"]["detail"]
    )
    assert rounds["worker-3"]["priority"] == 3 and "vote on it" in rounds["worker-3"]["detail"]
    crew.crew.check_discussion()
    assert len([task for task in crew.board.tasks() if task["kind"] == "discuss"]) == 4  # one at a time
    crew.crew.schedule()
    round_task = rounds["worker-3"]["id"]
    assert crew.board.get_task(round_task)["status"] == "working"
    vote(crew, W3, finding, "up")
    done = crew.crew.report(W3, {"task": round_task, "outcome": "done", "body": "Voted #1 up."}, crew.post)
    assert done == {"post": None, "status": "done"}  # the votes and replies are the round's work
    assert crew.crew.budget("worker-3", "discuss")["tokens"] == crew.crew.budget("worker-3")["tokens"] // 4
    crew.board.set("discussed:worker-3", "1")  # as if its round was long ago
    crew.crew.check_discussion()
    again = [task for task in crew.board.tasks() if task["kind"] == "discuss" and task["status"] == "assigned"]
    assert [task["assignee"] for task in again if task["assignee"] == "worker-3"] == ["worker-3"]
    for task in again:
        if task["assignee"] == "worker-3":
            assert f"#{question} " in task["detail"] and f"#{finding} " not in task["detail"]  # it voted on it
    crew.settings.discuss_minutes = 0
    crew.board.set("discussed:worker-3", "1")
    crew.post(W1, {"type": "finding", "title": "Another finding"})
    before = len(crew.board.tasks())
    crew.crew.check_discussion()
    assert len(crew.board.tasks()) == before


class RoundModel:
    """A model on a round on the board: it votes on a post and answers it, then reports."""

    n_ctx = 32768

    def __init__(self, post):
        self.post = post
        self.turn = 0
        self.tools: list[str] = []

    def chat(self, messages, tools, think=True, max_tokens=None):
        self.turn += 1
        if self.turn == 1:
            for tool in tools:
                self.tools.append(tool["function"]["name"])
            reply = {"type": "finding", "title": "Adam, by train.py:12", "reply_to": self.post}
            return Reply(
                tool_calls=[
                    ToolCall("c1", "vote", json.dumps({"post": self.post, "vote": "up"})),
                    ToolCall("c2", "post", json.dumps(reply)),
                ],
                prompt_tokens=400,
            )
        if self.turn == 2:
            return Reply(tool_calls=[ToolCall("c3", "report", '{"body": "Voted up and answered."}')], prompt_tokens=500)
        return Reply(content="Done.", prompt_tokens=600)


def test_a_round_on_the_board_only_reads_files_and_leaves_votes_and_replies(crew, monkeypatch):
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="no ssh in tests"))
    monkeypatch.setattr(Hub, "meter", lambda hub: None)
    question = crew.post(W2, {"type": "question", "title": "Which optimizer runs?"})
    model = RoundModel(question)
    monkeypatch.setattr(member, "connect", lambda *args: model)
    server = threading.Thread(target=crew.run, daemon=True)
    server.start()
    deadline = time.monotonic() + 5
    while not (crew.directory / "hub.json").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        crew.crew.hire("admin", "worker", "m", name="local-1")  # on a local model, which `connect` serves
        task = crew.board.add_task("hub", "Vote on and answer the new posts of others", f"- #{question}", role="worker",
                                   priority=3, kind="discuss", assignee="local-1")  # fmt: skip
        deadline = time.monotonic() + 5
        while crew.board.get_task(task)["status"] != "working" and time.monotonic() < deadline:
            time.sleep(0.05)
        client = HubClient(json.loads((crew.directory / "hub.json").read_text())["port"], crew.board.token("local-1"))
        assert member.work(crew.config, crew.directory, client, task, "m") == 0
        assert "write_file" not in model.tools and "bash" not in model.tools and "vote" in model.tools
        done = crew.board.get_task(task)
        assert (done["status"], done["result"]) == ("done", None)
        assert crew.board.votes_on(question) == {"up": 1, "down": 0}
        answer = crew.board.thread(question)[1]
        assert (answer["author"], answer["parent"], answer["title"]) == ("local-1", question, "Adam, by train.py:12")
        run = json.loads((crew.directory / "runs" / f"{done['run']}.json").read_text())
        assert run["mode"] == "read"
    finally:
        crew.stop()
        server.join(timeout=15)
