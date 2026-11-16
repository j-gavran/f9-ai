"""The team's changes through an agent's whole loop: a scripted model works a task in the member process, against a
hub that serves in a thread, as a model on a local server would.
"""

import json
import threading
import time

import pytest
from test_crew import ROLES, add_task, end_processes, make_swarm

from f9_swarm.agents.model import Reply, ToolCall
from f9_swarm.compute import hosts
from f9_swarm.compute.hosts import HostState
from f9_swarm.swarm import member
from f9_swarm.swarm.client import HubClient
from f9_swarm.swarm.hub import Hub
from f9_swarm.swarm.powers import Actor

SKILLS = {
    "find-sources": {
        "description": "Find the sources a question needs, and add them.",
        "instructions": "Search arXiv first.",
        "agents": ["researcher"],
        "tools": ["arxiv_search", "knowledge_add"],
    },
}
SPECIALISTS = {"researcher": {"description": "Finds and reads the literature.", "models": ["m", "claude"]}}


class Scripted:
    """A model that makes the tool calls of `script`, one turn each, then replies; it keeps what it was sent."""

    n_ctx = 32768

    def __init__(self, script):
        self.script = list(script)
        self.seen = []
        self.tools: dict[str, dict] = {}

    def chat(self, messages, tools, think=True, max_tokens=None):
        self.seen.append([dict(message) for message in messages])
        if not self.tools:  # those of its task: its last turn may have none
            self.tools = {spec["function"]["name"]: spec["function"] for spec in tools}
        if not self.script:
            return Reply(content="Done.", prompt_tokens=100, completion_tokens=2)
        name, arguments = self.script.pop(0)
        call = ToolCall(f"c{len(self.seen)}", name, json.dumps(arguments))
        return Reply(tool_calls=[call], prompt_tokens=100, completion_tokens=10)


@pytest.fixture
def served(config_file, tmp_path, monkeypatch):
    """Return a hub serving in a thread, with three workers that write and run commands and a researcher, and its
    port.
    """
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="no ssh in tests"))
    monkeypatch.setattr(Hub, "meter", lambda hub: None)
    roster = {"worker": ("claude", 3), "researcher": ("claude", 1)}
    roles = {**ROLES, "worker": {**ROLES["worker"], "mode": "full"}}
    hub = make_swarm(config_file, tmp_path, monkeypatch, roles, roster, specialists=SPECIALISTS, skills=SKILLS)
    hub.board.set("status", "paused")  # the test gives the tasks out itself
    thread = threading.Thread(target=hub.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not (hub.directory / "hub.json").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    hub.board.set("status", "running")
    yield hub, json.loads((hub.directory / "hub.json").read_text())["port"]
    hub.stop()
    thread.join(timeout=15)


def work(hub, port, task, model, monkeypatch):
    """Run `task` in the member's loop with `model`, as the agent the hub gave it to."""
    monkeypatch.setattr(member, "connect", lambda *args: model)
    agent = hub.board.get_task(task)["assignee"]
    client = HubClient(port, hub.board.token(agent))
    assert member.work(hub.config, hub.directory, client, task, "m") == 0
    return agent


def started(hub, task):
    """Wait for the hub's loop to give `task` out, and return it."""
    deadline = time.monotonic() + 5
    while hub.board.get_task(task)["status"] != "working" and time.monotonic() < deadline:
        time.sleep(0.05)
    return hub.board.get_task(task)


def test_a_worker_sends_its_report_again_once_its_title_names_a_post(served, monkeypatch):
    hub, port = served
    finding = hub.post(Actor("worker-3", "member"), {"type": "finding", "title": "The focal loss underflows"})
    task = add_task(hub, "Find where the loss becomes NaN")
    started(hub, task)
    report = {"outcome": "done", "title": f"Fixed #{finding}", "body": "Clamped p at 1e-7.", "refs": [finding]}
    model = Scripted([("report", report), ("report", report)])
    work(hub, port, task, model, monkeypatch)
    bounced = model.seen[1][-1]["content"]
    assert bounced.startswith(f"Error: Your title names #{finding}: say the result itself in plain words")
    system = model.seen[0][0]["content"]
    assert "\nRules\n1. Post each result as a finding" in system  # the ten rules, then the digest
    assert "\nDigest\nGoal of the swarm: Find the NaN\n\nWhere the swarm stands, kept by the hub:\n" in system
    done = hub.board.get_task(task)
    assert done["status"] == "review" and hub.board.get_post(done["result"])["title"] == f"Fixed #{finding}"


def test_a_check_runs_in_the_loop_and_answers_in_the_findings_thread(served, monkeypatch):
    hub, port = served
    work_task = add_task(hub, "Find where the loss becomes NaN")
    hub.board.add_task("admin", "Clamp the loss where it is NaN", role="worker", after=[work_task])  # builds on it
    author = started(hub, work_task)["assignee"]
    finding = hub.post(
        Actor(author, "member"), {"type": "finding", "title": "The focal term takes log(0)", "task": work_task}
    )
    [check] = [found for found in hub.board.tasks() if found["kind"] == "check"]
    check = started(hub, check["id"])
    assert check["assignee"] != author
    verdict = {"verdict": "add", "title": "It also happens in float32", "body": "loss.py line 12, with p = 0."}
    model = Scripted([("board_read", {"post": finding}), ("report", verdict)])
    work(hub, port, check["id"], model, monkeypatch)
    first = model.seen[0]
    assert first[1]["content"].startswith(f"Task t{check['id']}: check finding #{finding} of {author}: does it hold?")
    assert "write_file" not in model.tools and "bash" not in model.tools  # a check only reads
    assert "read_file" in model.tools and "report" in model.tools
    [answer] = [post for post in hub.board.thread(finding) if post["parent"] == finding]
    assert (answer["title"], answer["author"]) == ("Adds: It also happens in float32", check["assignee"])
    assert hub.board.get_task(check["id"])["status"] == "done"


def test_a_worker_without_a_tool_hands_its_task_on_from_its_loop(served, monkeypatch):
    hub, port = served
    task = add_task(hub, "Add the paper of the fit to the knowledge base")
    assert started(hub, task)["assignee"].startswith("worker-")
    blocked = {"outcome": "blocked", "title": "No tool to add the paper", "body": "x", "tools": ["knowledge_add"]}
    model = Scripted([("report", blocked)])
    work(hub, port, task, model, monkeypatch)
    assert "tools" in model.tools["report"]["parameters"]["properties"]  # a worker may say which tool it lacks
    end_processes()  # the process of its first attempt ends, as a member's does after its report
    found = hub.board.get_task(task)
    assert (found["status"], found["tools"]) in (("open", ["knowledge_add"]), ("working", ["knowledge_add"]))
    assert started(hub, task)["assignee"] == "researcher-1"  # the agent that has it
    assert [item for item in hub.board.inbox("admin") if item["kind"] in ("blocker", "tools")] == []
