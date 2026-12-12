"""The limits of what the agents read: a digest that fits section by section and always keeps the crew, tool answers
cut as the file tools' are, the long ones shortened where they are made, the scribe's material newest first, and
what agents hear of their tools.
"""

import json
from types import SimpleNamespace

import httpx
import pytest
from test_crew import ROLES, make_swarm
from test_teamwork import ADMIN, Direct

from f9_ai.agents.tools import ToolsConfig
from f9_ai.swarm import admin as admin_module
from f9_ai.swarm import client as client_module
from f9_ai.swarm import crew as crew_module
from f9_ai.swarm import member
from f9_ai.swarm.admin import AdminTools
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.crew import (
    AREA_GOAL_CHARS,
    CHECKPOINT_CHARS,
    DIGEST_CHARS,
    INPUT_CHARS,
    INPUT_MIN,
    clipped,
    inputs_section,
    listed,
    related_section,
)
from f9_ai.swarm.mcp import RUN_GUIDE, Checking
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.resources import ResourceTools
from f9_ai.swarm.tools import SwarmTools, files_line

CHANGES = "Changes: commit abc1234 on branch swarm/nan/t1-worker-1, so that a later task builds on them."
WORKER = Actor("worker-1", "member")


@pytest.fixture
def hub(config_file, tmp_path, monkeypatch):
    """Return a hub with two workers, a reviewer and the scribe."""
    roster = {"worker": ("claude", 2), "reviewer": ("claude", 1), "scribe": ("claude", 1)}
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, roster)
    yield hub
    hub.board.close()


def started(hub, title, after=()):
    """Return a task of `title` that waits for `after`, started, and the actor of its agent."""
    task = hub.add_task(ADMIN, {"title": title, "role": "worker", "after": list(after)})
    hub.crew.schedule()
    return task, Actor(hub.board.get_task(task)["assignee"], "member")


def test_the_results_a_task_builds_on_share_the_room_and_keep_where_their_work_is():
    inputs = [
        (f"- task t{n} done: #{n} [conclusion] Part {n} (by worker-1):", "x" * 3000 + f"\n{CHANGES}") for n in range(15)
    ]
    assert f"each whole up to {INPUT_CHARS} characters" in inputs_section(inputs[:2], 50_000)  # room for them all
    shared = inputs_section(inputs, 12_000)
    assert len(shared) <= 12_000 and all(f"- task t{n} done:" in shared for n in range(15))  # every one, shorter
    assert shared.count(CHANGES) == 15 and f"each whole up to {INPUT_CHARS} characters" not in shared
    tight = inputs_section(inputs, 1000)  # far too little room: each its start, and where its work is
    assert f"each whole up to {INPUT_MIN} characters" in tight and tight.count(CHANGES) == 15
    assert inputs_section([("- task t3 failed, no result: Part 3", "")], 100).endswith(
        "\n- task t3 failed, no result: Part 3"
    )
    assert inputs_section([], 100) == ""


def test_related_posts_give_way_their_texts_first_the_furthest_first_then_the_furthest_posts():
    posts = [(f"- #{n} [finding] Finding {n} (by worker-1)", "z" * 400 if n <= 3 else "") for n in range(1, 9)]
    full = related_section(posts, 10_000)
    assert full.count("z" * 400) == 3 and "Finding 8" in full
    fewer = related_section(posts, len(full) - 200)
    assert "Finding 2 (by worker-1): " + "z" * 400 in fewer and "Finding 3 (by worker-1): z" not in fewer
    titles = related_section(posts, 400)  # no text fits, nor every title: the closest
    assert "z" not in titles and "Finding 1 " in titles and "Finding 8" not in titles
    assert related_section(posts, 50) == ""


def test_a_list_names_what_fits_and_says_how_many_more_there_are():
    lines = [f"- #{n} Conclusion {n}" for n in range(100, 0, -1)]
    text = listed("Accepted:", lines, 300, "older accepted conclusions")
    assert len(text) <= 300 and text.startswith("Accepted:\n- #100 Conclusion 100\n- #99 ")
    assert text.endswith(" older accepted conclusions, not shown here: board_search finds them")
    assert listed("Rejected:", [], 300, "older rejected conclusions") == "Rejected:\n- none"
    assert clipped("a  b\n c", 10) == "a b c" and clipped("x" * 20, 10) == "x" * 7 + "..."


def test_a_digest_keeps_the_crew_and_every_input_when_the_results_it_builds_on_are_long(hub):
    parts = []
    for number in range(20):
        task = hub.add_task(ADMIN, {"title": f"Part {number}", "role": "worker"})
        body = "w" * 4000 + f"\n{CHANGES}"  # longer than a post of the test's config: as a long one may be
        post = hub.board.post("worker-1", "conclusion", f"Part {number} works", body=body, whole=True)
        hub.board.update_task(task, status="done", result=post)
        parts.append(task)
    last, agent = started(hub, "Put the parts together", parts)
    digest = hub.crew.digest(agent, last)
    assert len(digest) <= DIGEST_CHARS and "[digest cut short]" not in digest
    assert all(f"- task t{task} done: " in digest for task in parts) and digest.count(CHANGES) == 20
    share = int(digest.split("each whole up to ")[1].split(" ")[0])
    assert INPUT_MIN < share < INPUT_CHARS  # they share the room
    assert "The crew, by role;" in digest and "- worker (worker-1, worker-2; reads files): " in digest


def test_when_what_a_digest_always_holds_is_too_long_the_cut_spares_the_crew(hub, monkeypatch):
    monkeypatch.setattr(crew_module, "DIGEST_CHARS", 1500)
    hub.board.set("goal", "Find the NaN. " + "g" * 5000)
    task, agent = started(hub, "Look at the loss")
    digest = hub.crew.digest(agent, task)
    assert len(digest) <= 1500 and digest.startswith("Goal of the swarm: Find the NaN. ggg")
    assert "\n[digest cut short]\n\nThe crew, by role;" in digest  # the cut falls before the crew
    assert digest.endswith(hub.crew.crew_section())  # which it keeps whole


def test_a_digest_gives_the_checkpoint_up_to_its_limit_and_where_to_read_the_rest(hub):
    body = "Established: #3. " + "c" * 6000
    checkpoint = hub.board.post("scribe-1", "checkpoint", "Checkpoint 1", body=body, whole=True)
    hub.board.set("checkpoint_post", str(checkpoint))
    task, agent = started(hub, "Bisect the loss terms")
    digest = hub.crew.digest(agent, task)
    assert f"The checkpoint #{checkpoint} the swarm continues from:\nEstablished: #3. ccc" in digest
    assert f"{body[:CHECKPOINT_CHARS]} ... (read the rest with board_read #{checkpoint})" in digest
    assert body[: CHECKPOINT_CHARS + 1] not in digest


def test_a_planner_reads_each_area_s_sub_goal_up_to_its_limit(hub):
    goal = "Curate the jet papers: " + "j" * 1000
    hub.board.set("subforums", json.dumps({"jets": {"goal": goal, "lead": "worker-2", "state": "open"}}))
    sections = hub.crew.planning_sections({"kind": "dispatch", "subforum": ""})
    [areas] = [section for section in sections if section.startswith("The open subforums")]
    assert f"- jets (lead worker-2): {goal[: AREA_GOAL_CHARS - 3]}...\n" in f"{areas}\n"


def test_the_scribe_s_material_lists_the_newest_conclusions_first_and_says_how_many_it_leaves_out(hub, monkeypatch):
    monkeypatch.setattr(crew_module, "MATERIAL_CHARS", 2500)
    posts = [hub.post(WORKER, {"type": "conclusion", "title": f"Result {n}", "body": "r" * 300}) for n in range(15)]
    hub.decide(ADMIN, {"posts": posts, "verdict": "accepted", "reason": "They hold"})
    detail = hub.board.get_task(hub.crew.draft("checkpoint"))["detail"]
    assert len(detail) <= 2500
    accepted = detail.split("Accepted conclusions, the knowledge base, the newest first:\n")[1].split("\n\n")[0]
    assert accepted.startswith(f"- #{posts[-1]} Result 14 (worker-1): rrr")  # the newest first
    assert f"- #{posts[0]} Result 0 " not in accepted  # the oldest left out, and said so
    assert accepted.endswith(" older accepted conclusions, not shown here: board_search finds them")
    assert "Rejected conclusions:\n- none" in detail and "Work still open:\n- none" in detail


def test_every_board_tool_answer_is_cut_as_the_file_tools_are(tmp_path):
    client = SimpleNamespace(get=lambda path, **params: [{"topic": f"topic-{n}", "posts": n} for n in range(2000)])
    tools = SwarmTools(tmp_path, "none", ToolsConfig(max_output_chars=1000), client, {"kind": "work", "forum": "f"})
    answer = tools.call("board_topics", "{}")  # a tool that cuts nothing itself
    assert "chars omitted" in answer and len(answer) < 1100
    code = SimpleNamespace(get=lambda path, **params: "x" * 5000, post=None)
    shared = ResourceTools(tmp_path, "none", ToolsConfig(max_output_chars=1000), code)  # a user's own Claude Code
    assert "chars omitted" in shared.call("code_read", json.dumps({"project": "SeeSawML"}))


def test_every_answer_of_the_admin_s_tools_is_cut_too(hub, monkeypatch):
    monkeypatch.setattr(admin_module, "OUTPUT_CHARS", 500)
    for number in range(30):
        hub.add_task(ADMIN, {"title": f"A task with a title long enough to fill the list {number}", "role": "worker"})
    answer = AdminTools(Direct(hub, ADMIN)).call("tasks", "{}")
    assert "chars omitted" in answer and len(answer) < 600


def test_the_admin_lists_the_tasks_not_over_and_the_latest_that_are(hub):
    tools = AdminTools(Direct(hub, ADMIN))
    waiting = [hub.add_task(ADMIN, {"title": f"Open {number}", "role": "worker"}) for number in range(3)]
    done = []
    for number in range(15):
        task = hub.add_task(ADMIN, {"title": f"Done {number}", "role": "worker"})
        hub.board.update_task(task, status="done")
        done.append(task)
    said = tools.call("tasks", "{}")
    assert all(f"task t{task} " in said for task in waiting)
    assert "\nOver: 15 done; the latest 10, and status lists them all:\n" in said
    assert f"task t{done[-1]} " in said and f"task t{done[0]} " not in said
    finished = tools.call("tasks", json.dumps({"status": "done"})).splitlines()
    assert len(finished) == 15 and finished[0].startswith(f"task t{done[-1]} ")  # the newest first
    assert tools.call("tasks", json.dumps({"status": "finished"})).startswith("Error: A status is one of open, ")
    assert tools.call("tasks", json.dumps({"area": "jets"})) == "No tasks."
    assert tools.call("tasks", json.dumps({"area": "across", "status": "open"})).count("\n") == 2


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
    tools = SwarmTools(
        tmp_path, "none", ToolsConfig(), SimpleNamespace(get=lambda path, **params: answers[path]), {"kind": "work"}
    )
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
    tools = SwarmTools(tmp_path, "none", ToolsConfig(), client, {"kind": "work"})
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
    tools = SwarmTools(tmp_path, "none", ToolsConfig(), SimpleNamespace(), {"kind": "work", "forum": "f"})
    assert RUN_GUIDE not in tools.instructions()
    checked = Checking(tools, tmp_path)  # what the board's MCP server serves a session in read or write mode
    assert checked.instructions() == f"{tools.instructions()}\n\n{RUN_GUIDE}" and "run" in checked.upfront
    assert (
        "git -C, a pipe, &&, ;, cd or a redirect is refused" in RUN_GUIDE and "use run: bash in a sandbox" in RUN_GUIDE
    )


def test_an_agent_hears_of_indico_in_a_rule_only_when_it_has_its_tools(hub):
    actor = hub.board.actor("worker-1")
    spec = member.spec_of(hub.config.roles, actor)
    assert "Indico" not in member.preamble(actor, spec, [], "Digest")
    rule = member.preamble(actor, spec, [], "Digest", indico=["indico_search", "indico_event"])
    assert "\n11. You can read CERN's Indico with indico_search, indico_event, as the owner of this subforum" in rule
    both = member.preamble(actor, spec, [], "Digest", atlas=["aos_search"], indico=["indico_read"])
    assert both.index("\n11. You can read ATLAS Search") < both.index("\n12. You can read CERN's Indico")
