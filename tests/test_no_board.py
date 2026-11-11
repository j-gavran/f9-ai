"""The swarm without a board: its shared sources and models for one agent, your own Claude Code, your editor and
`f9-swarm chat`."""

import base64
import io
import json
import os
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import BASE
from test_daemon import ME, runner, sign_in, swarm, wait_for  # noqa: F401  the fixtures

from f9_swarm.cli import chat as chat_module
from f9_swarm.cli import main as cli
from f9_swarm.config import load_config
from f9_swarm.swarm import endpoint as endpoint_module
from f9_swarm.swarm import runner as runner_module
from f9_swarm.swarm import subagent as subagent_module
from f9_swarm.swarm import translate
from f9_swarm.swarm.board import Board, BoardError
from f9_swarm.swarm.endpoint import Endpoint, endpoint_of, open_endpoint
from f9_swarm.swarm.hub import NotFound
from f9_swarm.swarm.mcp import BoardServer
from f9_swarm.swarm.pool import CLAUDE_API, ROUTE_WAIT, Pool
from f9_swarm.swarm.powers import Forbidden
from f9_swarm.swarm.relays import Relays
from f9_swarm.swarm.resources import AssistantTools, ResourceTools, user_client
from f9_swarm.swarm.subagents import Subagents

GLM = {"backend": "cern", "family": "glm", "id": "glm-x", "context": 8192, "max_tokens": 4096}


class Upstream(ThreadingHTTPServer):
    """A model server that answers as llama.cpp, or as the CERN AI Gateway, and keeps what it was sent."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), UpstreamHandler)
        self.seen: list[tuple[str, dict[str, Any]]] = []
        self.plain = False  # a stream with a call of a tool, else a plain answer

    @property
    def root(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class UpstreamHandler(BaseHTTPRequestHandler):
    server: Upstream

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append(
            (self.path, {**body, "auth": self.headers.get("Authorization"), "key": self.headers.get("x-api-key")})
        )
        if self.path == "/v1/messages":  # llama.cpp's Anthropic API, or Anthropic's own: a stream of its own
            start = {"type": "message_start", "message": {"usage": {"input_tokens": 1000, "output_tokens": 1}}}
            data = (
                f"event: message_start\ndata: {json.dumps(start)}\n\n"
                'event: message_delta\ndata: {"type": "message_delta", "usage": {"output_tokens": 100}}\n\n'
                "event: message_stop\ndata: {}\n\n"
            ).encode()
            kind = "text/event-stream"
        elif body.get("stream") and self.server.plain:  # a plain answer, streamed
            chunks: list[dict[str, Any]] = [{"choices": [{"delta": {"content": "Hi"}, "finish_reason": "stop"}]}]
            data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode() + b"data: [DONE]\n\n"
            kind = "text/event-stream"
        elif body.get("stream"):  # OpenAI's stream, of the gateway
            chunks = [
                {"choices": [{"delta": {"content": "Hel"}}]},
                {"choices": [{"delta": {"content": "lo"}}]},
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "id": "c1", "function": {"name": "read", "arguments": '{"pa'}}
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'th": "a"}'}}]}}]},
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 7}},
            ]
            data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode() + b"data: [DONE]\n\n"
            kind = "text/event-stream"
        else:
            answer = {
                "choices": [{"message": {"content": "Hi"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            }
            data, kind = json.dumps(answer).encode(), "application/json"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


@pytest.fixture
def upstream():
    server = Upstream()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


@pytest.fixture
def config(config_file, tmp_path, upstream, monkeypatch):
    """Return a config with the base models, a CERN one on the fake gateway, and an endpoint port."""
    monkeypatch.setenv("CERN_API_KEY", "cern-key")
    models = {**BASE["models"], "glm": GLM}
    cern = {"url": f"{upstream.root}/v1", "private_dir": str(tmp_path / "private"), "proxy": ""}
    path = config_file(models=models, cern=cern, daemon={"endpoint_port": 18095}, agent={"models": ["m"]})
    return load_config(path)


def test_anthropic_requests_become_openai_ones_and_their_answers_come_back():
    request = {
        "model": "glm", "max_tokens": 9000, "system": [{"type": "text", "text": "Be brief."}], "stream": True,
        "messages": [
            {"role": "user", "content": "Read a."},
            {"role": "assistant", "content": [{"type": "text", "text": "Reading."},
                                              {"type": "tool_use", "id": "t1", "name": "read", "input": {"path": "a"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x = 1"},
                                         {"type": "text", "text": "And?"}]},
        ],
        "tools": [{"name": "read", "description": "Read a file", "input_schema": {"type": "object"}},
                  {"type": "web_search_20250305", "name": "web_search"}],
        "tool_choice": {"type": "any"},
    }  # fmt: skip
    body = translate.to_openai(request, "glm-x", 4096)
    assert body["model"] == "glm-x" and body["max_tokens"] == 4096 and body["stream"] is True
    assert body["messages"][0] == {"role": "system", "content": "Be brief."}
    assert body["messages"][2]["tool_calls"][0]["function"] == {"name": "read", "arguments": '{"path": "a"}'}
    assert body["messages"][3] == {"role": "tool", "tool_call_id": "t1", "content": "x = 1"}  # the result first
    assert body["messages"][4] == {"role": "user", "content": "And?"}
    assert [tool["function"]["name"] for tool in body["tools"]] == ["read"] and body["tool_choice"] == "required"
    whole = translate.from_openai(
        {
            "choices": [
                {
                    "message": {
                        "content": "Done",
                        "tool_calls": [{"id": "c", "function": {"name": "read", "arguments": "{}"}}],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        },
        "glm",
    )
    assert [block["type"] for block in whole["content"]] == ["text", "tool_use"] and whole["stop_reason"] == "tool_use"
    assert whole["usage"] == {"input_tokens": 5, "output_tokens": 2}
    assert translate.count_tokens({"messages": [{"role": "user", "content": "x" * 400}]}) > 90


def test_claude_codes_system_messages_among_the_turns_go_to_the_system_prompt():
    request = {
        "system": [{"type": "text", "text": "You are Claude Code."}, {"type": "text", "text": "Be brief."}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Hi"}]},
            {"role": "system", "content": [{"type": "text", "text": "The session: /proj, on main."}]},
            {"role": "user", "content": "Fix it."},
        ],
    }
    found = translate.normalized(request)
    assert found["system"] == "You are Claude Code.\nBe brief.\n\nThe session: /proj, on main."  # a template takes it
    assert found["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "Hi"}, {"type": "text", "text": "Fix it."}]}
    ]  # the roles alternate
    assert "system" not in translate.normalized({"messages": []})
    searched = {
        "tools": [{"name": "mcp__f9-swarm__models", "input_schema": {}, "defer_loading": True}],
        "messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [
            {"type": "tool_reference", "tool_name": "mcp__f9-swarm__models"}]}]}],
    }  # fmt: skip
    loaded = translate.normalized(searched)  # Claude Code's tool search, which only Anthropic's API expands
    assert loaded["messages"][0]["content"][0]["content"] == [
        {"type": "text", "text": "The tool mcp__f9-swarm__models is loaded: call it."}
    ]
    assert loaded["tools"] == [{"name": "mcp__f9-swarm__models", "input_schema": {}}]  # every tool at once


def test_the_endpoint_serves_the_swarms_models_to_your_key_alone(config, upstream, monkeypatch):
    monkeypatch.setattr(endpoint_module.Places, "server", lambda places, model: upstream)  # a server that is up
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(endpoint_module, "ANTHROPIC_API", upstream.root)  # Anthropic's API, here
    endpoint = Endpoint(config, "secret", 0)
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{endpoint.server_address[1]}"
    try:
        refused = httpx.post(f"{url}/v1/messages", json={"model": "m"})
        assert refused.status_code == 401 and refused.json()["error"]["type"] == "authentication_error"
        key = {"x-api-key": "secret"}
        listed = httpx.get(f"{url}/v1/models", headers={"Authorization": "Bearer secret"}).json()
        assert [model["id"] for model in listed["data"]] == ["m", "small", "claude", "glm"]  # local, Claude, CERN
        among = [{"role": "user", "content": "Hi"}, {"role": "system", "content": "On main."}]
        local = httpx.post(f"{url}/v1/messages", json={"model": "m", "stream": True, "messages": among}, headers=key)
        assert local.status_code == 200 and "event: message_start" in local.text  # llama.cpp's own answer
        assert upstream.seen[-1][1]["system"] == "On main." and len(upstream.seen[-1][1]["messages"]) == 1
        httpx.post(f"{url}/v1/messages", json={"model": "claude-haiku-4", "messages": []}, headers=key)
        assert [found["model"] for path, found in upstream.seen] == ["m", "m"]  # Claude Code's small model: the default
        stream = {"model": "glm", "stream": True, "max_tokens": 100, "messages": [{"role": "user", "content": "Hi"}]}
        cern = httpx.post(f"{url}/v1/messages", json=stream, headers=key)
        path, sent = upstream.seen[-1]
        assert path == "/v1/chat/completions" and sent["model"] == "glm-x" and sent["auth"] == "Bearer cern-key"
        kinds = [line[7:] for line in cern.text.splitlines() if line.startswith("event: ")]
        assert kinds == [
            "message_start", "content_block_start", "content_block_delta", "content_block_delta", "content_block_stop",
            "content_block_start", "content_block_delta", "content_block_delta", "content_block_stop", "message_delta",
            "message_stop",
        ]  # fmt: skip
        assert '"stop_reason": "tool_use"' in cern.text and '"output_tokens": 7' in cern.text
        whole = httpx.post(f"{url}/v1/messages", json={**stream, "stream": False}, headers=key).json()
        assert whole["content"] == [{"type": "text", "text": "Hi"}] and whole["model"] == "glm"
        openai = httpx.post(f"{url}/v1/chat/completions", json={"model": "glm", "messages": []}, headers=key)
        assert openai.json()["choices"][0]["message"]["content"] == "Hi"  # OpenAI's API, passed on as it is
        counted = httpx.post(f"{url}/v1/messages/count_tokens", json={"model": "glm", "messages": []}, headers=key)
        assert counted.json()["input_tokens"] >= 1
        claude = {"model": "claude-test", "max_tokens": 5, "stream": True, "messages": []}  # by its id, as Claude Code
        none = httpx.post(f"{url}/v1/messages", json=claude, headers=key)
        assert none.status_code == 503 and "no Anthropic API key stored here" in none.json()["error"]["message"]
        monkeypatch.setenv("ANTHROPIC_API_KEY", "your-own")  # never given to the swarm: the environment's
        assert httpx.post(f"{url}/v1/messages", json=claude, headers=key).status_code == 503
        config.cern.private().mkdir(parents=True, exist_ok=True)
        (config.cern.private() / "anthropic-api-key").write_text("yours\n")  # f9-swarm claude-key stored it
        answer = httpx.post(f"{url}/v1/messages", json=claude, headers={**key, "anthropic-beta": "b1"})
        assert answer.status_code == 200 and "event: message_delta" in answer.text
        path, sent = upstream.seen[-1]
        assert path == "/v1/messages" and sent["model"] == "claude-test" and sent["key"] == "yours"  # your own key
        wrong = httpx.post(f"{url}/v1/chat/completions", json={"model": "claude", "messages": []}, headers=key)
        assert wrong.status_code == 400 and "answers Anthropic's API" in wrong.json()["error"]["message"]
        monkeypatch.delenv("CERN_API_KEY")
        keyless = httpx.post(f"{url}/v1/messages", json=stream, headers=key)
        assert keyless.status_code == 503 and "No CERN API key" in keyless.json()["error"]["message"]
    finally:
        endpoint.shutdown()


def test_your_runner_opens_the_endpoint_on_a_free_port_and_keeps_its_key(config):
    first = open_endpoint(config)
    assert first is not None and first.server_address[1] == 18095
    try:
        second = open_endpoint(config)  # another user's runner on the machine has the port
        assert second is not None and second.server_address[1] == 18096
        second.server_close()
        path = endpoint_module.endpoint_file(config)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        found = endpoint_of(config)
        assert found is not None and found["port"] == 18096 and found["key"] == first.key  # the key stays yours
        path.write_text(json.dumps({**found, "pid": 999999999}))
        assert endpoint_of(config) is None  # a runner that is gone serves none
    finally:
        first.server_close()


def test_an_agent_reads_the_shared_sources_when_you_are_logged_in(config, tmp_path):
    assert user_client(config) is None  # not logged in: no token
    plain = ResourceTools(tmp_path, "read", config.tools, None)
    assert "knowledge_search" not in [schema["function"]["name"] for schema in plain.schemas()]

    class Client:
        def get(self, path: str, **params: Any) -> Any:
            assert path == "/api/knowledge/search" and params["q"] == "charm"
            return [{"id": "arxiv-1", "kind": "paper", "title": "Charm", "passage": "c quarks", "topics": ["charm"]}]

    tools = ResourceTools(tmp_path, "read", config.tools, Client())
    names = [schema["function"]["name"] for schema in tools.schemas()]
    assert {"knowledge_search", "knowledge_read", "arxiv_search", "read_file"} <= set(names)
    assert "board_search" not in names  # no board here
    assert tools.call("knowledge_search", json.dumps({"query": "charm"})).startswith("arxiv-1 [paper] Charm #charm")


def test_your_claude_starts_agents_from_the_swarms_pledge_and_waits_for_their_reports(config, tmp_path):
    started: list[dict[str, Any]] = []
    agents: dict[str, dict[str, Any]] = {}

    class Daemon:  # the daemon's API of your subagents, as you
        def post(self, path: str, data: dict[str, Any]) -> Any:
            if path == "/api/subagents":
                started.append(data)
                agent = {**data, "id": "a1", "status": "waiting", "runner": "", "started": 0, "result": {}}
                agents["a1"] = agent
                return agent
            assert path == "/api/subagents/a1/stop"
            agents["a1"]["status"] = "stopped"
            return agents["a1"]

        def get(self, path: str, **params: Any) -> Any:
            assert path == "/api/subagents"
            found = agents.get("a1")
            if found is not None and found["status"] == "waiting":
                found.update(status="done", runner="bob", result={"id": "r1", "files_changed": [], "final": "arxiv-1"})
            return list(agents.values())

    tools = AssistantTools(config, tmp_path / "config.yaml", None, workdir=tmp_path)
    assert tools.call("start_agent", json.dumps({"task": "x"})).startswith("Error: Log in first, with f9-swarm login")
    tools = AssistantTools(config, tmp_path / "config.yaml", Daemon(), workdir=tmp_path)
    names = [schema["function"]["name"] for schema in tools.schemas()]
    assert {"models", "start_agent", "agent_status", "stop_agent", "knowledge_search"} <= set(names)
    listed = tools.call("models", "{}")
    assert "- m (local, free, family f)" in listed and "- glm (CERN AI Gateway, free" in listed
    assert "- claude (Claude, $1 and $5 per million tokens" in listed and "default of an agent: m" in listed
    said = tools.call("start_agent", json.dumps({"task": "Find the charm paper.", "model": "glm", "mode": "none"}))
    assert (
        said
        == "Started agent a1 on glm, mode none, with no files, on any runner of the pledge: waiting. agent_status shows it."
    )
    assert started[0] == {"task": "Find the charm paper.", "model": "glm", "mode": "none", "workdir": "", "effort": ""}
    report = tools.call("agent_status", json.dumps({"ids": ["a1", "zz"], "wait": 5}))
    assert (
        "Agent a1 on glm, mode none, with no files, on the runner of bob: done, run r1. Files changed: none.\narxiv-1"
        in report
    )
    assert "Agent zz: no agent of yours, or over for long." in report
    tools.call("start_agent", json.dumps({"task": "Fix a.py", "mode": "write"}))
    assert started[1]["workdir"] == str(tmp_path)  # with files: its folder, which your runner reaches
    assert (
        tools.call("stop_agent", json.dumps({"id": "a1"})) == "Agent a1 is stopped: its transcript stays where it ran."
    )
    served = BoardServer(tools).answer({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert served is not None and "start_agent" in [tool["name"] for tool in served["result"]["tools"]]


@pytest.fixture
def pool(config_file, tmp_path):
    """Return a pool of the test models with two runners: yours, which pledges two agents on glm, and bob's, which
    pledges three on Claude.
    """
    config = load_config(config_file(models={**BASE["models"], "glm": GLM}))
    board = Board(tmp_path / "board.db", 100, 1500)
    board.set_pledge(ME, {"glm": 2}, 0.0)
    board.set_pledge("bob", {"claude": 3}, 0.0)
    found = Pool(config.models, board)
    mine = found.hello(ME, "pc", {}, None)
    bobs = found.hello("bob", "pc2", {}, None)
    yield SimpleNamespace(pool=found, config=config, board=board, mine=mine, bobs=bobs)
    board.close()


def test_your_own_session_leases_slots_of_the_gpu_pcs_in_your_fair_share(pool):
    found = pool.pool

    def bob_runs(key: str) -> None:
        found.start("talk", "bob", key, "f9_swarm.swarm.member", [], {}, Path("log"), "m", False)  # bob's subforum

    first = found.lease(pool.mine.token, "m", 2)
    assert first is not None and found.processes[f"~{ME}/{first}"].lease  # one of the two slots, in your share
    bob_runs("t1")
    assert found.lease(pool.mine.token, "m", 2) is None  # both slots taken: you wait, holding one
    bob_runs("t2")
    assert not found.admits("talk", "bob", "m", 4)  # bob holds two, you one and wait: your turn first
    second = found.lease(pool.mine.token, "m", 4)
    assert second is not None
    found.release(pool.mine.token, first)
    assert f"~{ME}/{first}" not in found.processes  # given back
    found.poll(pool.mine.token, {"running": []}, 0)  # your runner's poll does not end a lease: it runs no process
    assert found.processes[f"~{ME}/{second}"].code is None


def test_a_session_gets_cern_and_claude_from_the_pledges_of_others_in_its_fair_share(pool):
    found = pool.pool
    carol = found.hello("carol", "pc3", {"glm": "no key", "claude": "no login", CLAUDE_API: "no key"}, None)
    assert found.route(pool.mine.token, "glm") == {"runner": "self"}  # on your own key
    first = found.route(carol.token, "glm")
    assert first["runner"] == ME and found.processes[f"~carol/{first['lease']}"].lease  # on your pledge of two
    assert found.route(carol.token, "glm")["runner"] == ME
    assert found.route(carol.token, "glm") == {"wait": ROUTE_WAIT}  # both in use: carol waits
    found.end_lease("carol", first["lease"])
    assert found.route(carol.token, "glm")["runner"] == ME
    pool.bobs.ready[CLAUDE_API] = "no key"
    assert found.route(carol.token, "claude") == {"wait": ROUTE_WAIT}  # bob's login serves his Claude Code alone
    pool.bobs.ready[CLAUDE_API] = None
    assert found.route(carol.token, "claude")["runner"] == "bob"  # bob's API key serves others' sessions too


def test_the_daemon_relays_an_answer_and_puts_what_it_used_on_the_pledge(pool):
    found = pool.pool
    carol = found.hello("carol", "pc3", {"claude": "no login", CLAUDE_API: "no key"}, None)
    relays = Relays(found, pool.board, pool.config)
    with pytest.raises(BoardError, match="No lease nope of yours runs"):
        relays.open(carol.token, {"lease": "nope"})
    lease = found.route(carol.token, "claude")["lease"]
    body = {"model": "claude-test", "messages": [{"role": "user", "content": "Hi"}]}
    relay = relays.open(carol.token, {"lease": lease, "path": "/v1/messages", "body": body, "headers": {}})
    [job] = pool.bobs.jobs  # bob's runner makes the answer
    assert job == {"kind": "relay", "key": relay.id, "model": "claude", "path": "/v1/messages", "body": body,
                   "headers": {}}  # fmt: skip
    with pytest.raises(BoardError, match="No such relayed request of this runner"):
        relays.put(carol.token, {"id": relay.id, "data": ""})  # only the pledger's runner answers it
    relays.put(pool.bobs.token, {"id": relay.id, "status": 200, "data": base64.b64encode(b"event: x\n\n").decode()})
    assert relay.batches.get_nowait()["data"] == b"event: x\n\n"
    relays.close(relay, {"input_tokens": 1000, "output_tokens": 100})
    assert f"~carol/{lease}" not in found.processes  # its lease is over
    assert pool.board.spent_by("bob", 0) == pytest.approx(0.0015)  # on bob's pledge, against its dollars a day
    assert pool.board.costs()["by_forum"][0]["forum"] == "~carol"  # as carol's own use


def test_the_daemon_places_your_subagents_on_the_whole_pledge(pool):
    found = pool.pool
    agents = Subagents(found, pool.config, lambda model: 2)
    with pytest.raises(BoardError, match="needs its folder"):
        agents.start(ME, {"task": "Fix a.py", "model": "m", "mode": "write"})
    with pytest.raises(BoardError, match="no chat model nope"):
        agents.start(ME, {"task": "x", "model": "nope", "mode": "none"})
    research = agents.start(ME, {"task": "Read the charm papers.", "model": "claude", "mode": "none"})
    assert research["status"] == "running" and research["runner"] == "bob"  # on bob's pledge of Claude
    assert "token" not in research  # its token is its own, never shown
    [job] = pool.bobs.jobs
    assert (job["module"], job["forum"], job["owner"], job["args"]) == (
        "f9_swarm.swarm.subagent", f"~{ME}", ME, [research["id"], "claude", "none", "-", "-"]
    )  # fmt: skip
    assert job["env"]["F9_SWARM_SUBAGENT_TASK"] == "Read the charm papers."  # in its environment, not its args
    assert job["log"] == f"/tmp/f9-swarm-{{user}}/subagents/{research['id']}.log"  # on bob's machine, as bob
    coding = agents.start(ME, {"task": "Fix a.py", "model": "glm", "mode": "write", "workdir": "/data0/me/proj"})
    assert coding["runner"] == ME  # with your files: on your runner, in your pledge
    claude = agents.start(ME, {"task": "Fix b.py", "model": "claude", "mode": "write", "workdir": "/data0/me/proj"})
    assert claude["runner"] == ME  # with your files, on your runner: its Claude, which your pledge lacks, from others'
    pooled = pool.mine.jobs[-1]
    assert pooled["model"] == "" and pooled["env"]["F9_SWARM_SUBAGENT_POOLED"] == "1"  # request by request
    agents.stop(ME, claude["id"])
    waiting = agents.start(ME, {"task": "And b.py", "model": "glm", "mode": "write", "workdir": "/data0/me/proj"})
    agents.start(ME, {"task": "And c.py", "model": "glm", "mode": "write", "workdir": "/data0/me/proj"})
    assert agents.agents[waiting["id"]].status == "running" and agents.listing(ME)[-1]["status"] == "waiting"
    token = agents.agents[research["id"]].token
    assert agents.report(token, {"id": "r1", "status": "done", "final": "Three papers."}) == {"taken": True}
    with pytest.raises(Forbidden):
        agents.report("not-a-token", {})
    assert (
        agents.agents[research["id"]].status == "done"
        and agents.agents[research["id"]].result["final"] == "Three papers."
    )
    assert agents.of_token(token) is None  # over: its token reads no more
    stopped = agents.stop(ME, coding["id"])
    assert stopped["status"] == "stopped" and {"kind": "terminate", "key": f"~{ME}/{coding['id']}"} in pool.mine.jobs
    with pytest.raises(NotFound):
        agents.stop("bob", waiting["id"])  # not bob's
    found.processes[f"~{ME}/{waiting['id']}"].code = 1  # its process ended, with no report
    agents.step()
    assert agents.agents[waiting["id"]].status == "failed"
    assert agents.listing(ME)[-1]["status"] == "running"  # the one that waited starts in its place


def test_a_subagent_runs_on_its_runners_resources_and_sends_its_report(config_file, tmp_path, monkeypatch, upstream):
    monkeypatch.setenv("CERN_API_KEY", "cern-key")
    models = {**BASE["models"], "glm": GLM}
    cern = {"url": f"{upstream.root}/v1", "private_dir": str(tmp_path / "private"), "proxy": ""}
    path = config_file(models=models, cern=cern)
    sent: list[tuple[str, dict[str, Any]]] = []

    class Daemon:  # the daemon, through the runner's proxy, with the subagent's own token
        def __init__(self, port: int, token: str, base: str) -> None:
            assert token == "agent-token" and base == "http://127.0.0.1:1"  # noqa: S105  a test's

        def post(self, path: str, data: dict[str, Any]) -> Any:
            sent.append((path, data))
            return {"taken": True}

    monkeypatch.setattr(subagent_module, "HubClient", Daemon)
    upstream.plain = True  # the gateway answers in a line
    monkeypatch.setenv("F9_SWARM_CONFIG", str(path))
    monkeypatch.setenv("F9_SWARM_TOKEN", "agent-token")
    monkeypatch.setenv("F9_SWARM_API", "http://127.0.0.1:1")
    monkeypatch.setenv("F9_SWARM_SUBAGENT_TASK", "Say hi.")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert subagent_module.main(["a1", "glm", "none", "-", "-"]) == 0
    [(where, report)] = sent
    assert where == "/api/subagents/report" and report["status"] == "done" and report["final"] == "Hi"
    assert report["host"] == "cern" and report["model"] == "glm"  # on the runner's own CERN key
    assert upstream.seen[-1][1]["auth"] == "Bearer cern-key"
    monkeypatch.setenv("F9_SWARM_SUBAGENT_POOLED", "1")  # with files, on a model its user's pledge lacks
    assert subagent_module.main(["a2", "glm", "read", str(tmp_path), "-"]) == 2
    assert sent[-1][1]["final"] == (
        "HostUnavailable: the runner serves no endpoint, through which the pledges of others answer"
    )
    endpoint = Endpoint(load_config(path), "secret", 0)
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    try:
        found = endpoint_module.endpoint_file(load_config(path))
        found.parent.mkdir(parents=True, exist_ok=True)
        found.write_text(json.dumps({"port": endpoint.server_address[1], "key": "secret", "pid": os.getpid()}))
        assert subagent_module.main(["a3", "glm", "read", str(tmp_path), "-"]) == 0
        assert sent[-1][1]["host"] == "pool" and sent[-1][1]["final"] == "Hi"  # through the runner's endpoint
    finally:
        endpoint.shutdown()


def test_the_endpoint_waits_for_its_lease_and_gives_it_back(config, upstream, monkeypatch):
    monkeypatch.setattr(endpoint_module.Places, "server", lambda places, model: upstream)
    monkeypatch.setattr(endpoint_module.time, "sleep", lambda seconds: None)
    asked: list[str] = []

    class Runner:  # your runner, which asks the daemon's pool
        def lease(self, model: str) -> dict[str, Any]:
            asked.append(f"lease {model}")
            return {"wait": 1} if len(asked) == 1 else {"lease": "l1"}

        def release(self, key: str) -> None:
            asked.append(f"release {key}")

        def route(self, model: str) -> dict[str, Any]:
            asked.append(f"route {model}")
            if model == "glm":
                return {"runner": "self"}
            return {"lease": "r1", "runner": "bob"} if asked.count("route claude") > 1 else {"wait": 1}

        @contextmanager
        def relay(
            self, lease: str, model: str, path: str, request: dict[str, Any], headers: dict[str, str]
        ) -> Iterator[tuple[int, str, Iterator[bytes]]]:
            asked.append(f"relay {lease} {model} {path} {headers}")
            yield 200, "text/event-stream", iter([b"event: message_start\n\n", b"event: message_stop\n\n"])

    endpoint = Endpoint(config, "secret", 0, Runner())
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{endpoint.server_address[1]}"
    try:
        key = {"x-api-key": "secret"}
        answer = httpx.post(f"{url}/v1/messages", json={"model": "m", "messages": []}, headers=key)
        assert answer.status_code == 200 and asked == ["lease m", "lease m", "release l1"]  # its turn, then back
        asked.clear()
        httpx.post(f"{url}/v1/messages", json={"model": "glm", "max_tokens": 5, "messages": []}, headers=key)
        assert asked == ["route glm"] and upstream.seen[-1][1]["auth"] == "Bearer cern-key"  # on your own CERN key
        httpx.post(f"{url}/v1/messages/count_tokens", json={"model": "glm", "messages": []}, headers=key)
        assert asked == ["route glm"]  # an estimate, made here: no pledge needed
        asked.clear()
        relayed = httpx.post(
            f"{url}/v1/messages", json={"model": "claude", "messages": []}, headers={**key, "anthropic-beta": "b1"}
        )
        assert relayed.text == "event: message_start\n\nevent: message_stop\n\n"  # bob's answer, as it came
        assert asked == ["route claude", "route claude", "relay r1 claude /v1/messages {'anthropic-beta': 'b1'}"]
    finally:
        endpoint.shutdown()


def test_chat_and_the_mcp_server_need_you_logged_in(config, tmp_path, monkeypatch, capsys):
    args = SimpleNamespace(model="m", small_model=None, workdir=str(tmp_path), claude_args=[])
    with pytest.raises(ValueError, match="Log in first, with `f9-swarm login`"):
        chat_module.chat(args, config, tmp_path / "config.yaml")
    assert cli.main(["mcp", "--config", str(tmp_path / "config.yaml")]) == 1
    assert "Log in first, with `f9-swarm login`" in capsys.readouterr().err


def test_chat_runs_claude_codes_terminal_on_a_model_of_the_swarm(config, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "claude").write_text("#!/bin/sh\n")
    (bin_dir / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "yours")
    models = config.models
    with pytest.raises(ValueError, match="Your runner serves the swarm's models to the chat"):
        chat_module.chat_command(config, tmp_path / "config.yaml", models["m"], models["m"], tmp_path, [])
    path = endpoint_module.endpoint_file(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"port": 18095, "key": "k", "pid": os.getpid()}))
    argv, env = chat_module.chat_command(
        config, tmp_path / "config.yaml", models["glm"], models["small"], tmp_path, ["--", "--resume"]
    )
    assert argv[0] == str(bin_dir / "claude") and argv[-1] == "--resume" and "--" not in argv
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18095" and env["ANTHROPIC_AUTH_TOKEN"] == "k"  # noqa: S105  a test's key
    assert (env["ANTHROPIC_MODEL"], env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], env["CLAUDE_CODE_SUBAGENT_MODEL"]) == (
        "glm", "small", "glm"
    )  # fmt: skip
    assert "ANTHROPIC_API_KEY" not in env  # your own Claude's key would win over the endpoint
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "8192"  # it compacts in time: the window of the model is its own
    assert env["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] == "1"  # its /model picker lists the swarm's
    assert env["ENABLE_TOOL_SEARCH"] == "false"  # the swarm's tools at once: no model here loads them later
    assert chat_module.window(models["m"]) is None  # a local model whose args set no context
    servers = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text())["mcpServers"]
    assert servers["f9-swarm"]["args"][:3] == ["-m", "f9_swarm.cli.main", "mcp"]  # the swarm's tools in the chat
    assert "on glm, a model of the F9 swarm" in argv[argv.index("--append-system-prompt") + 1]
    claude, env = chat_module.chat_command(
        config, tmp_path / "config.yaml", models["claude"], models["claude"], tmp_path, []
    )
    assert claude[-2:] == ["--model", "claude-test"] and "ANTHROPIC_BASE_URL" not in env  # your own Claude login
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-login"))
    pledged, env = chat_module.chat_command(
        config, tmp_path / "config.yaml", models["claude"], models["claude"], tmp_path, []
    )
    assert "--model" not in pledged and env["ANTHROPIC_MODEL"] == "claude-test"  # no login: from a pledge of the pool
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18095" and "CLAUDE_CODE_MAX_CONTEXT_TOKENS" not in env
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert chat_module.pick(config) == "m"  # the default, as the list offers it first
    monkeypatch.setattr("builtins.input", lambda prompt: "4")
    assert chat_module.pick(config) == "glm"
    monkeypatch.setattr("builtins.input", lambda prompt: "9")
    with pytest.raises(ValueError, match="Pick a number from 1 to 4"):
        chat_module.pick(config)


def test_the_chat_compacts_within_the_context_of_one_request_of_a_local_model(config_file):
    args = ["-c", "16384", "--parallel", "2"]
    models = {
        **BASE["models"],
        "pair": {
            **BASE["models"]["small"],
            "port": 8083,
            "args": args,
            "fallbacks": [{"context": 8192, "vram_mib": 1000}],
        },
        "shared": {**BASE["models"]["small"], "port": 8082, "args": [*args, "--kv-unified"]},
    }
    found = load_config(config_file(models=models)).models
    assert chat_module.window(found["pair"]) == 4096  # its smallest context, by the free GPU, in one of two slots
    assert chat_module.window(found["shared"]) == 16384  # slots that share their memory: the whole of it


def test_claude_key_gives_the_swarm_your_anthropic_api_key_in_your_private_folder(
    config, tmp_path, monkeypatch, capsys
):
    args = ["claude-key", "--config", str(tmp_path / "config.yaml")]
    monkeypatch.setattr("sys.stdin", io.StringIO("not a key\n"))
    assert cli.main(args) == 1 and "That is not an API key" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("sk-test\n"))
    assert cli.main(args) == 0 and "which only you can read" in capsys.readouterr().out
    path = config.cern.private() / "anthropic-api-key"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and endpoint_module.claude_key(config) == "sk-test"
    assert runner_module.readiness(config)[CLAUDE_API] is None  # your runner says so: Claude for others' sessions
    assert cli.main([*args, "--remove"]) == 0 and endpoint_module.claude_key(config) is None
    assert "f9-swarm claude-key" in str(runner_module.readiness(config)[CLAUDE_API])


def test_the_endpoint_command_says_how_your_editor_uses_it(config, tmp_path, capsys):
    path = endpoint_module.endpoint_file(config)
    args = ["endpoint", "--config", str(tmp_path / "config.yaml")]
    assert cli.main(args) == 1  # no runner serves one
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"port": 18095, "key": "the-key", "pid": os.getpid()}))
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "Your endpoint: http://127.0.0.1:18095" in out and "ANTHROPIC_BASE_URL=http://127.0.0.1:18095" in out
    assert "the-key" not in out  # unless asked
    assert cli.main([*args, "--show-key"]) == 0 and "ANTHROPIC_AUTH_TOKEN=the-key" in capsys.readouterr().out


def test_the_daemon_leases_slots_and_runs_your_subagents_through_its_api(swarm, runner, monkeypatch):  # noqa: F811
    daemon, _, url = swarm
    monkeypatch.setattr(daemon, "capacity", lambda model: 2)  # two slots of m on the pcs: the tests reach none
    you = {"Authorization": f"Bearer {sign_in(daemon)}"}
    yours = {"Authorization": f"Bearer {runner.runner}"}  # your runner's
    leased = httpx.post(f"{url}/runner/lease", json={"model": "m"}, headers=yours)
    assert leased.status_code == 200 and leased.json()["lease"].startswith("lease-")  # a slot, in your fair share
    assert (
        httpx.post(f"{url}/runner/lease", json={"model": "claude"}, headers=yours).status_code == 400
    )  # GPU slots only
    gone = httpx.post(f"{url}/runner/release", json={"lease": leased.json()["lease"]}, headers=yours)
    assert gone.json() == {"released": True}
    started = httpx.post(f"{url}/api/subagents", json={"task": "Read.", "model": "claude", "mode": "none"}, headers=you)
    agent = started.json()
    assert started.status_code == 200 and agent["status"] == "running" and agent["runner"] == ME  # on your pledge
    wait_for(lambda: daemon.pool.processes[f"~{ME}/{agent['id']}"].delivered)  # your runner took its job
    listed = httpx.get(f"{url}/api/subagents", headers=you).json()
    assert [found["id"] for found in listed] == [agent["id"]]
    secret = daemon.subagents.agents[agent["id"]].token
    assert daemon.knowledge_caller(secret) == (f"subagent {agent['id']} of {ME}", "", set())  # it reads, writes nothing
    own = {"Authorization": f"Bearer {secret}"}  # the subagent's, not yours
    assert httpx.post(f"{url}/api/subagents/report", json={"status": "done", "final": "Read."}, headers=own).json() == {
        "taken": True
    }
    assert httpx.get(f"{url}/api/subagents", headers=you).json()[0]["result"]["final"] == "Read."
    nope = {"Authorization": "Bearer nope"}
    assert httpx.post(f"{url}/api/subagents/report", json={}, headers=nope).status_code == 403


def test_a_run_uses_the_swarms_models_through_your_runner_once_you_are_logged_in(
    config_file, tmp_path, upstream, monkeypatch, capsys
):
    monkeypatch.setenv("CERN_API_KEY", "cern-key")
    models = {**BASE["models"], "glm": GLM}
    cern = {"url": f"{upstream.root}/v1", "private_dir": str(tmp_path / "private"), "proxy": ""}
    path = config_file(models=models, cern=cern, daemon={"login_first": True}, agent={"models": ["m"]})
    config = load_config(path)
    run = ["run", "--config", str(path), "--model", "glm", "-m", "none", "Done?"]
    with pytest.raises(SystemExit):
        cli.main(run)
    assert "Log in first, with `f9-swarm login`" in capsys.readouterr().err  # every use of the models is shared
    monkeypatch.setattr(cli, "user_client", lambda config: object())  # logged in
    with pytest.raises(SystemExit):
        cli.main(run)
    assert "start it with `f9-swarm runner start`" in capsys.readouterr().err
    endpoint = Endpoint(config, "secret", 0)
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    try:
        found = endpoint_module.endpoint_file(config)
        found.parent.mkdir(parents=True, exist_ok=True)
        found.write_text(json.dumps({"port": endpoint.server_address[1], "key": "secret", "pid": os.getpid()}))
        upstream.plain = True
        assert cli.main(run) == 0 and capsys.readouterr().out == "Hi\n"
        assert upstream.seen[-1][0] == "/v1/chat/completions"  # through your runner's endpoint, to the gateway
        stored = json.loads(next((tmp_path / "state" / "runs").glob("*.json")).read_text())
        assert (stored["host"], stored["model"], stored["status"]) == ("pool", "glm", "done")
        seen: dict[str, str] = {}

        class Session:  # Claude Code, without a login of yours
            def __init__(self, *args: Any) -> None:
                seen.update({name: os.environ.get(name, "") for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY")})

            def execute(self, run: Any, store: Any) -> str:
                run.status = "done"
                return "Done."

        monkeypatch.setattr(cli, "ClaudeSession", Session)
        monkeypatch.setattr(cli, "claude_login", lambda command: "Claude Code is not logged in here")
        for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"):
            monkeypatch.setenv(name, "")  # set back after the test
        monkeypatch.setenv("ANTHROPIC_API_KEY", "")
        assert cli.main(["run", "--config", str(path), "--model", "claude", "Done?"]) == 0
        assert seen == {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{endpoint.server_address[1]}", "ANTHROPIC_API_KEY": ""}
    finally:
        endpoint.shutdown()


def test_a_pledges_claude_is_relayed_to_a_session_without_an_account(swarm, runner, upstream, monkeypatch):  # noqa: F811
    daemon, config, url = swarm
    config.cern.private().mkdir(parents=True, exist_ok=True)
    (config.cern.private() / "anthropic-api-key").write_text("pledger-key\n")  # beside your login: for others too
    monkeypatch.setattr(endpoint_module, "ANTHROPIC_API", upstream.root)
    [mine] = daemon.pool.runners.values()
    mine.ready[CLAUDE_API] = None
    carol = daemon.pool.hello("carol", "pc9", {"claude": "no login", CLAUDE_API: "no key"}, None)
    theirs = {"Authorization": f"Bearer {carol.token}"}
    assert httpx.post(f"{url}/runner/route", json={"model": "m"}, headers=theirs).status_code == 400  # leased slots
    routed = httpx.post(f"{url}/runner/route", json={"model": "claude"}, headers=theirs).json()
    assert routed["runner"] == ME and routed["lease"].startswith("lease-")
    body = {"model": "claude-test", "stream": True, "messages": [{"role": "user", "content": "Hi"}]}
    request = {"lease": routed["lease"], "model": "claude", "path": "/v1/messages", "body": body, "headers": {}}
    relayed = httpx.post(f"{url}/runner/relay", json=request, headers=theirs, timeout=30)
    assert relayed.status_code == 200 and relayed.headers["content-type"] == "text/event-stream"
    assert "event: message_start" in relayed.text and "event: message_stop" in relayed.text  # all of it, in order
    path, sent = upstream.seen[-1]
    assert path == "/v1/messages" and sent["key"] == "pledger-key" and sent["model"] == "claude-test"
    wait_for(lambda: daemon.board.spent_by(ME, 0) > 0)
    assert daemon.board.spent_by(ME, 0) == pytest.approx(0.0015)  # on your pledge: 1000 tokens in, 100 out
    assert not any(process.lease for process in daemon.pool.processes.values())  # the lease is over
    again = httpx.post(f"{url}/runner/relay", json=request, headers=theirs)
    assert again.status_code == 400 and "ask for a route again" in again.text
