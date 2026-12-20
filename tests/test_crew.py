import getpass
import json
import subprocess
import threading
import time
from typing import ClassVar

import pytest

from f9_ai.agents.model import Reply, ToolCall
from f9_ai.compute import hosts
from f9_ai.compute.hosts import HostState
from f9_ai.config import load_config
from f9_ai.swarm import branches, lifecycle, member
from f9_ai.swarm import executor as executor_module
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.hub import Hub, NotFound, crew_of, kept_crew, route
from f9_ai.swarm.powers import Actor, Forbidden
from f9_ai.swarm.quota import LIMIT_EXIT
from f9_ai.swarm.tools import render

ADMIN = Actor("admin", "admin")
CREW = {"admin": {"model": "claude"}, "models": ["local", "claude"]}  # the Admin on Claude, agents on every model


class FakeProcess:
    """Stand-in for the process of a task: records how it was started, and exits when told."""

    started: ClassVar[list["FakeProcess"]] = []

    def __init__(self, command, env, **kwargs):
        self.command = command
        self.env = env
        self.code = None
        FakeProcess.started.append(self)

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    def kill(self):
        self.code = -9

    def wait(self, timeout=None):
        return self.code


class Direct:
    """A client of the hub that calls its routes directly, as `actor`; with no daemon, so with no service to relay."""

    def __init__(self, hub, actor):
        self.hub = hub
        self.actor = actor

    def get(self, path, **query):
        if path.startswith("/api/relay/"):  # the daemon's, which relays ATLAS Search and the rest: no hub has them
            return {"tools": {}}
        return route(self.hub, self.actor, "GET", path, query, {})

    def post(self, path, data, timeout=None):  # in this process: no time to wait for
        return route(self.hub, self.actor, "POST", path, {}, data)


def end_processes():
    """End the fake processes of the tasks, as the process of a task ends after its report."""
    for process in FakeProcess.started:
        if process.code is None:
            process.code = 0


def make_swarm(config_file, tmp_path, monkeypatch, crew=None, **changes):
    """Return a hub, not serving, of a running swarm with its goal, whose Admin starts agents on the models of
    `crew`, by default every local model and Claude; with the keys of the config that `changes` gives. The processes
    of the tasks are fakes.
    """
    FakeProcess.started = []
    monkeypatch.setattr(executor_module, "popen", FakeProcess)  # only the agents': git and the rest run for real
    swarm = {"dir": str(tmp_path / "swarms"), **changes.pop("swarm", {})}
    path = config_file(crew=crew or CREW, swarm=swarm, **changes)
    config = load_config(path)
    directory = lifecycle.create(config.swarm, "Find the NaN", tmp_path, 5.0, 10.0)
    hub = Hub(config, directory, path)
    hub.board.set("status", "running")
    hub.set_goal(ADMIN, "Find the NaN")
    return hub


@pytest.fixture
def swarm(config_file, tmp_path, monkeypatch):
    """Return the hub of a running swarm whose agents' processes are fakes."""
    hub = make_swarm(config_file, tmp_path, monkeypatch)
    yield hub
    hub.board.close()


def start(hub, title="Find where the loss turns NaN", model="m", **fields):
    """Start an agent on a task as the Admin, named after the task's title unless `fields` name it; return the task."""
    data = {
        "name": "-".join(title.lower().split())[:32], "title": title, "task": f"{title}.", "model": model, **fields,
    }  # fmt: skip
    return Direct(hub, ADMIN).post("/api/start", data)["task"]


def agent_of(hub, task_id):
    """Return the agent of task `task_id`, as the hub sees it."""
    return Actor(hub.board.get_task(task_id)["assignee"], "agent")


def reporting(hub):
    """Return how the hub posts an agent's report, as its route gives it to the crew."""
    return lambda actor, fields: hub.post(actor, fields, report=True)


def finish(hub, task_id, outcome="done", **fields):
    """Report task `task_id` as its agent; its process then ends, as a member's does after its report."""
    data = {"task": task_id, "outcome": outcome, "title": fields.pop("title", "Clamp p"), "body": "Checked.", **fields}
    answer = hub.crew.report(agent_of(hub, task_id), data, reporting(hub))
    for process in FakeProcess.started:
        if process.command[4] == str(task_id) and process.code is None:
            process.code = 0
    return answer


def beat(hub, name, task):
    """Return the news that agent `name` hears at its next turn on `task`."""
    return hub.crew.heartbeat(Actor(name, "agent"), {"task": task, "turns": 1})["messages"]


class Scripted:
    """A model that makes the tool calls of `script`, one turn each, then replies; it keeps what it was sent."""

    n_ctx = 32768

    def __init__(self, script):
        self.script = list(script)
        self.seen = []
        self.tools: dict[str, dict] = {}

    def chat(self, messages, tools, think=True, max_tokens=None, calls=True):
        self.seen.append([dict(message) for message in messages])
        if not self.tools:  # those of its task: its last turn may have none
            self.tools = {spec["function"]["name"]: spec["function"] for spec in tools}
        if not self.script:
            return Reply(content="Done.", prompt_tokens=100, completion_tokens=2)
        name, arguments = self.script.pop(0)
        call = ToolCall(f"c{len(self.seen)}", name, json.dumps(arguments))
        return Reply(tool_calls=[call], prompt_tokens=100, completion_tokens=10)


def test_each_agent_starts_its_task_once_a_slot_of_its_model_is_free(swarm):
    first, second, third = (start(swarm, title) for title in ("Read batch 1", "Read batch 2", "Read batch 3"))
    assert swarm.crew.schedule() == [first, second]  # m has one slot on each of its two hosts
    task = swarm.board.get_task(first)
    assert (task["status"], task["assignee"], task["model"], task["attempts"]) == ("working", "read-batch-1", "m", 1)
    assert swarm.board.actor("read-batch-1")["task"] == first
    process = FakeProcess.started[0]
    assert process.command[2:5] == ["f9_ai.swarm.member", str(swarm.directory), str(first)]
    assert process.env["F9_AI_TOKEN"] == swarm.board.token("read-batch-1")
    assert swarm.board.get_task(third)["status"] == "assigned"
    assert swarm.crew.schedule() == []  # no free slot
    finish(swarm, first)
    assert swarm.crew.schedule() == [third]  # its slot is free again
    assert next(event["reason"] for event in swarm.board.events() if event["kind"] == "run") == (
        "read-batch-3 starts run 1 of it on m."
    )  # for the timeline


def test_a_task_waits_for_the_process_of_its_last_run_to_end(swarm):
    task = start(swarm)
    swarm.crew.schedule()
    finish_stopped = {"task": task, "outcome": "blocked", "title": "Half done", "body": "x is next.", "stopped": True}
    swarm.crew.report(agent_of(swarm, task), finish_stopped, reporting(swarm))
    assert swarm.board.get_task(task)["status"] == "assigned"  # its agent goes on in its next run
    swarm.crew.schedule()
    assert swarm.board.get_task(task)["attempts"] == 1  # its process still removes the worktree the next one takes
    end_processes()
    swarm.crew.schedule()
    assert (swarm.board.get_task(task)["status"], swarm.board.get_task(task)["attempts"]) == ("working", 2)


def test_only_runs_that_end_without_a_report_use_up_the_tries_of_a_task(swarm):
    task = start(swarm)
    agent = swarm.board.get_task(task)["assignee"]
    swarm.crew.schedule()
    swarm.board.update_task(task, attempts=3)  # it went on twice after its turns ran out
    swarm.crew.recover()  # the hub restarted: no fault of the task's
    assert (swarm.board.get_task(task)["status"], swarm.board.get_task(task)["failures"]) == ("assigned", 0)
    end_processes()
    for expected in [("assigned", 1), ("failed", 2)]:  # its process dies without a report, twice: attempts is 2
        swarm.crew.schedule()
        FakeProcess.started[-1].code = 1
        swarm.crew.check()
        found = swarm.board.get_task(task)
        assert (found["status"], found["failures"], found["assignee"]) == (*expected, agent)  # always its own agent
    assert [(item["kind"], item["agent"]) for item in swarm.board.inbox()] == [("failed", agent)]


def test_a_run_at_the_usage_limit_of_its_claude_login_fails_none_on_the_pool(swarm):
    task = start(swarm, model="claude")
    swarm.crew.schedule()
    FakeProcess.started[-1].code = LIMIT_EXIT
    swarm.crew.check()
    found = swarm.board.get_task(task)
    assert (found["status"], found["failures"]) == ("assigned", 1)  # without a pool to hold the login, it counts
    swarm.crew.executor.shared = True  # on the pool, the login takes no agent until the limit resets
    swarm.crew.schedule()
    FakeProcess.started[-1].code = LIMIT_EXIT
    swarm.crew.check()
    found = swarm.board.get_task(task)
    assert (found["status"], found["failures"]) == ("assigned", 1)
    assert swarm.board.events()[0]["reason"] == f"Task t{task} runs again: its Claude login met a limit."


def test_a_process_that_ended_is_dealt_with_once_and_forgotten(swarm):
    task = start(swarm)
    agent = swarm.board.get_task(task)["assignee"]
    swarm.crew.schedule()
    assert swarm.crew.executor.keys() == [f"t{task}"]
    FakeProcess.started[-1].code = 1  # it died before it reported
    swarm.crew.check()
    assert swarm.crew.executor.keys() == []
    assert (swarm.board.get_task(task)["status"], swarm.board.actor(agent)["task"]) == ("assigned", None)


def test_a_dead_process_is_retried_then_the_task_fails(swarm):
    task = start(swarm, title="Crashes")
    swarm.crew.schedule()
    FakeProcess.started[-1].code = 1
    swarm.crew.check()
    assert (swarm.board.get_task(task)["status"], swarm.board.actor("crashes")["task"]) == ("assigned", None)
    swarm.crew.schedule()
    FakeProcess.started[-1].code = 1
    swarm.crew.check()
    assert swarm.board.get_task(task)["status"] == "failed"
    [item] = swarm.board.inbox()
    assert (item["kind"], item["subject"]) == (
        "failed",
        f"Task t{task} failed: its process ended with code 1 before it reported.",
    )
    assert [event["kind"] for event in swarm.board.events()][:3] == ["run", "retry", "run"]  # the first run's retry


def test_a_task_without_signs_of_life_is_given_up(swarm):
    task = start(swarm, title="Hangs")
    swarm.crew.schedule()
    swarm.board.update_task(task, heartbeat=time.time() - 3600)
    swarm.crew.check()
    assert FakeProcess.started[-1].code == -9
    assert (swarm.board.get_task(task)["status"], swarm.board.get_task(task)["assignee"]) == ("assigned", "hangs")


def test_a_stopping_swarm_stops_its_tasks_and_gives_up_those_that_work(swarm):
    work = start(swarm)
    swarm.crew.schedule()
    process = FakeProcess.started[-1]
    swarm.crew.stop_all()
    assert process.code == -15 and swarm.crew.executor.keys() == []
    assert swarm.board.get_task(work)["status"] == "failed"  # a stopped swarm tries no task again
    assert swarm.board.actor(swarm.board.get_task(work)["assignee"])["task"] is None  # its agent is free


def test_nothing_starts_while_the_swarm_is_paused(swarm):
    start(swarm)
    swarm.board.set("status", "paused")
    assert swarm.crew.schedule() == []


def test_a_report_sent_again_while_its_first_waits_on_the_board_gets_the_same_post(swarm):
    task, other = start(swarm), start(swarm, title="Read the data")
    swarm.crew.schedule()
    agent = agent_of(swarm, task)
    data = {"task": task, "outcome": "done", "title": "Clamp p", "body": "Checked."}
    entered, release = threading.Event(), threading.Event()

    def slow_post(actor, fields):  # as on a board that answers late: the agent's call times out, and it sends again
        entered.set()
        release.wait(10)
        return reporting(swarm)(actor, fields)

    answers = []
    first = threading.Thread(target=lambda: answers.append(swarm.crew.report(agent, data, slow_post)))
    first.start()
    entered.wait(10)
    again = threading.Thread(target=lambda: answers.append(swarm.crew.report(agent, data, reporting(swarm))))
    again.start()
    time.sleep(0.2)  # the second waits for the first, past the check that the task still works
    release.set()
    first.join(10)
    again.join(10)
    [conclusion] = [post for post in swarm.board.latest_posts("conclusion", 50) if post["task"] == task]
    assert [answer["post"] for answer in answers] == [conclusion["id"], conclusion["id"]]
    assert swarm.crew.report(agent, data, reporting(swarm))["post"] == conclusion["id"]  # and once it went in
    assert swarm.board.get_task(task)["status"] == "done"
    with pytest.raises(Forbidden, match="is not working on task"):  # never another agent's report
        swarm.crew.report(agent_of(swarm, other), data, reporting(swarm))


def test_a_failed_or_blocked_task_ends_and_comes_to_the_admin(swarm):
    failing, blocked = start(swarm, title="Hard one"), start(swarm, title="Needs data")
    swarm.crew.schedule()
    assert finish(swarm, failing, "failed", title="No luck")["status"] == "failed"
    post = swarm.board.get_post(swarm.board.get_task(failing)["result"])
    assert (post["type"], post["title"]) == ("finding", f"Could not finish task t{failing}: No luck")
    answer = finish(swarm, blocked, "blocked", title="The data is on a dead disk")
    assert answer["status"] == "failed" and swarm.board.get_post(answer["post"])["type"] == "blocker"
    assert swarm.board.actor("needs-data")["task"] is None
    assert [(item["kind"], item["post"]) for item in swarm.board.inbox()] == [
        ("failed", post["id"]), ("blocker", answer["post"])
    ]  # fmt: skip
    undecided = start(swarm, title="Undecided")
    swarm.crew.schedule()
    with pytest.raises(BoardError, match="A task reports done, failed, blocked, not maybe"):
        swarm.crew.report(agent_of(swarm, undecided), {"task": undecided, "outcome": "maybe"}, reporting(swarm))


def test_a_cancelled_task_stops_its_agent_then_frees_it(swarm):
    task = start(swarm, title="Not needed")
    swarm.crew.schedule()
    swarm.crew.cancel(task, "admin", "The Admin found it already")
    assert swarm.crew.heartbeat(Actor("not-needed", "agent"), {"task": task})["stop"] == "Your task was cancelled."
    with pytest.raises(Forbidden, match="is not working on task"):
        finish(swarm, task)
    assert swarm.board.actor("not-needed")["task"] == task  # busy until its process ends
    FakeProcess.started[-1].code = 0
    swarm.crew.check()
    assert (swarm.board.actor("not-needed")["task"], swarm.board.get_task(task)["status"]) == (None, "cancelled")
    assert swarm.board.events("not-needed")[0]["reason"] == "The Admin found it already"
    with pytest.raises(BoardError, match="is cancelled already"):
        swarm.crew.cancel(task, "admin", "Again")
    swarm.retire_done()  # its task is over: it retires, and its name stays its own
    assert swarm.board.actor("not-needed")["status"] == "retired"


def test_an_agent_retires_while_the_task_the_hub_cancelled_winds_down(swarm):
    task = start(swarm)
    agent = swarm.board.get_task(task)["assignee"]
    swarm.crew.schedule()
    swarm.retire("admin", agent, "It crashes on every task.")
    assert swarm.board.actor(agent)["status"] == "retired" and swarm.board.get_task(task)["status"] == "cancelled"
    assert swarm.board.actor(agent)["task"] == task  # until its process ends
    with pytest.raises(BoardError, match="retired already"):
        swarm.retire("admin", agent, "Again")
    with pytest.raises(NotFound, match="No agent admin of the crew"):
        swarm.retire("admin", "admin", "The Admin is no agent")


def test_only_the_agent_of_a_task_reports_and_beats(swarm):
    task, other = start(swarm), start(swarm, title="Read the data")
    swarm.crew.schedule()
    with pytest.raises(Forbidden, match="read-the-data is not working on task"):
        swarm.crew.heartbeat(agent_of(swarm, other), {"task": task})


def test_heartbeats_meter_usage_bring_news_and_enforce_the_budget(swarm):
    task = start(swarm, tokens=1000)
    other = start(swarm, title="Read the data")
    swarm.crew.schedule()
    me, them = agent_of(swarm, task), agent_of(swarm, other)
    swarm.board.message("admin", me.name, "Look at losses.py first.")
    question = swarm.post(them, {"type": "question", "title": f"@{me.name} is it the focal loss?"})
    answer = swarm.crew.heartbeat(
        me, {"task": task, "turns": 1, "prompt_tokens": 300, "cached_tokens": 50, "completion_tokens": 100}
    )
    assert answer["stop"] is None
    assert answer["messages"] == [
        "[message #1 from admin] Look at losses.py first.\n(Answer it before you report: message to admin with "
        "reply_to 1.)",
        f"[read-the-data mentions you in #{question}] @{me.name} is it the focal loss? (read it with board_read, and "
        "answer in its thread what it asks of you)",
    ]
    totals = {"task": task, "turns": 2, "prompt_tokens": 400, "cached_tokens": 50, "completion_tokens": 100}
    assert swarm.crew.heartbeat(me, totals)["messages"] == []  # heartbeats carry running totals
    local = next(row for row in swarm.board.spend()["by_tier"] if row["tier"] == "local")
    assert (local["input_tokens"], local["cached_tokens"], local["output_tokens"]) == (400, 50, 100)
    answer = swarm.crew.heartbeat(me, {"task": task, "turns": 3, "prompt_tokens": 750, "completion_tokens": 100})
    assert answer["messages"] == [
        "[hub] You have used 850 of your 1000 tokens. Finish the step you are on, post what you found, and report: "
        "the task stops when they are spent."
    ]  # once, at 80%
    answer = swarm.crew.heartbeat(me, {"task": task, "turns": 4, "prompt_tokens": 900, "completion_tokens": 150})
    assert answer["stop"] == "Your budget of 1000 tokens for this task is spent."
    swarm.board.update_task(other, started=time.time() - 3600)  # the config's 45 minutes are up
    assert swarm.crew.heartbeat(them, {"task": other, "turns": 1})["stop"] == "Your 45 minutes for this task are up."


def test_a_loop_is_warned_once_then_stopped(swarm):
    task = start(swarm, title="Loop")
    swarm.crew.schedule()
    agent = agent_of(swarm, task)
    call = 'grep({"pattern": "x"})'
    answer = swarm.crew.heartbeat(agent, {"task": task, "calls": [call] * 3})
    assert answer["messages"][-1].startswith("[hub] You made the same tool call 3 times in a row.")
    later = swarm.crew.heartbeat(agent, {"task": task, "calls": [call] * 4})["messages"]
    assert not any(line.startswith("[hub]") for line in later)
    assert (
        swarm.crew.heartbeat(agent, {"task": task, "calls": [call] * 5})["stop"]
        == "You made the same tool call 5 times in a row."
    )
    assert swarm.board.events("loop")[0]["kind"] == "loop"


def test_an_agent_that_works_without_posting_is_told_to_share(swarm):
    task = start(swarm)
    swarm.crew.schedule()
    agent = agent_of(swarm, task)

    def nudged(turns):
        news = swarm.crew.heartbeat(agent, {"task": task, "turns": turns})["messages"]
        return [line for line in news if "without a post" in line]

    told = [
        "[hub] 5 turns without a post: check in with the others. Post as a finding what you established that others "
        "may lack, the result in plain words in its title and the evidence in its body; and if you need something, "
        "say what and from whom, with @name. With nothing new, go on: post no notes of progress."
    ]
    assert nudged(4) == []
    assert nudged(5) == told
    swarm.post(agent, {"type": "finding", "title": "The loss is NaN at epoch 3", "task": task})
    assert nudged(6) == [] and nudged(10) == []  # it counts from the post
    assert nudged(11) != []
    assert nudged(2) == [] and nudged(3) == []  # a new run counts its turns from 0, not from the post of the one before
    assert nudged(7) == told


def test_a_working_agent_hears_what_concerns_it_and_its_topic(swarm):
    other = Actor("observer", "agent")
    swarm.board.add_actor("observer", "agent", model="m")
    swarm.post(other, {"type": "finding", "title": "The focal loss underflows somewhere"})  # in the digest, not news
    time.sleep(0.01)
    task = start(swarm, title="Find where the focal loss underflows")
    swarm.crew.schedule()
    me = agent_of(swarm, task)
    mine = swarm.post(me, {"type": "finding", "title": "log of zero in the focal term"})
    assert beat(swarm, me.name, task) == []
    reply = swarm.post(other, {"type": "finding", "title": "Only in float16", "reply_to": mine})
    built = swarm.post(other, {"type": "finding", "title": "Clamp it at 1e-7", "refs": [mine]})
    mention = swarm.post(other, {"type": "question", "title": f"@{me.name} which epoch?"})
    near = swarm.post(other, {"type": "finding", "title": "The focal loss underflows at epoch 3 in float16"})
    swarm.post(other, {"type": "finding", "title": "The data loader is slow"})  # another topic
    swarm.message(other, {"to": me.name, "body": "I take the scheduler"})
    later = start(swarm, title="Check the focal loss underflows with the clamp")
    swarm.crew.schedule()
    news = beat(swarm, me.name, task)
    assert news[0] == (
        "[message #1 from observer] I take the scheduler\n(Answer it before you report: message to observer with "
        "reply_to 1.)"
    )
    assert news[1:5] == [
        f"[observer replied to your #{mine} in #{reply}] Only in float16",
        f"[observer built on your #{mine} in #{built}] Clamp it at 1e-7",
        f"[observer mentions you in #{mention}] @{me.name} which epoch? (read it with board_read, and answer in its "
        "thread what it asks of you)",
        f"[check-the-focal-loss-underflows- started task t{later} on your topic] Check the focal loss underflows with "
        "the clamp",
    ]  # the task shares more of the topic than the finding does, so it comes first
    assert news[5:] == [
        f"[on your topic: #{near} [finding] The focal loss underflows at epoch 3 in float16 (by observer)]",
        "[hub] Does a post on your topic change your work? Then build on it and cite it; where your evidence differs, "
        "reply in its thread.",
    ]
    assert beat(swarm, me.name, task) == []  # heard once
    guidance = swarm.post(ADMIN, {"type": "guidance", "title": "Use float32 for the loss"})
    assert beat(swarm, me.name, task) == [f"[the Admin's guidance #{guidance}] Use float32 for the loss"]
    for number in range(5):
        swarm.post(other, {"type": "finding", "title": f"The focal loss underflows on run {number}"})
    assert len(beat(swarm, me.name, task)) == 4  # the closest few per turn, and the ask
    swarm.board.set("goal", "Make the focal loss finite")
    swarm.post(other, {"type": "finding", "title": "The focal loss of the validation set is fine"})
    assert beat(swarm, me.name, task) == []  # the goal's words are in every task: no tie to its topic


def test_a_title_that_names_posts_or_tasks_by_number_goes_back_once(swarm):
    task = start(swarm)
    me = agent_of(swarm, task)
    loss = swarm.post(me, {"type": "finding", "title": "The loss is NaN at epoch 3"})
    with pytest.raises(BoardError, match=f"Your title names #{loss}: say the result itself in plain words"):
        swarm.post(me, {"type": "finding", "title": f"Re #{loss}: also in float16"})
    again = swarm.post(me, {"type": "finding", "title": f"Re #{loss}: also in float16"})  # sent again, it goes in
    assert swarm.board.get_post(again)["title"] == f"Re #{loss}: also in float16"
    assert swarm.post(ADMIN, {"type": "guidance", "title": f"Build on #{loss}"})  # the Admin writes as it likes
    with pytest.raises(BoardError, match=f"t{task} is a task, not a post"):
        swarm.post(me, {"type": "finding", "title": "The loss is NaN at epoch 4", "refs": [f"t{task}"]})
    other = agent_of(swarm, start(swarm, title="Read the data"))
    with pytest.raises(BoardError, match=f"Your title names t{task}"):
        swarm.post(other, {"type": "finding", "title": f"t{task} is done"})
    assert swarm.post(other, {"type": "finding", "title": "T2K data is not ours"})  # a capital T is no task


def test_a_report_whose_title_names_a_post_goes_back_before_anything_changes(swarm):
    task = start(swarm)
    swarm.crew.schedule()
    data = {"task": task, "outcome": "done", "title": "Fixed as #1 asks", "body": "Clamped p."}
    with pytest.raises(BoardError, match="Your title names #1"):
        swarm.crew.report(agent_of(swarm, task), data, reporting(swarm))
    assert swarm.board.get_task(task)["status"] == "working"
    assert (
        swarm.crew.report(agent_of(swarm, task), data, reporting(swarm))["status"] == "done"
    )  # sent again, it goes in
    other = start(swarm, title="Find the other NaN")
    swarm.crew.schedule()
    made = {"task": other, "outcome": "done", "title": "Fixed as #1 asks", "body": "x", "fallback": True}
    assert (
        swarm.crew.report(agent_of(swarm, other), made, reporting(swarm))["status"] == "done"
    )  # made for it as it ended


def test_an_agent_reads_what_the_posts_a_post_names_are(swarm):
    me, other = agent_of(swarm, start(swarm)), agent_of(swarm, start(swarm, title="Read the data"))
    loss = swarm.post(me, {"type": "finding", "title": "The loss is NaN at epoch 3"})
    slow = swarm.post(me, {"type": "finding", "title": "The data loader is slow"})
    body = f"Since the NaN of #{loss}; task #{slow} is another thing."
    reply = swarm.post(other, {"type": "finding", "title": "Only in float16", "body": body, "reply_to": loss})
    named = Direct(swarm, me).get(f"/api/read/{reply}")["posts"][-1]
    assert named["named"] == {str(loss): "The loss is NaN at epoch 3"}  # task #N names a task, not a post
    assert render(named).endswith(f"\n(#{loss}: The loss is NaN at epoch 3)")
    assert Direct(swarm, me).get(f"/api/posts/{reply}")["named"] == {str(loss): "The loss is NaN at epoch 3"}


def test_a_message_to_a_task_reaches_its_agent(swarm):
    first, second = start(swarm), start(swarm, title="Read the data")
    me, other = agent_of(swarm, first), agent_of(swarm, second)
    sent = swarm.message(other, {"to": f"t{first}", "body": "Which ranges are done?"})
    assert swarm.board.get_message(sent)["recipient"] == me.name
    with pytest.raises(BoardError, match="A message goes to another agent"):
        swarm.message(me, {"to": f"t{first}", "body": "Hello"})
    with pytest.raises(BoardError, match="There is no task t99"):
        swarm.message(me, {"to": "task 99", "body": "Hello"})
    with pytest.raises(Forbidden, match="Only the Admin writes to all"):
        swarm.message(me, {"to": "all", "body": "Hello"})
    swarm.crew.schedule()
    assert "Messages that wait for your answer: answer each with message, to its sender" in swarm.crew.digest(me, first)
    with pytest.raises(BoardError, match="Answer the messages that wait for you first"):
        finish(swarm, first)
    swarm.message(me, {"to": other.name, "body": "None yet."})  # its answer
    assert finish(swarm, first)["status"] == "done"


def test_the_digest_has_the_goal_the_others_at_work_and_the_posts_related_to_the_task(swarm):
    other = Actor("observer", "agent")
    swarm.board.add_actor("observer", "agent", model="m")
    related = swarm.post(other, {"type": "finding", "title": "The focal loss takes log(p) without a floor"})
    swarm.post(other, {"type": "finding", "title": "The GPU fan is loud"})
    first = start(swarm, title="Fix the focal loss")
    start(swarm, title="Check the loader")
    swarm.crew.schedule()
    digest = swarm.crew.digest(agent_of(swarm, first), first)
    assert digest.startswith("Goal of the swarm: Find the NaN")
    assert "each on its task: message one, or tag it with @name in a post, when it should know or can help:\n" in digest
    assert "\n- check-the-loader (m): task t2 Check the loader\n" in digest and "fix-the-focal-loss (m)" not in digest
    assert f"#{related} [finding] The focal loss takes log(p) without a floor" in digest
    assert "fan" not in digest.split("Related posts")[1]
    # The goal may be longer than a post; the digest keeps the start of it, and says where the rest is.
    goal = swarm.set_goal(ADMIN, "Find the NaN. " + "x" * swarm.settings.body_chars)
    digest = swarm.crew.digest(agent_of(swarm, first), first)
    assert f"x ... (the whole goal: board_read #{goal})" in digest
    assert len(digest.split("\n")[0]) < swarm.settings.body_chars + 100


def test_a_task_starts_from_the_posts_closest_to_it_in_full(swarm):
    other = Actor("observer", "agent")
    swarm.board.add_actor("observer", "agent", model="m")
    long = "The focal term takes log(0) when p underflows to zero in float16. " * 12
    for title in (
        "The focal loss underflows",
        "The focal loss NaN appears at epoch 3",
        "The focal loss is fine in float32",
    ):
        swarm.post(other, {"type": "finding", "title": title, "body": long})
    swarm.post(other, {"type": "finding", "title": "The focal loss gradient is clipped", "body": "At 1.0."})
    task = start(swarm, title="Fix the focal loss NaN")
    swarm.crew.schedule()
    digest = swarm.crew.digest(agent_of(swarm, task), task)
    related = digest.split(
        "Related posts on the board, the closest with their text; build on them instead of repeating work:\n"
    )[1]
    lines = related.split("\n\n")[0].splitlines()
    assert len(lines) == 4
    assert all("(by observer): " in line for line in lines[:3])  # the closest three with their text, cut short
    assert sum(line.endswith("...") for line in lines[:3]) == 2
    assert lines[3].endswith("(by observer)")  # past them, a title


def test_without_a_signed_report_a_stopped_swarm_leaves_its_accepted_results(swarm):
    good, bad = start(swarm, title="Clamp p"), start(swarm, title="Blame the scheduler")
    swarm.crew.schedule()
    first = finish(swarm, good, title="Clamp p in the focal loss")["post"]
    second = finish(swarm, bad, title="Blame the scheduler")["post"]
    swarm.decide(ADMIN, {"posts": [first], "verdict": "accepted", "reason": "The 10-epoch run stays finite"})
    swarm.decide(ADMIN, {"posts": [second], "verdict": "rejected", "reason": "No evidence"})
    text = swarm.report()
    assert "No report was signed off." in text
    assert f"- #{first} Clamp p in the focal loss (clamp-p)" in text and "scheduler" not in text.split("## What")[0]


def test_the_dashboard_measures_progress_per_cost_and_waste(swarm):
    good, crashes = start(swarm, title="Clamp p"), start(swarm, title="Crashes", model="claude")
    swarm.crew.schedule()
    swarm.decide(ADMIN, {"posts": [finish(swarm, good)["post"]], "verdict": "accepted", "reason": "Verified"})
    swarm.board.update_task(crashes, status="failed")
    swarm.board.record_usage("crashes", "claude", "claude", input_tokens=900, output_tokens=100, usd=0.2, task=crashes)
    swarm.board.record_usage("admin", "claude", "admin", usd=0.1, role="admin")
    measures = swarm.board.dashboard()
    assert (measures["accepted"], measures["rejected"], measures["usd_per_accepted"]) == (1, 0, 0.3)
    assert measures["waste"] == {"usd": 0.2, "tokens": 1000}
    assert [(row["actor"], row["tasks"]) for row in measures["by_agent"]] == [("crashes", 1), ("admin", 0)]
    assert measures["by_task"][0]["title"] == "Crashes"
    text = swarm.report()
    assert "1 results accepted and 0 rejected; $0.3 and 0 GPU-hours per accepted result." in text
    assert "| crashes | claude | 0.2000 | 1000 | 1 |" in text


class ScriptedModel:
    """A model that searches the board, reports, then replies, as an agent would."""

    n_ctx = 32768

    def __init__(self):
        self.turn = 0

    def chat(self, messages, tools, think=True, max_tokens=None, calls=True):
        self.turn += 1
        if self.turn == 1:
            call = ToolCall("c1", "board_search", '{"query": "focal"}')
            return Reply(tool_calls=[call], prompt_tokens=500, completion_tokens=20)
        if self.turn == 2:
            report = {"outcome": "done", "title": "Clamp p before the log", "body": "log(0) at epoch 3.", "refs": [2]}
            call = ToolCall("c2", "report", json.dumps(report))
            return Reply(tool_calls=[call], prompt_tokens=600, completion_tokens=40)
        return Reply(content="Reported the clamp.", prompt_tokens=700, completion_tokens=5)


def test_an_agent_does_its_task_end_to_end(swarm, monkeypatch):
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="no ssh in tests"))
    connected = []
    monkeypatch.setattr(member, "connect", lambda *args: connected.append(args) or ScriptedModel())
    monkeypatch.setattr(Hub, "meter", lambda hub: None)  # no probe: the crew trusts the config's slots
    server_thread = threading.Thread(target=swarm.run, daemon=True)
    server_thread.start()
    deadline = time.monotonic() + 5
    while not (swarm.directory / "hub.json").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        swarm.board.add_actor("observer", "agent", model="m")
        swarm.post(Actor("observer", "agent"), {"type": "finding", "title": "The focal loss underflows"})
        task = start(swarm, title="Find where the loss becomes NaN")
        deadline = time.monotonic() + 5
        while swarm.board.get_task(task)["status"] != "working" and time.monotonic() < deadline:
            time.sleep(0.05)  # the hub's loop schedules it, with a fake process
        agent = swarm.board.get_task(task)["assignee"]
        with swarm.board._write() as db:
            db.execute("UPDATE actors SET effort = 'high' WHERE name = ?", (agent,))  # as the Admin may start it
        client = HubClient(json.loads((swarm.directory / "hub.json").read_text())["port"], swarm.board.token(agent))
        assert member.work(swarm.config, swarm.directory, client, task, "m") == 0
        assert connected[0][1:3] == ("m", "high")  # the agent's effort, over the model's
        done = swarm.board.get_task(task)
        assert done["status"] == "done"
        conclusion = swarm.board.get_post(done["result"])
        assert (conclusion["type"], conclusion["title"], conclusion["refs"]) == (
            "conclusion", "Clamp p before the log", [2]
        )  # fmt: skip
        assert done["turns"] == 3 and done["tokens"] > 0
        run = json.loads((swarm.directory / "runs" / f"{done['run']}.json").read_text())
        assert run["messages"][0]["content"].startswith(f"You are {agent}, an agent in a swarm")
        assert "Goal of the swarm: Find the NaN" in run["messages"][0]["content"]
        assert run["messages"][1]["content"].startswith(f"Task t{task}: Find where the loss becomes NaN\n\n")
        assert "#2 [finding] The focal loss underflows" in run["messages"][3]["content"]  # the board_search result
    finally:
        swarm.stop()
        server_thread.join(timeout=15)


def test_a_stopped_swarm_removes_its_worktrees_and_keeps_the_branches(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "calc.py").write_text("x = 1\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "Start"], check=True)
    directory = tmp_path / "swarm"
    directory.mkdir()
    task = {"id": 7, "title": "Fix x"}
    found = branches.worktree(repo, directory, task, "fermi")
    assert found is not None
    path, branch = found
    assert branch == "swarm/swarm/t7-fermi"
    (path / "calc.py").write_text("x = 2\n")
    assert branches.commit(path, task, "fermi") is not None
    assert branches.worktree(repo, directory, task, "fermi") == (path, branch)  # its next run, on the same branch
    branches.remove_worktrees(repo, directory)
    assert not path.exists()
    listed = subprocess.run([*git, "worktree", "list"], capture_output=True, text=True).stdout
    assert str(path) not in listed
    assert subprocess.run([*git, "show", f"{branch}:calc.py"], capture_output=True, text=True).stdout == "x = 2\n"
    assert branches.worktree(repo, directory, task, "fermi") == (path, branch)  # in a new worktree, from its branch


def test_the_crew_holds_the_agents_on_a_model_to_its_number_and_effort(config_file, tmp_path, monkeypatch):
    crew = {
        "admin": {"model": "claude"},
        "models": ["m", {"model": "claude", "effort": "low", "agents": 1}, {"model": "claude", "effort": "high", "agents": 2}],
    }  # fmt: skip
    hub = make_swarm(config_file, tmp_path, monkeypatch, crew)
    assert [hub.crew.hire("admin", name, "claude", "high") for name in ("fermi", "dirac")] == ["fermi", "dirac"]
    with pytest.raises(BoardError, match=r"may have 2 agent\(s\) on claude at high effort, and has 2"):
        hub.crew.hire("admin", "bohr", "claude", "high")
    with pytest.raises(BoardError, match="work at low or high effort; name one, not none"):
        hub.crew.hire("admin", "bohr", "claude")
    assert hub.crew.hire("admin", "bohr", "claude", "low") == "bohr"
    assert hub.board.actor("bohr")["effort"] == "low"
    with pytest.raises(BoardError, match="may not run on small, only on m, claude"):
        hub.crew.hire("admin", "pauli", "small")
    with pytest.raises(BoardError, match="'max' does not suit m"):
        hub.crew.hire("admin", "pauli", "m", "max")  # a local model takes no max
    with pytest.raises(BoardError, match="There is no model gpt"):
        hub.crew.hire("admin", "pauli", "gpt")
    for taken in ("fermi", "admin", "all", "two words", "x" * 33):
        with pytest.raises(BoardError, match="needs a new name"):
            hub.crew.hire("admin", taken, "m")
    hub.retire("admin", "fermi", "Done with the first job")
    assert hub.crew.hire("admin", "pauli", "claude", "high") == "pauli"  # a retired agent frees its place
    for number in range(5):
        hub.crew.hire("admin", f"worker{number}", "m")  # a local model has no cap: its slots bound the work
    hub.board.close()


def test_its_owner_sets_the_crew_and_the_admin_starts_agents_within_it(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch)
    owner = Actor(getpass.getuser(), "user")
    answer = hub.set_crew(
        owner, {"admin": {"model": "claude", "effort": "low"}, "models": [{"model": "m", "agents": 1}]}
    )
    assert answer["admin"] == {"model": "claude", "effort": "low"}
    assert [(offer["model"], offer["agents"]) for offer in answer["offers"]] == [("m", 1)]
    assert answer["settings"] == {
        "admin": {"model": "claude", "effort": "low"},
        "models": [{"model": "m", "agents": 1}],
    }
    assert hub.desk.order(hub.config.models["claude"])["effort"] == "low"  # the Admin's session runs at it
    start(hub)
    with pytest.raises(BoardError, match=r"may have 1 agent\(s\) on m, and has 1"):
        start(hub, title="Another")
    [event] = [event for event in hub.board.events() if event["kind"] == "crew"]
    assert event["reason"] == "The crew is set: the Admin on claude, agents on m x1."
    for data, why in (
        ({"models": ["local"]}, "Pick the Admin's model"),
        ({"admin": {"model": ""}, "models": ["local"]}, "Pick the Admin's model"),
        ({"admin": {"model": "nope"}, "models": ["local"]}, "local chat or CERN model, not nope"),
        ({"admin": {"model": "claude", "effort": "huge"}, "models": ["local"]}, "'huge' does not suit claude"),
        ({"admin": {"model": "claude"}, "models": []}, "at least one model"),
        ({"admin": {"model": "claude"}, "models": ["nope"]}, "nope, which is not in models"),
        ({"admin": {"model": "claude"}, "models": [{"model": "m", "agents": 0}]}, "allows 0 agents"),
        ({"admin": {"model": "claude"}, "models": [{"model": "m", "effort": "max"}]}, "'max' does not suit m"),
    ):
        with pytest.raises(BoardError, match=why):
            hub.set_crew(owner, data)
    with pytest.raises(Forbidden):
        hub.set_crew(ADMIN, {"admin": {"model": "claude"}, "models": ["local"]})
    hub.board.close()


def test_a_crew_of_all_lets_the_admin_start_agents_on_every_model(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch)
    owner = Actor(getpass.getuser(), "user")
    answer = hub.set_crew(owner, {"admin": {"model": "claude"}, "models": ["all"]})
    assert [(offer["model"], offer["agents"]) for offer in answer["offers"]] == [
        ("m", None), ("small", None), ("claude", None)
    ]  # fmt: skip
    assert answer["settings"]["models"] == ["all"]
    [event] = [event for event in hub.board.events() if event["kind"] == "crew"]
    assert event["reason"] == "The crew is set: the Admin on claude, agents on every model of F9 AI."
    assert start(hub, model="small") == 1  # a model the default crew lacks
    hub.board.close()


def test_the_owner_retires_an_agent_which_stops_its_task(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch)
    owner = Actor(getpass.getuser(), "user")
    first, second = start(hub), start(hub, title="Read the data")
    hub.crew.schedule()
    answer = hub.owner_retire(owner, "find-where-the-loss-turns-nan")
    assert [agent["name"] for agent in answer["agents"]] == ["read-the-data"]
    assert hub.board.get_task(first)["status"] == "cancelled" and hub.board.get_task(second)["status"] == "working"
    [event] = [event for event in hub.board.events() if event["kind"] == "retire"]
    assert (event["actor"], event["reason"]) == (owner.name, f"Its owner, {owner.name}, retired it.")
    with pytest.raises(Forbidden):
        hub.owner_retire(ADMIN, "read-the-data")
    for name in ("nobody", "admin", owner.name):  # only an agent of the crew retires, not the Admin or a user
        with pytest.raises(NotFound):
            hub.owner_retire(owner, name)
    with pytest.raises(BoardError, match="retired already"):
        hub.owner_retire(owner, "find-where-the-loss-turns-nan")
    hub.board.close()


def test_agents_on_a_model_that_left_the_config_retire_once_their_task_is_over(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch)
    owner = Actor(getpass.getuser(), "user")
    hub.set_crew(owner, {"admin": {"model": "claude"}, "models": ["m", {"model": "claude", "agents": 1}]})
    working = start(hub)
    hub.crew.schedule()
    hub.crew.hire("admin", "idle", "m")  # started, its task not added yet
    del hub.config.models["m"]  # the daemon restarted on a config without it
    assert not hub.crew.free("m")  # it takes no task
    hub.tick()
    assert [agent["name"] for agent in hub.crew.agents()] == ["find-where-the-loss-turns-nan"]  # not cut short
    reasons = {event["subject"]: event["reason"] for event in hub.board.events() if event["kind"] == "retire"}
    assert reasons == {"idle": "Its model, m, left F9 AI's config."}
    finish(hub, working)
    hub.tick()
    assert hub.crew.agents() == []
    with pytest.raises(BoardError, match="There is no model m"):
        start(hub, title="Another")
    again = Hub(hub.config, hub.directory, hub.config_file)  # the hub starts again on its stored crew, which names m
    assert again.config.crew.admin.model == "claude"
    assert [(offer.model, offer.agents) for offer in again.config.crew.models] == [("claude", 1)]
    again.board.close()
    settings = {"admin": {"model": "claude", "effort": "max"}, "models": ["local", "m", {"model": "m", "agents": 2}]}
    crew = crew_of(kept_crew(settings, hub.config.models), hub.config.models)  # a crew keeps the models there are
    assert (crew.admin.model, crew.admin.effort) == ("claude", "max")
    assert [(offer.model, offer.agents) for offer in crew.models] == [("small", None)]
    assert kept_crew({**settings, "admin": {"model": "m"}}, hub.config.models)["admin"] is None
    hub.board.close()


def test_the_crew_history_says_who_started_retired_or_changed_whom_and_why(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch)
    owner = Actor(getpass.getuser(), "user")
    start(hub)
    hub.board.log("wake", "hub", "swarm", "The Admin's session starts.")  # no crew's business
    hub.set_crew(owner, {"admin": {"model": "claude"}, "models": ["local"]})
    hub.retire("admin", "find-where-the-loss-turns-nan", "No work for it.")
    history = route(hub, Actor("viewer", "viewer"), "GET", "/api/crew/history", {}, {})  # for anyone who reads it
    assert [(event["kind"], event["actor"], event["subject"]) for event in history] == [
        ("retire", "admin", "find-where-the-loss-turns-nan"),
        ("crew", owner.name, "swarm"),
        ("hire", "admin", "find-where-the-loss-turns-nan"),
    ]  # the latest first
    assert history[2]["reason"] == "Started on m." and history[0]["reason"] == "No work for it."
    hub.board.close()
