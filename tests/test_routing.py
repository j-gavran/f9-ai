import json

import pytest
from test_crew import ROLES, end_processes, make_swarm
from test_teamwork import ADMIN, Direct

from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.powers import Actor
from f9_swarm.swarm.tools import SwarmTools

SKILLS = {
    "find-sources": {
        "description": "Find the sources a question needs, and add them.",
        "instructions": "Search arXiv first.",
        "agents": ["researcher"],
        "tools": ["arxiv_search", "knowledge_add"],
    },
}
SPECIALISTS = {"researcher": {"description": "Finds and reads the literature.", "models": ["m", "claude"]}}


@pytest.fixture
def hub(config_file, tmp_path, monkeypatch):
    """Return a hub with two workers, which lack the knowledge base's tools, and a researcher, which has some."""
    roster = {"worker": ("claude", 2), "researcher": ("claude", 1)}
    hub = make_swarm(
        config_file, tmp_path, monkeypatch, ROLES, roster, specialists=SPECIALISTS, skills=SKILLS
    )  # fmt: skip
    yield hub
    hub.board.close()


def test_a_task_goes_only_to_an_agent_with_the_tools_it_needs(hub):
    assert hub.crew.tools_of("researcher-1") >= {"knowledge_add", "arxiv_search", "read_file"}
    assert "knowledge_add" not in hub.crew.tools_of("worker-1")
    task = hub.add_task(ADMIN, {"title": "Add the paper of the fit", "role": "worker", "tools": ["knowledge_add"]})
    assert hub.board.get_task(task)["tools"] == ["knowledge_add"]
    assert hub.crew.role_for(hub.board.get_task(task)) == "researcher"  # no worker has it
    assert hub.board.inbox("admin") == []  # an agent of the crew has it
    hub.crew.schedule()
    assert hub.board.get_task(task)["assignee"] == "researcher-1"
    [skilled] = hub.crew.hire("admin", "worker", "claude", skills=["find-sources"])
    search = hub.add_task(ADMIN, {"title": "Search arXiv for the fit", "role": "worker", "tools": ["arxiv_search"]})
    hub.crew.schedule()
    assert hub.board.get_task(search)["assignee"] == skilled  # of the workers, the one that has it
    named = hub.add_task(ADMIN, {"title": "Fetch it", "detail": "Add arXiv:2401.01234 with knowledge_add."})
    assert hub.board.get_task(named)["tools"] == ["knowledge_add"]  # named by its exact name: needed
    with pytest.raises(BoardError, match="dance: no tool a task may need"):
        hub.add_task(ADMIN, {"title": "Dance", "tools": ["dance"]})
    read = hub.add_task(ADMIN, {"title": "Read its paper", "role": "worker", "tools": ["knowledge_read", "graph_node"]})
    assert hub.board.get_task(read)["tools"] == []  # every agent has them: they go, and the task is made
    both = hub.add_task(
        ADMIN, {"title": "Add and read it", "role": "worker", "tools": ["knowledge_read", "knowledge_add"]}
    )
    assert hub.board.get_task(both)["tools"] == ["knowledge_add"]


def test_an_agent_blocked_for_a_tool_it_lacks_hands_its_task_on(hub):
    task = hub.add_task(ADMIN, {"title": "Summarize the paper of the fit", "role": "worker"})
    hub.crew.schedule()
    worker = Actor(hub.board.get_task(task)["assignee"], "member")
    assert worker.name.startswith("worker-")
    blocked = {
        "task": task, "outcome": "blocked", "title": "No tool to add the paper",
        "body": "My tools cannot write to the knowledge base.", "tools": ["knowledge_add", "read_file"],
    }  # fmt: skip
    post = hub.board.get_post(hub.crew.report(worker, blocked, hub.post)["post"])
    assert (post["type"], post["title"]) == ("finding", "Needs knowledge_add: No tool to add the paper")
    found = hub.board.get_task(task)
    assert (found["status"], found["assignee"], found["tools"]) == ("open", None, ["knowledge_add"])
    assert hub.board.inbox("admin") == []  # nothing for the Admin, and no help to ask for
    [event] = [event for event in hub.board.events(worker.name) if event["kind"] == "handoff"]
    assert "an agent that has them takes it" in event["reason"]
    end_processes()
    hub.crew.schedule()
    assert hub.board.get_task(task)["assignee"] == "researcher-1"
    again = hub.add_task(ADMIN, {"title": "Add the second paper", "role": "worker"})
    hub.crew.schedule()
    worker = Actor(hub.board.get_task(again)["assignee"], "member")
    said = {"task": again, "outcome": "blocked", "title": "Blocked", "body": "I have no arxiv_search tool."}
    hub.crew.report(worker, said, hub.post)  # named in its text alone
    assert hub.board.get_task(again)["tools"] == ["arxiv_search"]


def test_the_admin_hears_once_of_a_task_whose_tools_no_agent_has(hub):
    task = hub.add_task(ADMIN, {"title": "Tag the papers", "role": "worker", "tools": ["knowledge_tag"]})
    hub.add_task(ADMIN, {"title": "Tag more papers", "role": "worker", "tools": ["knowledge_tag"]})
    items = [item for item in hub.board.inbox("admin") if item["kind"] == "tools"]
    assert len(items) == 2 and items[0]["subject"].startswith(
        f"Task t{task} needs knowledge_tag, which no agent of the crew has: hire an agent that has them."
    )
    hub.crew.need_tools(hub.board.get_task(task))
    assert len([item for item in hub.board.inbox("admin") if item["kind"] == "tools"]) == 2  # once per task
    hub.crew.schedule()
    assert hub.board.get_task(task)["status"] == "open"  # it waits for an agent that has it


def test_a_planner_names_the_tools_of_a_task_and_its_digest_says_who_has_which(hub, tmp_path):
    task = hub.add_task(ADMIN, {"title": "Fix the loader", "role": "worker"})
    hub.crew.schedule()
    worker = Actor(hub.board.get_task(task)["assignee"], "member")
    tools = SwarmTools(tmp_path, "read", ToolsConfig(), Direct(hub, worker), hub.board.get_task(task))
    answer = tools.call(
        "split_task", json.dumps({"title": "Add the loader's paper", "detail": "Its DOI.", "tools": ["knowledge_add"]})
    )
    split = int(answer.split("task t")[1].rstrip("."))
    assert hub.board.get_task(split)["tools"] == ["knowledge_add"]
    digest = hub.crew.digest(worker, task)
    assert "- researcher (researcher-1; reads files, arxiv_search, knowledge_add): Finds and reads" in digest
    assert "- worker (worker-1, worker-2; reads files): " in digest
