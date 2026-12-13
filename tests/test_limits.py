"""The limits of what the agents read: a digest that fits section by section, tool answers cut as the file tools' are,
the long ones shortened where they are made, and what agents hear of their tools.
"""

import json
from types import SimpleNamespace

import httpx
import pytest
from test_crew import ADMIN, Direct, make_swarm, start

from f9_ai.agents.tools import ToolsConfig
from f9_ai.swarm import admin as admin_module
from f9_ai.swarm import client as client_module
from f9_ai.swarm import crew as crew_module
from f9_ai.swarm import member
from f9_ai.swarm.admin import AdminTools
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.crew import DIGEST_CHARS, clipped, related_section
from f9_ai.swarm.mcp import RUN_GUIDE, Checking
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.resources import ResourceTools
from f9_ai.swarm.tools import SwarmTools, files_line


@pytest.fixture
def hub(config_file, tmp_path, monkeypatch):
    """Return a hub whose Admin starts agents on Claude, which needs no slot."""
    hub = make_swarm(config_file, tmp_path, monkeypatch, {"admin": {"model": "claude"}, "models": ["claude"]})
    yield hub
    hub.board.close()


def started(hub, title):
    """Return a task of `title`, started, and the actor of its agent."""
    task = start(hub, title, model="claude")
    hub.crew.schedule()
    return task, Actor(hub.board.get_task(task)["assignee"], "agent")


def test_related_posts_give_way_their_texts_first_the_furthest_first_then_the_furthest_posts():
    posts = [(f"- #{n} [finding] Finding {n} (by worker-1)", "z" * 400 if n <= 3 else "") for n in range(1, 9)]
    full = related_section(posts, 10_000)
    assert full.count("z" * 400) == 3 and "Finding 8" in full
    fewer = related_section(posts, len(full) - 200)
    assert "Finding 2 (by worker-1): " + "z" * 400 in fewer and "Finding 3 (by worker-1): z" not in fewer
    titles = related_section(posts, 400)  # no text fits, nor every title: the closest
    assert "z" not in titles and "Finding 1 " in titles and "Finding 8" not in titles
    assert related_section(posts, 50) == ""
    assert clipped("a  b\n c", 10) == "a b c" and clipped("x" * 20, 10) == "x" * 7 + "..."


def test_a_digest_fits_however_long_the_goal_and_the_posts_on_its_topic_are(hub):
    goal = hub.set_goal(ADMIN, "Find the NaN in the loss. " + "g" * 20_000)
    for number in range(40):
        hub.board.post("worker-1", "finding", f"The loss of part {number} is NaN", body="w" * 1400)
    task, agent = started(hub, "Find the NaN in the loss")
    digest = hub.crew.digest(agent, task)
    assert len(digest) <= DIGEST_CHARS and "[digest cut short]" not in digest
    assert f" ... (the whole goal: board_read #{goal})" in digest  # the goal gives way first, then the related posts
    assert "Related posts on the board, the closest with their text" in digest


def test_when_what_a_digest_always_holds_is_too_long_it_is_cut_and_says_so(hub, monkeypatch):
    monkeypatch.setattr(crew_module, "DIGEST_CHARS", 1500)
    hub.board.set("goal", "Find the NaN. " + "g" * 5000)
    task, agent = started(hub, "Look at the loss")
    digest = hub.crew.digest(agent, task)
    assert len(digest) <= 1500 and digest.startswith("Goal of the swarm: Find the NaN. ggg")
    assert digest.endswith("\n[digest cut short]")


def test_every_board_tool_answer_is_cut_as_the_file_tools_are(tmp_path):
    client = SimpleNamespace(get=lambda path, **params: [{"topic": f"topic-{n}", "posts": n} for n in range(2000)])
    tools = SwarmTools(tmp_path, "none", ToolsConfig(max_output_chars=1000), client, {"forum": "f"})
    answer = tools.call("board_topics", "{}")  # a tool that cuts nothing itself
    assert "chars omitted" in answer and len(answer) < 1100
    code = SimpleNamespace(get=lambda path, **params: "x" * 5000, post=None)
    shared = ResourceTools(tmp_path, "none", ToolsConfig(max_output_chars=1000), code)  # a user's own Claude Code
    assert "chars omitted" in shared.call("code_read", json.dumps({"project": "SeeSawML"}))


def test_every_answer_of_the_admin_s_tools_is_cut_too(hub, monkeypatch):
    monkeypatch.setattr(admin_module, "OUTPUT_CHARS", 500)
    for number in range(30):
        start(hub, f"A task with a title long enough to fill the list {number}", model="claude", name=f"agent-{number}")
    answer, meter = AdminTools(Direct(hub, ADMIN)).call("agents", "{}").split("\n\n[meter] ")
    assert "chars omitted" in answer and len(answer) < 600 and "agent(s) at work" in meter  # cut, then metered


def test_the_admin_lists_every_agent_it_started_with_its_task_in_the_order_it_started_them(hub):
    tools = AdminTools(Direct(hub, ADMIN))
    assert tools.call("agents", "{}").startswith("No agent was started yet.\n\n[meter] $0.00 of $5 ")
    first = start(hub, "Find the NaN", model="claude")
    second = start(hub, "Check the loader", model="claude")
    hub.crew.schedule()
    hub.board.update_task(first, status="done")
    assert tools.call("agents", "{}").splitlines()[:2] == [
        f"task t{first} done find-the-nan on claude: Find the NaN",
        f"task t{second} working check-the-loader on claude: Check the loader",
    ]


def test_knowledge_read_names_a_document_s_top_and_text_files_and_counts_the_rest_by_folder():
    entries = [{"path": "text.md", "bytes": 10}, {"path": "meta.json", "bytes": 5}, {"path": "paper.pdf", "bytes": 99}]
    entries += [{"path": f"figures/f{n}.pdf", "bytes": 1} for n in range(800)]
    entries += [{"path": f"source/s{n}.tex", "bytes": 2} for n in range(1000)] + [
        {"path": "source/main.tex", "bytes": 3}
    ]
    line = files_line(entries)
    assert line.startswith(
        "Files: meta.json (5 bytes), text.md (10 bytes), paper.pdf (99 bytes), source/main.tex (3 bytes), "
    )
    assert line.endswith("; and 800 more in figures/, 964 more in source/") and len(line) < 2000
    assert files_line(entries[:3]) == "Files: meta.json (5 bytes), text.md (10 bytes), paper.pdf (99 bytes)"


def test_knowledge_topics_names_the_most_used_and_narrows_them_by_words(tmp_path):
    topics = [{"topic": f"topic-{n}", "documents": 5000 - n} for n in range(2000)] + [
        {"topic": "Jet tagging", "documents": 1}
    ]
    answers = {"/api/knowledge/topics": topics, "/api/knowledge/aliases": {}}
    tools = SwarmTools(tmp_path, "none", ToolsConfig(), SimpleNamespace(get=lambda path, **params: answers[path]), {})
    said = tools._knowledge_topics()
    assert said.startswith("topic-0 (5000), topic-1 (4999), ") and "topic-599 (" in said and "topic-600 (" not in said
    assert said.endswith("; and 1401 more, of fewer documents: match narrows them")
    assert tools._knowledge_topics(match=" jet ") == "Jet tagging (1)"
    assert tools._knowledge_topics(match="nothing") == "No topic of the base has nothing in its name."


def test_arxiv_search_shortens_the_abstracts_when_many_papers_come_back(tmp_path):
    papers = [
        {
            "id": f"2401.{n:05d}",
            "year": "2024",
            "title": f"Paper {n}",
            "authors": ["A. Author"],
            "abstract": "word " * 300,
        }
        for n in range(30)
    ]
    waited = []
    client = SimpleNamespace(get=lambda path, timeout, **params: waited.append(timeout) or papers[: params["max"]])
    tools = SwarmTools(tmp_path, "none", ToolsConfig(), client, {})
    many = [line for line in tools._arxiv_search("ti:jets", max=30).splitlines() if line.startswith("  ")]
    few = [line for line in tools._arxiv_search("ti:jets", max=2).splitlines() if line.startswith("  ")]
    assert waited == [180.0, 180.0]  # arXiv's turn may take a while: one request at a time, the searches first
    assert len(many) == 30 and all(len(line) <= 2 + 800 and line.endswith("...") for line in many)
    assert len(few) == 2 and all(1000 < len(line) <= 2 + 1200 for line in few)


def test_a_get_of_the_hub_waits_as_long_as_its_caller_says(monkeypatch):
    sent = []

    def request(method, url, **kwargs):
        sent.append((method, url, kwargs["params"], kwargs["timeout"]))
        return httpx.Response(200, json={"papers": []})

    monkeypatch.setattr(client_module.httpx, "request", request)
    hub = HubClient(0, "token", base="http://hub")
    assert hub.get("/api/knowledge/arxiv", timeout=180.0, q="ti:jets") == {"papers": []}
    hub.get("/api/state")
    assert sent == [
        ("GET", "http://hub/api/knowledge/arxiv", {"q": "ti:jets"}, 180.0),
        ("GET", "http://hub/api/state", {}, client_module.TIMEOUT),
    ]


def test_a_claude_session_in_read_or_write_mode_hears_what_its_bash_and_run_take(tmp_path):
    tools = SwarmTools(tmp_path, "none", ToolsConfig(), SimpleNamespace(), {"forum": "f"})
    assert RUN_GUIDE not in tools.instructions()
    checked = Checking(tools, tmp_path)  # what the board's MCP server serves a session in read or write mode
    assert checked.instructions() == f"{tools.instructions()}\n\n{RUN_GUIDE}" and "run" in checked.upfront
    assert (
        "git -C, a pipe, &&, ;, cd or a redirect is refused" in RUN_GUIDE and "use run: bash in a sandbox" in RUN_GUIDE
    )


def test_an_agent_hears_of_indico_in_a_rule_only_when_it_has_its_tools(hub):
    _, agent = started(hub, "Find the NaN")
    budget = hub.crew.budget(agent.name)
    assert "Indico" not in member.preamble(agent.name, "read", [], "Digest", budget)
    rule = member.preamble(agent.name, "read", [], "Digest", budget, indico=["indico_search", "indico_event"])
    assert "\n11. You can read CERN's Indico with indico_search, indico_event, as the owner of this subforum" in rule
    both = member.preamble(agent.name, "read", [], "Digest", budget, atlas=["aos_search"], indico=["indico_read"])
    assert both.index("\n11. You can read ATLAS Search") < both.index("\n12. You can read CERN's Indico")
