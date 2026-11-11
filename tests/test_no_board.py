"""The swarm without a board: its shared sources and models for one agent, your own Claude Code, your editor and
`f9-swarm chat`."""

import json
import os
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import BASE

from f9_swarm.cli import chat as chat_module
from f9_swarm.cli import main as cli
from f9_swarm.config import load_config
from f9_swarm.swarm import endpoint as endpoint_module
from f9_swarm.swarm import translate
from f9_swarm.swarm.endpoint import Endpoint, endpoint_of, open_endpoint
from f9_swarm.swarm.mcp import BoardServer
from f9_swarm.swarm.resources import AssistantTools, ResourceTools, user_client

GLM = {"backend": "cern", "family": "glm", "id": "glm-x", "context": 8192, "max_tokens": 4096}


class Upstream(ThreadingHTTPServer):
    """A model server that answers as llama.cpp, or as the CERN AI Gateway, and keeps what it was sent."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), UpstreamHandler)
        self.seen: list[tuple[str, dict[str, Any]]] = []

    @property
    def root(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class UpstreamHandler(BaseHTTPRequestHandler):
    server: Upstream

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append((self.path, {**body, "auth": self.headers.get("Authorization")}))
        if self.path == "/v1/messages":  # llama.cpp's Anthropic API: a stream of its own
            data = b'event: message_start\ndata: {"type": "message_start"}\n\nevent: message_stop\ndata: {}\n\n'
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


def test_the_endpoint_serves_local_and_cern_models_to_your_key_alone(config, upstream, monkeypatch):
    monkeypatch.setattr(endpoint_module.Places, "server", lambda places, model: upstream)  # a server that is up
    endpoint = Endpoint(config, "secret", 0)
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{endpoint.server_address[1]}"
    try:
        refused = httpx.post(f"{url}/v1/messages", json={"model": "m"})
        assert refused.status_code == 401 and refused.json()["error"]["type"] == "authentication_error"
        key = {"x-api-key": "secret"}
        listed = httpx.get(f"{url}/v1/models", headers={"Authorization": "Bearer secret"}).json()
        assert [model["id"] for model in listed["data"]] == ["m", "small", "glm"]  # local and CERN, not Claude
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


def test_your_claude_starts_agents_on_the_swarms_models_and_waits_for_their_reports(config, tmp_path):
    tools = AssistantTools(config, tmp_path / "config.yaml", None, workdir=tmp_path)
    # A fake run: it prints the report of `run --json` once its task is read, after a moment.
    script = (
        "import json, sys, time; args = sys.argv; task = open(args[args.index('-f') + 1]).read(); time.sleep(0.5); "
        "print(json.dumps({'id': 'r1', 'status': 'done', 'model': 'm', 'files_changed': ['a.py'], 'cost_usd': 0, "
        "'final': 'Did ' + task}))"
    )
    tools.run_command = [sys.executable, "-c", script]
    names = [schema["function"]["name"] for schema in tools.schemas()]
    assert {"models", "start_agent", "agent_status", "stop_agent"} <= set(names) and "read_file" not in names
    listed = tools.call("models", "{}")
    assert "- m (local, free, family f)" in listed and "- glm (CERN AI Gateway, free" in listed
    assert "- claude (Claude, $1 and $5 per million tokens" in listed and "default of an agent: m" in listed
    assert tools.call("start_agent", json.dumps({"task": "x", "model": "nope"})).startswith("Error: There is no model")
    started = tools.call("start_agent", json.dumps({"task": "fix a.py", "mode": "write"}))
    agent = started.split()[2]
    assert started.startswith(f"Started agent {agent} on default, mode write, in {tmp_path}")
    assert ": running for" in tools.call("agent_status", json.dumps({"ids": [agent]}))
    report = tools.call("agent_status", json.dumps({"ids": [agent], "wait": 30}))
    assert ": done, run r1. Files changed: a.py.\nDid fix a.py" in report
    assert stat.S_IMODE((tools.directory / f"{agent}.task").stat().st_mode) == 0o600  # the task is yours alone
    tools.run_command = [sys.executable, "-c", "import time; time.sleep(60)"]
    slow = tools.call("start_agent", json.dumps({"task": "wait"})).split()[2]
    assert tools.call("stop_agent", json.dumps({"id": slow})) == f"Agent {slow} stops: its transcript stays."
    deadline = time.time() + 10
    while ": stopped" not in tools.call("agent_status", json.dumps({"ids": [slow]})) and time.time() < deadline:
        time.sleep(0.2)
    assert ": stopped" in tools.call("agent_status", json.dumps({"ids": [slow]}))
    served = BoardServer(tools).answer({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert served is not None and "start_agent" in [tool["name"] for tool in served["result"]["tools"]]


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
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert chat_module.pick(config) == "m"  # the default, as the list offers it first
    monkeypatch.setattr("builtins.input", lambda prompt: "3")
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
