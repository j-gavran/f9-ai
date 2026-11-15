import json
import os
import stat
from types import SimpleNamespace

import pytest
from fake_mcp import FakeMcp
from test_crew import ROLES, STAFF, add_task, make_swarm
from test_team_loop import Scripted
from test_teamwork import Direct

from f9_swarm.agents.runs import Run
from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.atlas.search import AtlasConfig, AtlasTools, McpClient, McpError
from f9_swarm.cli import daemon as daemon_cli
from f9_swarm.config import load_config
from f9_swarm.swarm import member, runner
from f9_swarm.swarm.admin import briefing
from f9_swarm.swarm.pool import ATLAS
from f9_swarm.swarm.powers import Actor
from f9_swarm.swarm.tools import SwarmTools

TOKEN = "pat-of-tests"  # noqa: S105  the fake server's, no real one


@pytest.fixture
def server():
    found = FakeMcp(TOKEN)
    yield found
    found.shutdown()


@pytest.fixture
def config(config_file, tmp_path, server):
    """Return a config whose private folder is in `tmp_path`, and whose ATLAS Search is the fake server."""
    private = tmp_path / "private"
    private.mkdir()
    return load_config(config_file(cern={"private_dir": str(private)}, atlas={"url": server.url}))


@pytest.mark.parametrize("events", [False, True])
def test_the_client_speaks_mcp_over_http_in_json_or_events(server, events):
    server.events = events
    client = McpClient(server.url, TOKEN, 10)
    client.open()
    assert [tool["name"] for tool in client.tools()] == ["aos_describe", "aos_search", "rucio_submit"]  # two pages
    assert client.call("aos_search", {"query": "ttH"}) == "8 records for ttH: ANA-SUSY-2019-09"
    with pytest.raises(McpError, match="No such scope"):
        client.call("aos_describe", {"scope": "nowhere"})
    with pytest.raises(McpError, match="No such method"):
        client.request("resources/list", {})
    initialized = server.seen[1]
    assert initialized["message"] == {"jsonrpc": "2.0", "method": "notifications/initialized"}
    later = server.seen[-1]["headers"]
    assert (later["Mcp-Session-Id"], later["MCP-Protocol-Version"]) == ("session-1", "2025-03-26")  # the server's


def test_a_wrong_token_or_no_server_is_an_error(server):
    with pytest.raises(McpError, match="refused the token, HTTP 401"):
        McpClient(server.url, "wrong", 10).open()
    with pytest.raises(McpError, match="did not answer"):
        McpClient("http://127.0.0.1:9/mcp/", TOKEN, 2).open()


def test_an_agent_gets_the_read_only_tools_of_atlas_search_alone(server, tmp_path):
    reads = AtlasTools.connect(AtlasConfig(url=server.url), TOKEN)
    assert list(reads.specs) == ["aos_describe", "aos_search"]  # never rucio_submit, which submits jobs
    task = {"id": 1, "kind": "work"}
    tools = SwarmTools(tmp_path, "read", ToolsConfig(max_output_chars=1000), SimpleNamespace(), task, atlas=reads)
    names = [schema["function"]["name"] for schema in tools.schemas()]
    assert "aos_search" in names and "rucio_submit" not in names
    search = next(schema["function"] for schema in tools.schemas() if schema["function"]["name"] == "aos_search")
    assert search["parameters"]["required"] == ["query"]  # its schema, as the server gives it
    assert tools.call("aos_search", json.dumps({"query": "ttH"})).startswith("8 records for ttH: ANA-")
    assert "chars omitted" in tools.call("aos_search", json.dumps({"query": "x" * 2000}))  # cut, as any tool's
    assert tools.call("aos_describe", json.dumps({"scope": "nowhere"})) == "Error: No such scope."
    assert tools.call("rucio_submit", "{}").startswith("Error: tool 'rucio_submit' is unknown")
    assert tools.call("aos_search", "not json").startswith("Error: arguments are not valid JSON")


def test_a_claude_agent_gets_the_server_in_its_private_mcp_config(config, tmp_path, monkeypatch):
    sessions = []

    configs = []

    class Session:
        def __init__(self, claude, model, effort, options, before_turn=None):
            sessions.append(options)

        def execute(self, run, store):
            path = sessions[-1].mcp_config
            configs.append((stat.S_IMODE(os.stat(path).st_mode), json.loads(path.read_text())))
            return "Done."

    monkeypatch.setattr(member, "ClaudeSession", Session)
    (tmp_path / "logs").mkdir()
    task = {"id": 3, "kind": "work", "role_kinds": ["work"]}
    client = SimpleNamespace(token="not-a-token", get=lambda path: {})  # noqa: S106  the session never starts
    claude = config.model("claude")
    member.claude_session(
        config,
        claude,
        None,
        tmp_path,
        client,
        task,
        Run.new("Work.", "full", tmp_path, "Work."),
        None,
        None,
        "Work.",
        atlas=TOKEN,
    )
    mode, written = configs[0]
    assert mode == 0o600  # it holds the token
    assert not (tmp_path / "logs" / "mcp-t3.json").exists()  # nor does it outlive the session
    server = written["mcpServers"]["atlas"]
    assert server == {"type": "http", "url": config.atlas.url, "headers": {"Authorization": f"Bearer {TOKEN}"}}
    allowed = sessions[0].mcp_tools
    assert [name for name in allowed if name.startswith("mcp__atlas__")] == [
        "mcp__atlas__aos_describe", "mcp__atlas__aos_search", "mcp__atlas__aos_inspect", "mcp__atlas__aos_aggregate",
    ]  # fmt: skip
    member.claude_session(
        config, claude, None, tmp_path, client, task, Run.new("Work.", "full", tmp_path, "Work."), None, None, "Work."
    )
    assert "atlas" not in configs[1][1]["mcpServers"] and not any("atlas" in n for n in sessions[1].mcp_tools)


def test_an_agent_reads_atlas_search_only_when_its_owner_and_its_runner_s_user_added_it(config):
    assert member.atlas_token(config, {"atlas": True}) is None  # its runner's user has no token
    config.atlas.token_path(config.cern.private()).write_text(f"{TOKEN}\n")
    assert member.atlas_token(config, {"atlas": True}) == TOKEN
    assert member.atlas_token(config, {"atlas": False}) is None  # its owner did not add it
    assert member.atlas_token(config, {}) is None  # a hub before it


def test_a_runner_says_whether_its_user_added_atlas_search(config, monkeypatch):
    monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    assert runner.readiness(config)[ATLAS] == "no token of ATLAS Search: `f9-swarm login` adds it"
    config.atlas.token_path(config.cern.private()).write_text(f"{TOKEN}\n")
    assert runner.readiness(config)[ATLAS] is None


def answers(*given):
    """Return a function that answers the questions of `login` with `given`, in turn, and keeps the questions."""
    asked = []
    left = list(given)

    def ask(question):
        asked.append(question)
        return left.pop(0)

    ask.asked = asked
    return ask


def test_login_adds_keeps_or_removes_the_token_of_atlas_search(config, server):
    path = config.atlas.token_path(config.cern.private())
    assert daemon_cli.ask_atlas(config, answers(""), lambda prompt: TOKEN).startswith("ATLAS Search is not added")
    assert not path.exists()  # no by default
    said = daemon_cli.ask_atlas(config, answers("y"), lambda prompt: "wrong")
    assert said.startswith("ATLAS Search is not added: ") and "refused the token" in said and not path.exists()
    said = daemon_cli.ask_atlas(config, answers("y"), lambda prompt: f" {TOKEN} ")
    assert said.startswith(
        f"ATLAS Search is added, with your token in {path}: your agents get aos_describe, aos_search"
    )
    assert "the server lacks aos_inspect, aos_aggregate" in said
    assert path.read_text() == f"{TOKEN}\n" and stat.S_IMODE(os.stat(path).st_mode) == 0o600
    ask = answers("")
    assert (
        daemon_cli.ask_atlas(config, ask, lambda prompt: pytest.fail("no token asked"))
        == "Your agents read ATLAS Search."
    )
    assert ask.asked == [f"Keep ATLAS Search for your agents, with your token in {path}? [Y/n] "]
    assert daemon_cli.ask_atlas(config, answers("n"), lambda prompt: TOKEN).startswith("ATLAS Search is removed")
    assert not path.exists()


def test_login_adds_nothing_when_the_server_offers_none_of_the_tools(config, server, monkeypatch):
    config.atlas.tools = ["aos_inspect"]
    said = daemon_cli.ask_atlas(config, answers("y"), lambda prompt: TOKEN)
    assert said == "ATLAS Search is not added: the server offers your token none of aos_inspect."
    assert not config.atlas.token_path(config.cern.private()).exists()


def test_an_agent_on_a_local_model_reads_atlas_search_in_its_loop(config_file, tmp_path, monkeypatch, server):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("m", 1)})
    try:
        private = tmp_path / "private"
        private.mkdir()
        hub.config.cern.private_dir = str(private)
        hub.config.atlas.url = server.url
        assert hub.state()["atlas"] is False  # its owner, who runs the hub, has no token
        hub.config.atlas.token_path(private).write_text(f"{TOKEN}\n")
        assert hub.state()["atlas"] is True
        monkeypatch.setattr(hub.crew.executor, "atlas", lambda: False)  # on the swarm: as the owner's runner says
        assert hub.state()["atlas"] is False
        monkeypatch.undo()
        task = add_task(hub, "Find the ttH analyses")
        hub.crew.schedule()
        agent = hub.board.get_task(task)["assignee"]
        report = {"outcome": "done", "title": "One ttH analysis is ANA-SUSY-2019-09", "body": "From ATLAS Search."}
        model = Scripted([("aos_search", {"query": "ttH"}), ("report", report)])
        monkeypatch.setattr(member, "connect", lambda *args: model)
        assert member.work(hub.config, hub.directory, Direct(hub, Actor(agent, "member")), task, "m") == 0
        assert {"aos_describe", "aos_search"} <= set(model.tools) and "rucio_submit" not in model.tools
        answer = model.seen[1][-1]["content"]
        assert answer == "8 records for ttH: ANA-SUSY-2019-09"  # from the server, as the tool's result
        assert hub.board.get_task(task)["status"] == "review"
    finally:
        hub.board.close()


def owned(hub, tmp_path, server, token=True):
    """Point `hub` at a private folder in `tmp_path` and at the fake server, with its owner's token if `token`."""
    private = tmp_path / "private"
    private.mkdir(exist_ok=True)
    hub.config.cern.private_dir = str(private)
    hub.config.atlas.url = server.url
    path = hub.config.atlas.token_path(private)
    if token:
        path.write_text(f"{TOKEN}\n")
    else:
        path.unlink(missing_ok=True)


def test_an_agent_hears_of_atlas_search_only_when_it_has_its_tools(config_file, tmp_path, monkeypatch, server):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("m", 2), "reviewer": ("claude", 1)})
    try:
        actor = hub.board.actor("worker-1")
        spec = member.spec_of(hub.config.roles, actor)
        assert "ATLAS" not in member.preamble(actor, spec, [], "Digest")
        rule = member.preamble(actor, spec, [], "Digest", atlas=["aos_describe", "aos_search"])
        assert "\n11. You can read ATLAS Search with aos_describe, aos_search: ATLAS's internal notes" in rule
        assert "knowledge base" not in rule  # a swarm without one
        both = member.preamble(actor, spec, [], "Digest", atlas=["aos_search"], knowledge=True)
        assert "\n11. The swarm has a knowledge base of external sources" in both  # every agent hears of it, first
        assert "When your task needs what such a source says, search it with" in both
        assert "never write in its folder" in both
        assert "\n12. You can read ATLAS Search with aos_search" in both
        owned(hub, tmp_path, server)
        sessions = []

        def session(config, model, effort, directory, client, task, run, store, beat, prompt, *rest):
            sessions.append((prompt, rest[-1]))
            return "Done."

        monkeypatch.setattr(member, "claude_session", session)
        for token in (True, False):
            owned(hub, tmp_path, server, token)
            post = hub.post(Actor("worker-1", "member"), {"type": "conclusion", "title": f"Clamp p, {token}"})
            review = hub.board.add_task("hub", f"Review #{post}", role="reviewer", kind="review", post=post)
            hub.crew.schedule()
            reviewer = hub.board.get_task(review)["assignee"]
            assert member.work(hub.config, hub.directory, Direct(hub, Actor(reviewer, "member")), review, "claude") == 0
        (with_token, given), (without, none) = sessions
        assert (
            given == TOKEN
            and "11. You can read ATLAS Search with aos_describe, aos_search, aos_inspect, " in with_token
        )
        assert none is None and "ATLAS" not in without  # its owner did not add it: no rule, no server
        owned(hub, tmp_path, server)
        hub.config.atlas.url = "http://127.0.0.1:9/mcp/"  # unreachable now
        task = add_task(hub, "Find the ttH note")
        hub.crew.schedule()
        model = Scripted([("report", {"outcome": "done", "title": "No note found", "body": "Searched."})])
        monkeypatch.setattr(member, "connect", lambda *args: model)
        agent = hub.board.get_task(task)["assignee"]
        assert member.work(hub.config, hub.directory, Direct(hub, Actor(agent, "member")), task, "m") == 0
        assert "ATLAS" not in model.seen[0][0]["content"] and "aos_search" not in model.tools  # no tools, no rule
    finally:
        hub.board.close()


def test_the_planners_and_the_admin_hear_of_atlas_search_only_when_its_owner_added_it(
    config_file, tmp_path, monkeypatch, server
):
    hub = make_swarm(
        config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, {"worker": ("m", 1), "dispatcher": ("claude", 1)}
    )
    try:
        owned(hub, tmp_path, server, token=False)
        plan = hub.board.add_task("hub", "Plan tasks for the idle agents", role="dispatcher", kind="dispatch")
        work = add_task(hub, "Find the ttH note")
        hub.crew.schedule()
        planner, worker = (Actor(hub.board.get_task(found)["assignee"], "member") for found in (plan, work))
        line = "The agents of this subforum may read ATLAS Search, ATLAS's internal notes, meetings, papers, code"
        assert line not in hub.crew.digest(planner, plan) and "ATLAS Search" not in briefing(hub.crew)
        owned(hub, tmp_path, server)
        assert line in hub.crew.digest(planner, plan) and line not in hub.crew.digest(worker, work)
        assert "\n- ATLAS Search: your agents may read ATLAS's internal notes, meetings, papers, code" in briefing(
            hub.crew
        )
        monkeypatch.setattr(hub.crew.executor, "atlas", lambda: False)  # on the swarm, as its owner's runner says
        assert line not in hub.crew.digest(planner, plan)
    finally:
        hub.board.close()
