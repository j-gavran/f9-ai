import json
import threading
import time
from types import SimpleNamespace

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
ADMIN = Actor("admin", "admin")
DEPUTY = {"deputy": {"kinds": ["decide", "moderate"], "rank": "staff", "mode": "read"}}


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


def test_agents_vote_on_the_posts_of_others_for_the_record_and_their_authors_hear_nothing(crew):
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
    assert crew.board.actor("worker-1")["score"] == 1 + 1 - 1 - 1  # a vote is a point
    root = crew.board.thread(noise)[0]
    assert (root["ups"], root["downs"]) == (0, 2)
    vote(crew, W3, noise, "down")
    task = add_task(crew, "Find the NaN")
    crew.crew.schedule()
    worker = crew.board.get_task(task)["assignee"]
    news = crew.crew.heartbeat(Actor(worker, "member"), {"task": task, "turns": 1})["messages"]
    assert not any("vote" in line or "rank" in line or "post less" in line for line in news)


def test_the_deputy_reads_the_leaderboard_and_the_agents_do_not(crew):
    task, agent = working(crew, "Find where the loss becomes NaN")
    good = crew.post(W1 if agent != W1 else W2, {"type": "finding", "title": "The loss is NaN at epoch 3"})
    vote(crew, W3 if agent != W3 else W2, good, "up")
    tools = SwarmTools(crew.directory, "read", ToolsConfig(), Direct(crew, agent), crew.board.get_task(task))
    names = {schema["function"]["name"] for schema in tools.schemas()}
    assert "leaderboard" not in names and "appeal" not in names
    digest = crew.crew.digest(agent, task)
    assert "leaderboard" not in digest and "standing" not in digest and "score" not in digest
    for kind in ("moderate", "decide"):
        staff = SwarmTools(
            crew.directory, "none", ToolsConfig(), Direct(crew, Actor("moderator-1", "staff")),
            {**crew.board.get_task(task), "role_kinds": [kind]},
        )  # fmt: skip
        assert "leaderboard" in {schema["function"]["name"] for schema in staff.schemas()}
        board = staff.call("leaderboard", "{}")
        assert board.startswith("1. ") and "score 1, 1 up and 0 down on its 1 posts" in board
    with pytest.raises(Forbidden, match="The leaderboard is for the staff"):
        Direct(crew, agent).get("/api/leaderboard")


def test_an_agent_that_works_without_posting_is_told_to_share_whatever_the_votes(crew):
    task, agent = working(crew, "Find where the loss becomes NaN")

    def nudged(turns):
        news = crew.crew.heartbeat(agent, {"task": task, "turns": turns})["messages"]
        return [line for line in news if "without a post" in line]

    assert nudged(4) == []
    assert nudged(5) == [
        "[hub] 5 turns without a post: check in with the team. Post as a finding what you established that others "
        "may lack, the result in plain words in its title and the evidence in its body; and if you need something, "
        "say what and from whom, with @name. With nothing new, go on: post no notes of progress."
    ]
    finding = crew.post(agent, {"type": "finding", "title": "The loss is NaN at epoch 3", "task": task})
    assert nudged(6) == [] and nudged(10) == []  # it counts from the post
    assert nudged(11) != []
    for actor in (W1, W2, W3):
        if actor != agent:
            vote(crew, actor, finding, "down")
    assert nudged(16) != []  # votes change nothing for it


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


def test_the_admin_calls_a_round_on_the_new_posts_of_others_and_the_board_counts_them(crew):
    finding = crew.post(W1, {"type": "finding", "title": "The loss is NaN at epoch 3"})
    question = crew.post(W2, {"type": "question", "title": "Which optimizer runs?"})
    crew.tick()
    assert not [task for task in crew.board.tasks() if task["kind"] == "discuss"]  # only when called
    assert crew.state()["round"] == 0
    assert crew.voting_round(ADMIN) == {"round": 1, "agents": ["worker-1", "worker-2", "worker-3", "reviewer-1"]}
    rounds = {}
    for task in crew.board.tasks():
        if task["kind"] == "discuss":
            rounds[task["assignee"]] = task
    assert (
        f"#{question} [question]" in rounds["worker-1"]["detail"] and f"#{finding} " not in rounds["worker-1"]["detail"]
    )
    assert rounds["worker-3"]["priority"] == 3 and "vote on it" in rounds["worker-3"]["detail"]
    assert rounds["worker-3"]["title"] == "Round 1: vote on and answer the new posts of others"
    assert crew.voting_round(ADMIN) == {"round": 1, "agents": []}  # one at a time: a round nobody gets counts not
    assert crew.state()["round"] == 1 and "Round 1: worker-1" in crew.board.events("swarm")[-1]["reason"]
    with pytest.raises(Forbidden, match="the Admin and the deputy call them"):
        crew.voting_round(W1)
    crew.crew.schedule()
    round_task = rounds["worker-3"]["id"]
    assert crew.board.get_task(round_task)["status"] == "working"
    vote(crew, W3, finding, "up")
    done = crew.crew.report(W3, {"task": round_task, "outcome": "done", "body": "Voted #1 up."}, crew.post)
    assert done == {"post": None, "status": "done"}  # the votes and replies are the round's work
    assert crew.crew.budget("worker-3", "discuss")["tokens"] == crew.crew.budget("worker-3")["tokens"] // 4
    crew.board.set("discussed:worker-3", "1")  # as if its round was long ago
    assert crew.voting_round(ADMIN) == {"round": 2, "agents": ["worker-3"]}  # the others are on theirs
    [again] = [task for task in crew.board.tasks() if task["kind"] == "discuss" and task["status"] == "assigned"]
    assert f"#{question} " in again["detail"] and f"#{finding} " not in again["detail"]  # it voted on it
    assert "A post that only confirms another is noise: your vote up says it holds." in again["detail"]


def test_the_hub_calls_a_round_by_itself_once_enough_new_posts_of_others_came(crew, monkeypatch):
    monkeypatch.setattr(crew.crew.settings, "round_posts", 3)

    def tick():
        crew.crew._round_checked = 0.0  # as if half a minute went by
        crew.crew.auto_round()

    def rounds():
        return [task for task in crew.board.tasks() if task["kind"] == "discuss"]

    crew.post(W1, {"type": "finding", "title": "The loss is NaN at epoch 3"})
    crew.post(W2, {"type": "question", "title": "Which optimizer runs?"})
    tick()
    assert not rounds() and crew.state()["round"] == 0  # two new posts: not yet
    crew.post(W2, {"type": "proposal", "title": "Clamp p before the log"})
    crew.crew.auto_round()
    assert not rounds()  # it counts every half minute
    crew.crew._round_checked = 0.0
    crew.tick()  # the hub's round counts them
    assert crew.state()["round"] == 1 and {task["assignee"] for task in rounds()} == {
        "worker-1", "worker-2", "worker-3", "reviewer-1"}  # fmt: skip
    [event] = [event for event in crew.board.events("swarm") if event["kind"] == "round"]
    assert (event["actor"], event["reason"].split(":")[0]) == ("hub", "Round 1, after 3 new posts")

    def finish_rounds():
        for task in rounds():
            crew.board.update_task(task["id"], status="done")
            crew.board.set_task(task["assignee"], None)
            crew.board.set(f"discussed:{task['assignee']}", "1")  # as if their rounds were long ago

    finish_rounds()
    tick()
    assert crew.state()["round"] == 1  # idle again, but no new post since the round: the count starts again
    for index in range(3):
        crew.post(W1, {"type": "finding", "title": f"More evidence {index}"})
    tick()
    assert crew.state()["round"] == 2
    for index in range(3):
        crew.post(W1, {"type": "finding", "title": f"Still more {index}"})
    tick()
    assert crew.state()["round"] == 2  # the others are on their rounds, and its own posts are no round for worker-1
    finish_rounds()
    tick()
    assert crew.state()["round"] == 3  # tried again, now that agents are idle
    finish_rounds()
    monkeypatch.setattr(crew.crew.settings, "round_posts", 0)  # only when called, though agents are idle
    for index in range(5):
        crew.post(W2, {"type": "finding", "title": f"Yet more {index}"})
    tick()
    assert crew.state()["round"] == 3


def test_a_round_gives_a_post_to_a_few_agents_whose_last_round_is_oldest_first(crew, monkeypatch):
    monkeypatch.setattr(crew.crew.settings, "round_voters", 2)
    finding = crew.post(W1, {"type": "finding", "title": "The loss is NaN at epoch 3"})
    question = crew.post(W1, {"type": "question", "title": "Which optimizer runs?"})
    crew.vote(W2, question, 1)  # a vote counts as one of its voters
    note = crew.board.post("hub", "question", "How is job t9 doing? Its log has not grown for 31 min")
    crew.board.set("discussed:worker-2", "1")  # worker-2 had a round; worker-3 and reviewer-1 none yet

    def handed():
        return {task["assignee"]: task["detail"] for task in crew.board.tasks() if task["kind"] == "discuss"}

    assert crew.crew.voting_round() == (1, ["worker-3", "reviewer-1"])
    assert f"- #{finding} [finding]" in handed()["worker-3"] and f"- #{question} [question]" in handed()["worker-3"]
    assert f"- #{finding} [finding]" in handed()["reviewer-1"] and f"#{question}" not in handed()["reviewer-1"]
    assert not any(f"#{note}" in detail for detail in handed().values())  # the hub's notes are no one's to vote on
    proposal = crew.post(W2, {"type": "proposal", "title": "Clamp p before the log"})
    assert crew.crew.voting_round() == (2, ["worker-1"])  # the rounds under way have the finding twice
    assert f"- #{proposal} [proposal]" in handed()["worker-1"] and f"#{finding}" not in handed()["worker-1"]


def test_the_deputy_calls_a_round_with_its_tool(config_file, tmp_path, monkeypatch):
    hub = make_swarm(
        config_file, tmp_path, monkeypatch, {**ROLES, **DEPUTY}, {"worker": ("claude", 2), "deputy": ("small", 1)}
    )
    try:
        finding = hub.post(W1, {"type": "finding", "title": "The loss is NaN at epoch 3"})
        decide = hub.board.add_task("hub", f"Decide #{finding}", role="deputy", kind="decide", post=finding)
        task = {**hub.board.get_task(decide), "role_kinds": ["decide", "moderate"]}  # as the hub gives it
        tools = SwarmTools(hub.directory, "read", ToolsConfig(), Direct(hub, Actor("deputy-1", "staff")), task)
        assert "round" in {schema["function"]["name"] for schema in tools.schemas()}
        assert tools.call("round", "{}") == "Round 1 goes to worker-2."  # worker-1 wrote the only post
        assert tools.call("round", "{}") == "No round: no idle agent has new posts of others to vote on."
        assert hub.state()["round"] == 1
    finally:
        hub.board.close()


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


def test_votes_are_on_findings_questions_proposals_blockers_and_actions(crew):
    conclusion = crew.board.post("worker-1", "conclusion", "The clamp fixes the NaN")
    with pytest.raises(BoardError, match=f"#{conclusion} is a conclusion: votes are on a finding, question"):
        vote(crew, W2, conclusion, "up")  # its reviews and the Admin judge it
    action = crew.post(W1, {"type": "action", "title": "Reran the training with the clamp"})
    assert vote(crew, W2, action, "up") == {"up": 1, "down": 0}
    assert crew.state()["voted_types"] == ["finding", "question", "proposal", "blocker", "action"]  # for the page
    with pytest.raises(Forbidden, match="A reply is a post of one of these types with reply_to"):
        crew.post(W2, {"type": "reply", "title": "Agreed", "reply_to": action})


def test_the_silence_count_starts_again_with_a_new_attempt(crew):
    task, agent = working(crew, "Find where the loss becomes NaN")

    def nudged(turns):
        news = crew.crew.heartbeat(agent, {"task": task, "turns": turns})["messages"]
        return [line for line in news if "without a post" in line]

    crew.post(agent, {"type": "finding", "title": "The loss is NaN at epoch 3", "task": task})
    assert nudged(8) == [] and nudged(13) != []
    # A retry counts its turns from 0, not from the post of the attempt before.
    assert nudged(2) == [] and nudged(3) == []
    assert nudged(7) == [
        "[hub] 5 turns without a post: check in with the team. Post as a finding what you established that others "
        "may lack, the result in plain words in its title and the evidence in its body; and if you need something, "
        "say what and from whom, with @name. With nothing new, go on: post no notes of progress."
    ]


def start_round(hub, name, role):
    """Start a round on the board for agent `name`, and return it."""
    task = hub.board.add_task(
        "hub", "Vote on and answer the new posts of others", "- #1", role=role, priority=3, kind="discuss",
        assignee=name,
    )  # fmt: skip
    hub.crew.schedule()
    assert hub.board.get_task(task)["status"] == "working"
    return task


def test_a_round_on_the_board_gives_way_to_a_task_of_its_role(crew):
    other_round = start_round(crew, "reviewer-1", "reviewer")
    round_task = start_round(crew, "worker-3", "worker")
    first, second = add_task(crew, "Fix the loss"), add_task(crew, "Fix the loader")
    crew.crew.schedule()
    assert crew.board.get_task(round_task)["status"] == "working"  # an idle agent took each task
    third = add_task(crew, "Fix the optimizer")
    crew.crew.schedule()  # no worker is idle: the round ends
    assert crew.board.get_task(round_task)["status"] == "cancelled"
    assert crew.board.get_task(third)["status"] == "open"
    assert crew.board.get_task(other_round)["status"] == "working"  # a reviewer, on a model no worker needs
    answer = crew.crew.heartbeat(Actor("worker-3", "member"), {"task": round_task, "turns": 2})
    assert (answer["stop"], answer["cancelled"]) == ("Your task was cancelled.", True)  # it stops without a report
    assert f"Round task t{round_task} ends: a task of the workers waits." in json.dumps(crew.board.events())
    crew.crew.executor._processes[f"t{round_task}"].code = 0  # its process ends
    crew.crew.check()
    crew.crew.schedule()
    assert (crew.board.get_task(third)["status"], crew.board.get_task(third)["assignee"]) == ("working", "worker-3")
    assert {crew.board.get_task(first)["assignee"], crew.board.get_task(second)["assignee"]} == {"worker-1", "worker-2"}
    # A task the Admin gave the reviewer itself ends its round too.
    mine = crew.add_task(Actor("admin", "admin"), {"title": "Check #3", "role": "reviewer", "to": "reviewer-1"})
    crew.crew.schedule()
    assert crew.board.get_task(other_round)["status"] == "cancelled"
    assert crew.board.get_task(mine)["status"] == "assigned"  # it starts once the round's process ends


def test_a_round_on_the_board_gives_way_when_it_holds_the_slot_a_task_needs(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("small", 1), "reviewer": ("small", 1)})
    try:
        round_task = start_round(hub, "reviewer-1", "reviewer")  # on the one slot of small
        task = add_task(hub, "Fix the loss")
        hub.crew.schedule()  # worker-1 is idle, but its model has no free slot
        assert hub.board.get_task(round_task)["status"] == "cancelled"
        hub.crew.executor._processes[f"t{round_task}"].code = 0
        hub.crew.check()
        hub.crew.schedule()
        assert (hub.board.get_task(task)["status"], hub.board.get_task(task)["assignee"]) == ("working", "worker-1")
    finally:
        hub.board.close()


def test_what_a_round_posts_is_not_what_the_next_round_votes_on(crew):
    task = crew.board.add_task("hub", "Round 1: vote on and answer", role="worker", kind="discuss")
    crew.post(W1, {"type": "finding", "title": "Confirmed: the fix holds", "task": task})  # posted in a round
    assert crew.crew.voting_round() == (0, [])
    assert [found["id"] for found in crew.board.tasks() if found["kind"] == "discuss"] == [task]  # no new round
    finding = crew.post(W2, {"type": "finding", "title": "The loss is NaN at epoch 3"})  # posted by work
    assert crew.crew.voting_round()[0] == 1
    rounds = [found for found in crew.board.tasks() if found["kind"] == "discuss" and found["id"] != task]
    assert rounds and all(
        f"#{finding} " in found["detail"] and "Confirmed #3" not in found["detail"] for found in rounds
    )


def test_a_round_or_an_answer_gets_a_few_turns():
    spec = SimpleNamespace(max_turns=40)
    assert [member.max_turns({"kind": kind}, spec) for kind in ("discuss", "reply", "work")] == [8, 8, 40]
    assert member.max_turns({"kind": "discuss"}, SimpleNamespace(max_turns=5)) == 5  # never more than the role's
