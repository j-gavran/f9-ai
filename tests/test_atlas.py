import json
import os
import stat
from types import SimpleNamespace
from typing import Any

import pytest
from fake_mcp import FakeMcp
from test_crew import ROLES, STAFF, add_task, make_swarm
from test_team_loop import Scripted
from test_teamwork import Direct

from f9_ai.agents.runs import Run
from f9_ai.agents.tools import ToolsConfig
from f9_ai.atlas.search import AtlasConfig, AtlasTools, McpClient, McpError, compact
from f9_ai.cli import daemon as daemon_cli
from f9_ai.config import load_config
from f9_ai.swarm import mcp as mcp_module
from f9_ai.swarm import member, runner
from f9_ai.swarm import subagent as subagent_module
from f9_ai.swarm import tools as tools_module
from f9_ai.swarm.admin import briefing
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.client import HubError
from f9_ai.swarm.hub import route
from f9_ai.swarm.indico import IndicoError
from f9_ai.swarm.pool import ATLAS
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.services import Relayed, relayed
from f9_ai.swarm.tools import SwarmTools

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


def chunk(offset: int, text: str) -> dict[str, Any]:
    """Return a passage of a record, as the search engine of ATLAS Search gives it."""
    return {
        "_index": "i",
        "_id": "x",
        "_nested": {"field": "chunks", "offset": offset},
        "_score": 1.0,
        "_source": {"text": text},
    }


def test_atlas_answers_come_as_plain_lines_without_the_search_engines_wrapping():
    hit = {
        "_index": "atlas-web_v4", "_id": "web_1", "_score": 58.4,
        "_source": {"date": "2026-08-14", "source": "cern_mkdocs", "title": "Systematic variation", "url": "https://a/b"},
        "inner_hits": {"matched_chunk": {"hits": {"hits": [chunk(4, "hdamp  =\n258.75 " + "x" * 900)], "total": {"value": 3}}}},
    }  # fmt: skip
    note = {"_id": "ANA-TOPQ-2017-17-INT1#tab:samples", "_source": {"source": "po_notes", "title": "Samples", "url": "https://c", "ref_code": "ANA-TOPQ-2017-17-INT1"}}  # fmt: skip
    found = json.dumps({"hits": [hit, note], "total": {"value": 46681, "relation": "eq"}, "max_score": 58.4})
    lines = compact("aos_search", found).splitlines()
    assert lines[:3] == [
        "2 of 46681 records:",
        "1. Systematic variation [2026-08-14, cern_mkdocs] id: web_1",
        "   https://a/b",
    ]
    assert lines[3].startswith("   hdamp = 258.75 xxx") and lines[3].endswith("...") and len(lines[3]) == 3 + 800
    assert lines[4:] == [
        "2. Samples [po_notes, ANA-TOPQ-2017-17-INT1] id: ANA-TOPQ-2017-17-INT1#tab:samples",
        "   https://c",
    ]
    assert len(compact("aos_search", found)) < len(found) / 2 + 400
    record = {
        "_id": "atlas_talk_25553",
        "_source": {"title": "Top radiation", "url": "https://t/25553", "author": ["A. B"], "tags": "", "meta": {"k": [1]}},
        "inner_hits": {"passages": {"hits": {"hits": [chunk(1, "second"), chunk(0, "first")], "total": {"value": 5}}}},
    }  # fmt: skip
    edges = {"_source": {"rel_type": "IN_GROUP", "dst_id": "TOPQ", "weight": 1.0}}
    wrapped = [
        {"_shards": {}, "hits": {"hits": [record]}},
        {"_shards": {}, "hits": {"hits": [edges]}, "aggregations": {}},
    ]
    assert compact("aos_inspect", json.dumps(wrapped)) == (
        'Top radiation\nid: atlas_talk_25553\nurl: https://t/25553\nauthor: ["A. B"]\nmeta: {"k":[1]}\n'
        "Passages 2 of 5:\nfirst\nsecond\nRelations:\n- IN_GROUP TOPQ (weight 1.0)"
    )  # the passages in their order in the record
    assert compact("aos_describe", '{"guidance": "Five tools"}') == '{"guidance": "Five tools"}'  # as it came
    assert compact("aos_search", '{"took": 3}') == '{"took": 3}'  # a shape it did not have before
    assert compact("aos_inspect", "[]") == "[]"
    assert compact("aos_search", "not json") == "not json"


def test_a_call_that_atlas_search_did_not_route_to_its_tool_is_tried_once_more(tmp_path, monkeypatch):
    monkeypatch.setattr(tools_module, "ATLAS_RETRY", 0)
    said: list[str] = []

    class Flaky:
        def __init__(self) -> None:
            self.specs = {"aos_search": ("Finds ATLAS records.", {"type": "object", "properties": {}})}

        def call(self, name: str, arguments: dict[str, Any]) -> str:
            said.append(arguments["query"])
            if arguments["query"] == "lost" or len(said) == 1:
                raise McpError("Unknown tool: 'aos_search'")
            if arguments["query"] == "bad":
                raise McpError("no such index [atlas-kb-nowhere]")
            if arguments["query"] == "none":
                return json.dumps({"hits": [], "total": {"value": 0, "relation": "eq"}, "max_score": None})
            return "8 records"

    tools = SwarmTools(tmp_path, "read", ToolsConfig(), SimpleNamespace(), {"id": 1, "kind": "work"}, atlas=Flaky())
    assert tools.call("aos_search", json.dumps({"query": "ttH"})) == "8 records" and said == ["ttH", "ttH"]
    assert tools.call("aos_search", json.dumps({"query": "lost"})) == "Error: Unknown tool: 'aos_search'"
    assert said[2:] == ["lost", "lost"]  # once more, no more
    assert tools.call("aos_search", json.dumps({"query": "bad"})) == "Error: no such index [atlas-kb-nowhere]"
    assert said[4:] == ["bad"]  # any other error at once
    assert tools.call("aos_search", json.dumps({"query": "none"})) == "0 of 0 records:"  # in plain lines


def test_a_claude_agent_gets_atlas_search_from_its_boards_server_and_no_token(config, tmp_path, monkeypatch):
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
        services=["aos_describe", "aos_search", "indico_event"],
    )
    mode, written = configs[0]
    assert mode == 0o600  # it holds the task's token
    assert not (tmp_path / "logs" / "mcp-t3.json").exists()  # nor does it outlive the session
    assert list(written["mcpServers"]) == ["swarm"]  # the board's server alone: no server of ATLAS Search, no token
    allowed = sessions[0].mcp_tools
    assert {"mcp__swarm__aos_describe", "mcp__swarm__aos_search", "mcp__swarm__indico_event"} <= set(allowed)
    assert not any(name.startswith("mcp__atlas__") for name in allowed)
    member.claude_session(
        config, claude, None, tmp_path, client, task, Run.new("Work.", "full", tmp_path, "Work."), None, None, "Work."
    )
    assert not any("aos_" in name or "indico_" in name for name in sessions[1].mcp_tools)


def test_relayed_tools_are_those_the_daemon_gives_and_their_errors_the_services(tmp_path):
    posted: list[tuple[str, dict[str, Any]]] = []
    spec = ["Search ATLAS.", {"type": "object", "properties": {}}]

    def get(path: str, **params: Any) -> Any:
        if path == "/api/relay/indico":
            raise HubError("The daemon restarts.")
        return {"tools": {"aos_search": spec, "broken": "not a spec"} if path == "/api/relay/atlas" else {}}

    def post(path: str, data: dict[str, Any], timeout: float = 0) -> Any:
        posted.append((path, data))
        if data["name"] == "aos_search" and data["arguments"].get("query") == "fail":
            raise HubError("ann has no runner with ATLAS Search now: their own runner calls it, with their token.")
        return {"text": "8 records"}

    client = SimpleNamespace(get=get, post=post)
    reads, indico, gitlab, cds = relayed(client)
    assert indico is None  # the daemon did not answer: the agent goes on without it
    assert gitlab is None and cds is None  # no tools: its user added no GitLab token, nor their CERN login
    assert reads is not None and reads.specs == {"aos_search": ("Search ATLAS.", {"type": "object", "properties": {}})}
    assert reads.call("aos_search", {"query": "ttH"}) == "8 records"
    assert posted == [("/api/relay/atlas", {"name": "aos_search", "arguments": {"query": "ttH"}})]
    with pytest.raises(McpError, match="ann has no runner with ATLAS Search now"):
        reads.call("aos_search", {"query": "fail"})
    with pytest.raises(McpError, match="rucio_submit is no tool of atlas here"):
        reads.call("rucio_submit", {})
    assert len(posted) == 2  # nothing asked for a tool it was not given
    assert Relayed.of(SimpleNamespace(get=lambda path: {"tools": {}}), "atlas") is None  # its owner added no token
    tools = SwarmTools(tmp_path, "read", ToolsConfig(), client, {"id": 1, "kind": "work"}, atlas=reads)
    assert tools.call("aos_search", '{"query": "fail"}').startswith("Error: ann has no runner with ATLAS Search")


def test_a_runner_calls_atlas_search_for_its_users_work_in_one_session_with_their_token(config, server):
    running = runner.Runner(config, None, "")
    with pytest.raises(McpError, match=f"{running.user} has no ATLAS Search token here"):
        running.call_service("atlas", "aos_search", {"query": "ttH"})
    config.atlas.token_path(config.cern.private()).write_text(f"{TOKEN}\n")
    listed = json.loads(running.call_service("atlas", "", {}))
    assert list(listed) == ["aos_describe", "aos_search"] and listed["aos_search"][1]["required"] == ["query"]
    assert running.call_service("atlas", "aos_search", {"query": "ttH"}) == "8 records for ttH: ANA-SUSY-2019-09"
    opened = [seen for seen in server.seen if seen["message"].get("method") == "initialize"]
    assert len(opened) == 1  # one session for its calls
    server.session_gone = True  # the server forgot the session, as after a restart: once more, on a new one
    assert running.call_service("atlas", "aos_search", {"query": "ttH"}) == "8 records for ttH: ANA-SUSY-2019-09"
    assert len([seen for seen in server.seen if seen["message"].get("method") == "initialize"]) == 2
    with pytest.raises(ValueError, match="No service rucio"):
        running.call_service("rucio", "submit", {})
    with pytest.raises(IndicoError, match=f"{running.user} has no Indico API token here"):
        running.call_service("indico", "indico_event", {"event": "1"})  # nothing goes to Indico without one
    another = runner.Runner(config, None, "")
    with pytest.raises(McpError, match="No such scope"):
        another.call_service("atlas", "aos_describe", {"scope": "nowhere"})  # its session is new: no second one
    assert len([seen for seen in server.seen if seen["message"].get("method") == "initialize"]) == 3


def test_the_daemons_hubs_never_call_a_service_with_the_daemons_token(config_file, tmp_path, monkeypatch, server):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("m", 1)})
    try:
        owned(hub, tmp_path, server)  # the user the hub runs as has a token
        assert hub.own_service("cds") is None  # but no ticket of their CERN account
        hub.config.cds.ticket_path(hub.config.cern.private()).write_bytes(b"a ticket")
        assert hub.own_service("cds") is not None  # on a swarm of your own: with your ticket
        assert list(route(hub, Actor("worker-1", "member"), "GET", "/api/relay/atlas", {}, {})["tools"]) == [
            "aos_describe", "aos_search",
        ]  # fmt: skip  # on a swarm of your own: with your token, as before
        monkeypatch.setattr(hub.crew.executor, "atlas", lambda: True)  # the daemon's hub: the daemon answers itself
        assert hub.own_service("atlas") is None and hub.own_service("indico") is None
        assert hub.own_service("cds") is None
        assert route(hub, Actor("worker-1", "member"), "GET", "/api/relay/atlas", {}, {}) == {"tools": {}}
        with pytest.raises(BoardError, match="No atlas here: its user added no token"):
            route(hub, Actor("worker-1", "member"), "POST", "/api/relay/atlas", {}, {"name": "aos_search"})
    finally:
        hub.board.close()


def test_a_subagent_gets_atlas_search_as_its_user_sees_it_and_never_a_token(config, tmp_path, monkeypatch):
    spec = ["Finds ATLAS records.", {"type": "object", "properties": {}}]
    client = SimpleNamespace(get=lambda path: {"tools": {"aos_search": spec} if path == "/api/relay/atlas" else {}})
    sources = mcp_module.sources_of(client)  # the server of its Claude session, with its own token
    names = {schema["function"]["name"] for schema in sources.schemas()}
    assert "aos_search" in names and "knowledge_search" in names and not any(n.startswith("indico_") for n in names)
    seen = []

    class Session:
        def __init__(self, claude, model, effort, options, before_turn=None):
            seen.append((options.mcp_tools, json.loads(options.mcp_config.read_text())))

        def execute(self, run, store):
            return "Done."

    monkeypatch.setattr(subagent_module, "ClaudeSession", Session)
    monkeypatch.setenv("F9_AI_TOKEN", "the-subagents")
    monkeypatch.setenv("F9_AI_API", "http://127.0.0.1:1")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    subagent_module.work(config, client, "claude", "none", tmp_path, None, "Find the ttH analyses.")
    [(allowed, written)] = seen
    assert "mcp__f9-ai__aos_search" in allowed and not any(name.startswith("mcp__atlas__") for name in allowed)
    assert list(written["mcpServers"]) == ["f9-ai"]  # its own server alone: no token of anyone's
    carried = []

    class Loop:  # the agent's loop on a local model, with the tools it gets
        def __init__(self, run, chat, tools, store, settings, before_turn=None):
            carried.extend(schema["function"]["name"] for schema in tools.schemas())

        def execute(self):
            return "Done."

    monkeypatch.setattr(subagent_module, "local_client", lambda *args, **kwargs: None)
    monkeypatch.setattr(subagent_module, "Agent", Loop)
    subagent_module.work(config, client, "m", "read", tmp_path, None, "Find the ttH analyses.")
    assert "aos_search" in carried and "read_file" in carried  # its mode's, and ATLAS Search as its user sees it


def test_a_runner_says_whether_its_user_added_atlas_search(config, monkeypatch):
    monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    assert runner.readiness(config)[ATLAS] == "no token of ATLAS Search: `f9-ai login` adds it"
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
    assert "aos_search on your runner, with your token alone; the server lacks aos_inspect, aos_aggregate." in said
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
        assert given == ["aos_describe", "aos_search"]  # from the board's server, as its owner's runner lists them
        assert "11. You can read ATLAS Search with aos_describe, aos_search: " in with_token
        assert none == [] and "ATLAS" not in without  # its owner did not add it: no rule, no tools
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
