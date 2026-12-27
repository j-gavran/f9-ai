"""The swarm without a board: its shared sources and models for one agent, your own Claude Code, your editor and
`f9-ai chat`."""

import base64
import contextlib
import dataclasses
import io
import json
import logging
import os
import socket
import stat
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from conftest import BASE
from test_crew import FakeProcess
from test_daemon import ME, repository, runner, sign_in, swarm, wait_for  # noqa: F401  the fixtures

from f9_ai.agents.claude import COMPACT_VARIABLE, UsageLimit
from f9_ai.agents.runs import Run, RunStore
from f9_ai.agents.sandbox import BASH_VARIABLE, RUN_VARIABLE
from f9_ai.agents.tools import ToolsConfig
from f9_ai.cern.gateway import CernModel
from f9_ai.cli import chat as chat_module
from f9_ai.cli import main as cli
from f9_ai.compute import hosts
from f9_ai.compute.hosts import GpuInfo, HostState, ServerState, SlotState
from f9_ai.config import load_config
from f9_ai.log import logger
from f9_ai.swarm import copies, member, translate
from f9_ai.swarm import endpoint as endpoint_module
from f9_ai.swarm import pool as pool_module
from f9_ai.swarm import quota as quota_module
from f9_ai.swarm import resources as resources_module
from f9_ai.swarm import subagent as subagent_module
from f9_ai.swarm.board import Board, BoardError, client_name
from f9_ai.swarm.client import HubError
from f9_ai.swarm.endpoint import ADMIN_HEADER, Endpoint, endpoint_of, open_endpoint
from f9_ai.swarm.hub import NotFound
from f9_ai.swarm.link import DaemonLink
from f9_ai.swarm.mcp import PROTOCOL, BoardServer, Session, spoken
from f9_ai.swarm.pool import LOCAL, ROUTE_WAIT, Pool
from f9_ai.swarm.powers import Forbidden
from f9_ai.swarm.quota import EXTRA_VARIABLE, LIMIT_EXIT
from f9_ai.swarm.relays import Relays
from f9_ai.swarm.resources import (
    AGENTS_GUIDE,
    ATLAS_GUIDE,
    OCR_GUIDE,
    USER_STEPS_GUIDE,
    AssistantTools,
    ResourceTools,
    user_client,
)  # fmt: skip
from f9_ai.swarm.runner import Runner
from f9_ai.swarm.subagents import KEEP_SECONDS, LIMITS_VARIABLE, Subagents
from f9_ai.swarm.tools import ARXIV_GUIDE, CODE_GUIDE, KNOWLEDGE_GUIDE, arxiv_query
from f9_ai.swarm.translate import called_tools

GLM = {"backend": "cern", "family": "glm", "id": "glm-x", "context": 8192, "max_tokens": 4096}
# A turn of Claude Code that brings back the results of the tools it ran, as Anthropic's API has them.
RESULTS = [
    {"role": "user", "content": "Fix a.py"},
    {"role": "assistant", "content": [
        {"type": "text", "text": "Reading it."},
        {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
        {"type": "tool_use", "id": "t2", "name": "Read", "input": {}},
        {"type": "tool_use", "id": "t3", "name": "mcp__f9-ai__knowledge_search", "input": {}},
        {"type": "tool_use", "id": "t4", "name": "mcp__github__get_issue", "input": {}},
    ]},
    {"role": "user", "content": [
        *({"type": "tool_result", "tool_use_id": f"t{n}", "content": "x"} for n in range(1, 5)),
        {"type": "text", "text": "<system-reminder>Keep going.</system-reminder>"},
    ]},
]  # fmt: skip


class Upstream(ThreadingHTTPServer):
    """A model server that answers as llama.cpp, or as the CERN AI Gateway, and keeps what it was sent."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), UpstreamHandler)
        self.seen: list[tuple[str, dict[str, Any]]] = []
        self.plain = False  # a stream with a call of a tool, else a plain answer
        self.stop = "tool_use"  # why its Anthropic stream ends: a call of a tool, or end_turn for a last answer
        self.slots: list[dict[str, Any]] | None = None  # what its /slots says, as llama.cpp's: none, as the gateway

    @property
    def root(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class UpstreamHandler(BaseHTTPRequestHandler):
    server: Upstream

    def do_GET(self) -> None:
        found = self.server.slots if self.path == "/slots" else None
        data = json.dumps(found).encode()
        self.send_response(404 if found is None else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append(
            (self.path, {**body, "auth": self.headers.get("Authorization"), "key": self.headers.get("x-api-key")})
        )
        if self.path == "/v1/messages" and "far too long" in json.dumps(body):  # longer than llama.cpp's slot
            error = {"code": 400, "message": "the request exceeds the available context size, try increasing it",
                     "type": "exceed_context_size_error", "n_prompt_tokens": 9000, "n_ctx": 8192}  # fmt: skip
            data = json.dumps({"error": error}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/v1/messages":  # llama.cpp's Anthropic API, or Anthropic's own: a stream of its own
            start = {"type": "message_start", "message": {"usage": {"input_tokens": 1000, "output_tokens": 1}}}
            end = {"type": "message_delta", "delta": {"stop_reason": self.server.stop}, "usage": {"output_tokens": 100}}
            data = (
                f"event: message_start\ndata: {json.dumps(start)}\n\n"
                f"event: message_delta\ndata: {json.dumps(end)}\n\n"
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
    """Return a config with the base models, a CERN one on the fake gateway, an endpoint port and a shared folder."""
    monkeypatch.setenv("CERN_API_KEY", "cern-key")
    models = {**BASE["models"], "glm": GLM}
    cern = {"url": f"{upstream.root}/v1", "private_dir": str(tmp_path / "private"), "proxy": ""}
    daemon = {"endpoint_port": 18095, "subagents": str(tmp_path / "subagents")}
    path = config_file(models=models, cern=cern, daemon=daemon, agent={"models": ["m"]})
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
        "tools": [{"name": "mcp__f9-ai__models", "input_schema": {}, "defer_loading": True}],
        "messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [
            {"type": "tool_reference", "tool_name": "mcp__f9-ai__models"}]}]}],
    }  # fmt: skip
    loaded = translate.normalized(searched)  # Claude Code's tool search, which only Anthropic's API expands
    assert loaded["messages"][0]["content"][0]["content"] == [
        {"type": "text", "text": "The tool mcp__f9-ai__models is loaded: call it."}
    ]
    assert loaded["tools"] == [{"name": "mcp__f9-ai__models", "input_schema": {}}]  # every tool at once


def test_thinking_goes_both_ways_between_anthropics_api_and_openais():
    turn = [{"type": "thinking", "thinking": "Read a first.", "signature": ""}, {"type": "text", "text": "Reading."}]
    assert translate.assistant_message(turn) == {  # it goes to the model again with the turns after
        "role": "assistant", "content": "Reading.", "reasoning_content": "Read a first."
    }  # fmt: skip
    answer = {"choices": [{"message": {"reasoning_content": "Easy.", "content": "Hi"}, "finish_reason": "stop"}]}
    assert translate.from_openai(answer, "glm")["content"] == [
        {"type": "thinking", "thinking": "Easy.", "signature": ""},  # as llama.cpp's own Anthropic API has it
        {"type": "text", "text": "Hi"},
    ]
    chunks = (
        {"choices": [{"delta": {"reasoning": "Ea"}}]},  # newer vLLM's name of it
        {"choices": [{"delta": {"reasoning": "sy."}}]},
        {"choices": [{"delta": {"content": "Hi"}, "finish_reason": "stop"}]},
    )
    lines = [*(f"data: {json.dumps(chunk)}" for chunk in chunks), "data: [DONE]"]
    events = [
        json.loads(part.split("data: ", 1)[1])
        for part in b"".join(translate.stream_events(lines, "glm")).decode().strip().split("\n\n")
    ]
    kinds = [(found["type"], (found.get("content_block") or found.get("delta") or {}).get("type")) for found in events]
    assert kinds == [
        ("message_start", None), ("content_block_start", "thinking"), ("content_block_delta", "thinking_delta"),
        ("content_block_delta", "thinking_delta"), ("content_block_delta", "signature_delta"),  # before it closes
        ("content_block_stop", None), ("content_block_start", "text"), ("content_block_delta", "text_delta"),
        ("content_block_stop", None), ("message_delta", None), ("message_stop", None),
    ]  # fmt: skip


def test_the_endpoint_serves_local_and_cern_models_to_your_key_alone(config, upstream, monkeypatch):
    monkeypatch.setattr(
        endpoint_module.Places,
        "place",
        lambda places, model, found, key, tools, host="", gone=None: contextlib.nullcontext(upstream),
    )  # a server that is up
    endpoint = Endpoint(config, "secret", 0)
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{endpoint.server_address[1]}"
    try:
        mine = httpx.get(f"{url}/v1/models", headers={"Authorization": "Bearer any"})
        assert mine.status_code == 200  # your own user's connection, as /proc/net/tcp has it: whatever key
        with monkeypatch.context() as other:
            other.setattr(endpoint_module, "peer_uid", lambda table, client, server: os.getuid() + 1)
            refused = httpx.post(f"{url}/v1/messages", json={"model": "m"})  # another user's, without your key
            assert refused.status_code == 401 and refused.json()["error"]["type"] == "authentication_error"
            assert httpx.get(f"{url}/v1/models", headers={"x-api-key": "secret"}).status_code == 200  # with it
        key = {"x-api-key": "secret"}
        listed = httpx.get(f"{url}/v1/models", headers={"Authorization": "Bearer secret"}).json()
        assert [model["id"] for model in listed["data"]] == ["m", "small", "glm"]  # local and CERN, never Claude
        among = [{"role": "user", "content": "Hi"}, {"role": "system", "content": "On main."}]
        local = httpx.post(f"{url}/v1/messages", json={"model": "m", "stream": True, "messages": among}, headers=key)
        assert local.status_code == 200 and "event: message_start" in local.text  # llama.cpp's own answer
        assert upstream.seen[-1][1]["system"] == "On main." and len(upstream.seen[-1][1]["messages"]) == 1
        httpx.post(f"{url}/v1/messages", json={"model": "claude-haiku-4", "messages": []}, headers=key)
        assert [found["model"] for path, found in upstream.seen] == ["m", "m"]  # Claude Code's small model: the default
        long = {"model": "m", "messages": [{"role": "user", "content": "far too long"}]}
        overflow = httpx.post(f"{url}/v1/messages", json=long, headers=key)  # as Anthropic's API says it: Claude Code
        assert overflow.status_code == 400 and overflow.json()["error"] == {  # knows its context is too full
            "type": "invalid_request_error", "message": "prompt is too long: 9000 tokens > 8192 maximum"
        }  # fmt: skip
        httpx.post(f"{url}/v1/chat/completions", json={"model": "m", "stream": True, "messages": among}, headers=key)
        assert upstream.seen[-1][1]["stream_options"] == {"include_usage": True}  # its last event says what it used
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
        httpx.post(f"{url}/v1/messages", json={"model": "claude", "messages": []}, headers=key)
        assert upstream.seen[-1][1]["model"] == "m"  # Claude is not served here: the default answers
        monkeypatch.delenv("CERN_API_KEY")
        keyless = httpx.post(f"{url}/v1/messages", json=stream, headers=key)
        assert keyless.status_code == 503 and "No CERN API key" in keyless.json()["error"]["message"]
    finally:
        endpoint.shutdown()


def test_the_endpoint_answers_claude_codes_effort_at_the_nearest_a_model_takes(
    config_file, tmp_path, upstream, monkeypatch
):
    monkeypatch.setenv("CERN_API_KEY", "cern-key")
    qwen = {"template_kwargs": {"reasoning_effort": "{effort}"}, "efforts": ["off", "low", "high", "xhigh"]}
    models = {
        **BASE["models"],
        "m": {**BASE["models"]["m"], **qwen, "effort": "high"},
        "small": {**BASE["models"]["small"], "template_kwargs": {"enable_thinking": True}},  # it reads no effort
        "glm": {
            **GLM,
            "efforts": ["none", "low", "high"],
            "effort": "high",
            "request": {"reasoning_effort": "{effort}"},
        },
    }
    cern = {"url": f"{upstream.root}/v1", "private_dir": str(tmp_path / "private"), "proxy": ""}
    daemon = {"endpoint_port": 18095, "subagents": str(tmp_path / "subagents")}
    config = load_config(config_file(models=models, cern=cern, daemon=daemon, agent={"models": ["m"]}))
    monkeypatch.setattr(
        endpoint_module.Places,
        "place",
        lambda places, model, found, key, tools, host="", gone=None: contextlib.nullcontext(upstream),
    )
    endpoint = Endpoint(config, "secret", 0)
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{endpoint.server_address[1]}"

    def sent(path, **fields):  # thinking, as Claude Code asks for it while it is on
        hi = {"messages": [{"role": "user", "content": "Hi"}], "max_tokens": 50, "thinking": {"type": "adaptive"}}
        hi.update(fields)
        httpx.post(f"{url}{path}", json=hi, headers={"x-api-key": "secret"})
        return upstream.seen[-1][1]

    try:  # as Claude Code says it: in output_config.effort, Claude's scale
        asked = sent("/v1/messages", model="m", thinking={"type": "adaptive"}, output_config={"effort": "medium"})
        assert asked["chat_template_kwargs"] == {"reasoning_effort": "high"} and "output_config" not in asked
        for effort, taken in (("max", "xhigh"), ("low", "low"), ("xhigh", "xhigh")):
            assert sent("/v1/messages", model="m", output_config={"effort": effort})["chat_template_kwargs"] == {
                "reasoning_effort": taken
            }
        assert sent("/v1/messages", model="m")["chat_template_kwargs"] == {"reasoning_effort": "high"}  # its own
        off = sent("/v1/messages", model="m", thinking={"type": "disabled"}, output_config={"effort": "high"})
        assert off["chat_template_kwargs"] == {"reasoning_effort": "off", "enable_thinking": False}  # its lowest
        left = sent("/v1/messages", model="m", thinking=None, output_config={"effort": "high"})  # Claude Code's off
        assert left["chat_template_kwargs"] == {"reasoning_effort": "off", "enable_thinking": False}
        unread = sent("/v1/messages", model="small", output_config={"effort": "low"})
        assert unread["chat_template_kwargs"] == {"enable_thinking": True}  # its template's switch, as agents send it
        openai = sent("/v1/chat/completions", model="m", reasoning_effort="medium")
        assert openai["chat_template_kwargs"] == {"reasoning_effort": "high"} and "reasoning_effort" not in openai
        assert sent("/v1/messages", model="glm", output_config={"effort": "medium"})["reasoning_effort"] == "high"
        assert sent("/v1/chat/completions", model="glm", reasoning_effort="xhigh")["reasoning_effort"] == "high"
        assert sent("/v1/chat/completions", model="glm", reasoning_effort="none")["reasoning_effort"] == "none"
    finally:
        endpoint.shutdown()


def test_the_endpoint_asks_for_the_slot_that_caches_a_conversation_while_it_is_idle(config, upstream, monkeypatch):
    server = config.make_hosts()[0].servers["m"]
    monkeypatch.setattr(hosts.Server, "root", property(lambda self: upstream.root))
    monkeypatch.setattr(hosts.Server, "ensure", lambda self, state=None, abort=None, start=True: None)
    monkeypatch.setattr(endpoint_module, "choose_server", lambda hosts, model, run, store, abort, join=False: server)
    upstream.slots = [  # slot 0 holds the 1000 tokens of its answer read and all but the last of the 100 written
        {"id": 0, "n_ctx": 8192, "is_processing": False, "id_task": 3, "n_prompt_tokens": 1099},
        {"id": 1, "n_ctx": 8192, "is_processing": False, "id_task": 2, "n_prompt_tokens": 50},
    ]
    endpoint = Endpoint(config, "secret", 0)
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{endpoint.server_address[1]}/v1/messages"
    turn = {
        "model": "m", "max_tokens": 50, "stream": True, "messages": [{"role": "user", "content": "Read a."}],
        "tools": [{"name": "read", "input_schema": {"type": "object"}}],
    }  # fmt: skip
    try:
        for request in (turn, turn, {**turn, "tools": []}):  # two turns, then one without tools, as for a title
            assert httpx.post(url, json=request, headers={"x-api-key": "secret"}).status_code == 200
        upstream.slots[0]["id_task"] = 5  # another request was served there since
        for request in (turn, turn):  # llama.cpp chooses, then slot 0 again, which served it
            assert httpx.post(url, json=request, headers={"x-api-key": "secret"}).status_code == 200
        upstream.slots[0]["is_processing"] = True  # another request takes it meanwhile
        assert httpx.post(url, json=turn, headers={"x-api-key": "secret"}).status_code == 200
    finally:
        endpoint.shutdown()
    assert [body.get("id_slot") for path, body in upstream.seen] == [None, 0, None, None, 0, None]


def test_the_endpoint_holds_a_conversations_place_after_an_answer_that_calls_tools_alone(config, upstream, monkeypatch):
    server = config.make_hosts()[0].servers["m"]
    monkeypatch.setattr(hosts.Server, "root", property(lambda self: upstream.root))
    monkeypatch.setattr(hosts.Server, "ensure", lambda self, state=None, abort=None, start=True: None)
    monkeypatch.setattr(endpoint_module, "choose_server", lambda hosts, model, run, store, abort, join=False: server)
    endpoint = Endpoint(config, "secret", 0)
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{endpoint.server_address[1]}/v1"
    anthropic = {
        "model": "m", "max_tokens": 50, "stream": True, "messages": [{"role": "user", "content": "Read a."}],
        "tools": [{"name": "read", "input_schema": {"type": "object"}}],
    }  # fmt: skip
    openai = {**anthropic, "tools": [{"type": "function", "function": {"name": "read", "parameters": {}}}]}

    def holds(path: str, request: dict[str, Any]) -> bool:
        assert httpx.post(f"{url}{path}", json=request, headers={"x-api-key": "secret"}).status_code == 200
        key = endpoint_module.conversation_key(config.models["m"], request)  # the same of both APIs
        return endpoint.places.conversations[key].until > time.monotonic() + endpoint_module.QUIET_SECONDS / 2

    try:
        assert holds("/messages", anthropic)  # its model calls a tool, which its client runs before it goes on
        assert holds("/messages/count_tokens", anthropic)  # meanwhile, a count of its tokens changes nothing
        upstream.stop = "end_turn"
        assert not holds("/messages", anthropic)  # its last answer: its slot is free at once
        assert holds("/chat/completions", openai)  # llama.cpp says tool_calls in a chunk of its own
        upstream.plain = True
        assert not holds("/chat/completions", openai)
        upstream.plain = False  # an answer that would call a tool
        title = {**openai, "messages": [{"role": "user", "content": "A title for: Read a."}], "tools": []}
        assert not holds("/chat/completions", title)  # a request without tools holds nothing
    finally:
        endpoint.shutdown()


def test_your_runner_opens_the_endpoint_on_a_free_port_and_keeps_its_key(config):
    first = open_endpoint(config)
    assert first is not None and first.server_address[1] == 18095
    try:
        config.models["small"].port = 18096  # a server of F9 AI's may need it on this pc
        second = open_endpoint(config)  # another user's runner on the machine has the port
        assert second is not None and second.server_address[1] == 18097
        second.server_close()
        path = endpoint_module.endpoint_file(config)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        found = endpoint_of(config)
        assert found is not None and found["port"] == 18097 and found["key"] == first.key  # the key stays yours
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


def test_plain_words_find_the_arxiv_papers_that_have_them_all(config, tmp_path):
    assert arxiv_query("ttH H->cc to charm") == "all:ttH AND all:H AND all:cc AND all:charm"  # arXiv ORs plain words
    assert arxiv_query("flow-matching anomaly detection 13.6") == (
        "all:flow-matching AND all:anomaly AND all:detection AND all:13.6"
    )
    for query in ("ti:charm AND cat:hep-ex", 'abs:"charm Yukawa"', "charm OR bottom", "(charm)"):
        assert arxiv_query(query) == query  # in arXiv's query language: as it is
    assert arxiv_query("the of") == "the of"  # nothing but the words arXiv leaves out
    searched = []

    class Client:
        def get(self, path: str, **params: Any) -> Any:
            searched.append(params["q"])
            return []

    tools = ResourceTools(tmp_path, "read", config.tools, Client())
    assert tools.call("arxiv_search", json.dumps({"query": "ttH charm"})) == (
        "No paper on arXiv has all of these words, searched as all:ttH AND all:charm: leave some out, or join them "
        "with OR in arXiv's query language."
    )
    assert tools.call("arxiv_search", json.dumps({"query": "ti:ttH"})) == "arXiv has nothing for that search."
    assert searched == ["all:ttH AND all:charm", "ti:ttH"]


def test_a_copys_changes_go_back_into_its_folder_once_on_its_own_machine_and_never_over_yours(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    (proj / "a.py").write_text("x = 1\ny = 1\n")
    (proj / "gone.txt").write_text("old\n")
    subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(proj), *copies.IDENTITY, "commit", "-qm", "start"], check=True)
    shared = tmp_path / "subagents"
    copy, _ = copies.make_copy(shared, ME, proj)
    assert copies.give_back(copy) is None  # nothing changed yet
    repo = copy / copies.REPO
    (repo / "a.py").write_text("x = 2\ny = 1\n")
    (repo / "new.txt").write_text("made\n")
    (repo / "gone.txt").unlink()
    copies.write_changes(copy)
    monkeypatch.setattr(copies.socket, "gethostname", lambda: "elsewhere")
    assert copies.give_back(copy) is None  # a copy of another machine's folder: its /data0 is not this one's
    monkeypatch.undo()
    given = copies.give_back(copy)
    assert given == (True, f"Its changes are applied in {proj}: a.py, gone.txt, new.txt")
    assert (proj / "a.py").read_text() == "x = 2\ny = 1\n" and (proj / "new.txt").read_text() == "made\n"
    assert not (proj / "gone.txt").exists()  # as uncommitted changes, which you commit when you want
    assert copies.give_back(copy) == given  # once: what became of them, told again
    second, _ = copies.make_copy(shared, ME, proj)
    (second / copies.REPO / "a.py").write_text("x = 2\ny = 2\n")
    copies.write_changes(second)
    (proj / "a.py").write_text("x = 9\ny = 9\n")  # you changed those lines since
    kept, said = copies.give_back(second)
    assert not kept and said.startswith(f"Its changes did not apply in {proj} (")
    assert said.endswith("), so your files are as they were") and (proj / "a.py").read_text() == "x = 9\ny = 9\n"
    third, _ = copies.make_copy(shared, ME, proj)
    (third / copies.REPO / "b.txt").write_text("by hand\n")
    copies.write_changes(third)
    subprocess.run(["git", "apply", str(third / copies.PATCH)], cwd=proj, check=True)  # you took it yourself
    assert copies.give_back(third) == (True, f"Its changes are in {proj} already")


def test_the_hirer_sizes_an_agents_run_to_its_task(config, tmp_path):
    started: list[dict[str, Any]] = []

    class Daemon:  # the daemon's API of your subagents, as you
        def post(self, path: str, data: dict[str, Any]) -> Any:
            started.append(data)
            return {**data, "id": f"a{len(started)}", "status": "waiting"}

        def get(self, path: str, **params: Any) -> Any:
            assert path == "/api/front"  # whether a runner runs the model of an agent that waits: no word
            return {}

    tools = AssistantTools(config, tmp_path / "config.yaml", Daemon(), workdir=tmp_path)
    sweep = {"task": "Read it all.", "model": "m", "mode": "none", "max_turns": 200, "max_compactions": 20}
    said = tools.call("hire_agent", json.dumps({**sweep, "compact_at": 0.8}))
    assert said == (
        "Hired agent a1 on m, mode none, with no files, up to 200 turns and 20 handoff notes: waiting. agent_status "
        "shows it."
    )
    given = {key: started[0][key] for key in ("max_turns", "max_compactions", "compact_at")}
    assert given == {"max_turns": 200, "max_compactions": 20, "compact_at": 0.8}
    claude = {"task": "Fix a.py.", "model": "claude", "mode": "none", "max_turns": 30}
    said = tools.call("hire_agent", json.dumps(claude))
    assert said.endswith("with no files, up to 30 turns: waiting. agent_status shows it.")
    said = tools.call("hire_agent", json.dumps({**claude, "cap_usd": 2}))  # a Claude agent spends without a cap
    assert said.startswith("Error: wrong arguments for hire_agent") and len(started) == 2
    said = tools.call("hire_agent", json.dumps({"task": "Look.", "model": "glm", "mode": "none"}))
    assert ", up to 40 turns and 3 handoff notes: waiting." in said and "max_turns" not in started[-1]  # F9 AI's own


def test_your_claude_tells_you_to_start_your_runner_when_your_agents_wait_for_one(config, tmp_path):
    runners: list[dict[str, Any]] = []  # none runs
    down = False

    class Daemon:  # the daemon's API of your subagents, as you
        def post(self, path: str, data: dict[str, Any]) -> Any:
            return {**data, "id": "a1", "status": "waiting"}

        def get(self, path: str, **params: Any) -> Any:
            if down:
                raise HubError("The F9 AI daemon on pc12 does not answer.")
            if path == "/api/subagents":
                return [{"id": "a1", "model": "m", "mode": "none", "status": "waiting", "task": "Look.", "created": 1}]
            assert path == "/api/front"
            local = {"agents": 2, "free": 0, "running": 0, "hosts": ["a"], "online": False, "why": None}
            return {"user": ME, "runners": runners, "supply": {"m": local}}

    tools = AssistantTools(config, tmp_path / "config.yaml", Daemon(), workdir=tmp_path)
    steps = (
        "No runner runs m now, and the user's runner does not run. Tell the user to start it with `f9-ai runner start` "
        "in a terminal, first `kinit && aklog` if their Kerberos ticket or AFS token expired."
    )
    hire = json.dumps({"task": "Look.", "model": "m", "mode": "none"})
    assert tools.call("hire_agent", hire).endswith(f"agent_status shows it.\n\n{steps}")
    assert tools.call("agent_status", "{}").endswith(f"agent_status with ids gives their reports.\n{steps}")
    assert tools.call("models", "{}").endswith(f"\n\n{steps}")
    runners.append({"user": ME})  # it runs: the agent waits for no runner of yours
    assert tools.call("hire_agent", hire).endswith("agent_status shows it.")
    assert "runner start" not in tools.call("agent_status", json.dumps({"ids": ["a1"]}))
    tools.cancelled = lambda: True  # the client gave up the call: it waits no longer
    began = time.monotonic()
    assert tools.call("agent_status", json.dumps({"ids": ["a1"], "wait": 6})) == "Cancelled."
    assert time.monotonic() - began < 3
    down = True  # an error of the daemon is an answer, not the end of the server
    assert tools.call("agent_status", "{}") == "Error: The F9 AI daemon on pc12 does not answer."


def test_your_claude_starts_agents_from_the_swarms_pledge_and_waits_for_their_reports(config, tmp_path):
    started: list[dict[str, Any]] = []
    agents: dict[str, dict[str, Any]] = {}
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("x = 1\n")

    class Daemon:  # the daemon's API of your subagents, as you
        def post(self, path: str, data: dict[str, Any]) -> Any:
            if path == "/api/subagents":
                started.append(data)
                name = f"a{len(started)}"
                agents[name] = {
                    **data, "id": name, "status": "waiting", "runner": "", "started": 0, "result": {},
                    "created": len(started),
                }  # fmt: skip
                return agents[name]
            assert path == "/api/subagents/a1/stop"
            agents["a1"]["status"] = "stopped"
            return agents["a1"]

        def get(self, path: str, **params: Any) -> Any:
            if path == "/api/front":  # what the pool runs now, for models
                stopped = {"agents": 0, "free": 0, "why": "the masters' budget gives it no agent"}
                local = {"agents": 2, "free": 1, "running": 1, "hosts": ["a"], "online": True, "budget": None}
                pledged = {"agents": 3, "online": 3, "givers": ["bob", "eve"], "running": 1, "free": 2, "why": None}
                return {"supply": {"m": local, "glm": stopped, "claude": pledged}}
            assert path == "/api/subagents"
            for found in agents.values():
                if found["status"] != "waiting":
                    continue
                result = {"id": "r1", "final": "arxiv-1"}
                if found["copy"]:  # the agent, on bob's runner, changes its copy
                    (Path(found["copy"]) / "repo" / "a.py").write_text("x = 2\n")
                    result = {"id": "r2", "final": "Fixed.", "patch": str(copies.write_changes(Path(found["copy"])))}
                found.update(status="done", runner="bob", result=result)
            return list(agents.values())

    tools = AssistantTools(config, tmp_path / "config.yaml", None, workdir=proj)
    assert tools.call("hire_agent", json.dumps({"task": "x"})).startswith("Error: Log in first, with f9-ai login")
    tools = AssistantTools(config, tmp_path / "config.yaml", Daemon(), workdir=proj)
    names = [schema["function"]["name"] for schema in tools.schemas()]
    assert {"models", "hire_agent", "agent_status", "fire_agent", "knowledge_search"} <= set(names)
    listed = tools.call("models", "{}")
    assert (
        "- m (local, free, family f, no effort levels): its pcs take 2 at once, online on 1 pc, 1 running, 1 free"
        in listed
    )
    assert "- glm (CERN AI Gateway, free, family glm, no effort levels; unusable now: the masters' budget" in listed
    assert (
        "- claude (Claude from the pledges, $1 and $5 per million tokens in and out, efforts low, medium, high, xhigh, "
        "max; the masters allow 3 at once, 3 online through the runners of bob, eve, 1 running, 2 free now)"
    ) in listed
    assert "An agent without a model gets the first of m the pool runs now, else a local one." in listed
    said = tools.call("hire_agent", json.dumps({"task": "Find the charm paper.", "model": "glm", "mode": "none"}))
    assert said == (
        "Hired agent a1 on glm, mode none, with no files, up to 40 turns and 3 handoff notes: waiting. agent_status "
        "shows it."
    )
    assert started[0] == {
        "task": "Find the charm paper.", "model": "glm", "mode": "none", "workdir": "", "copy": "", "subdir": "",
        "effort": "", "client": "",
    }  # fmt: skip
    report = tools.call("agent_status", json.dumps({"ids": ["a1", "zz"], "wait": 5}))
    assert "Agent a1 on glm, mode none, with no files, on the runner of bob: done, run r1.\narxiv-1" in report
    assert "Agent zz: no agent of yours, or over for long." in report
    said = tools.call("hire_agent", json.dumps({"task": "Fix a.py", "model": "claude", "mode": "write"}))
    assert said.startswith(f"Hired agent a2 on claude, mode write, on a copy of {proj}: waiting.")
    copy = Path(started[1]["copy"])
    assert started[1]["workdir"] == str(proj) and copy.parent == tmp_path / "subagents" / ME  # in the shared folder
    report = tools.call("agent_status", json.dumps({"ids": ["a2"]}))
    patch = config.state_dir / "subagents" / "a2.patch"  # yours, kept beside your runs
    assert f"Its changes are applied in {proj}: a.py." in report  # done: what it changed is in your folder
    assert patch.is_file() and (proj / "a.py").read_text() == "x = 2\n"
    (proj / "a.py").write_text("x = 3\n")  # yours since
    again = tools.call("agent_status", json.dumps({"ids": ["a2"]}))
    assert f"Its changes are applied in {proj}: a.py." in again and (proj / "a.py").read_text() == "x = 3\n"  # once
    assert tools.call("agent_status", "{}") == (
        "- a2 done, on claude, mode write, with a patch: Fix a.py\n- a1 done, on glm, mode none: Find the charm paper.\n"
        "agent_status with ids gives their reports."
    )  # without ids, a line each, the newest first, and no reports
    assert (
        tools.call("fire_agent", json.dumps({"id": "a1"}))
        == "Agent a1 is fired, stopped: its transcript stays where it ran."
    )
    served = BoardServer(tools).answer({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert served is not None and "hire_agent" in [tool["name"] for tool in served["result"]["tools"]]
    upfront = {
        tool["name"] for tool in served["result"]["tools"] if tool.get("_meta") == {"anthropic/alwaysLoad": True}
    }
    assert upfront == {"knowledge_search", "code_list_projects", "code_search_graph", "hire_agent"}  # at once
    server = BoardServer(tools)  # as `f9-ai mcp` wires it: the client that starts an agent is told
    tools.asker = lambda: client_name(server.client_name)
    hello = server.answer(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "Visual Studio Code"}}}
    )
    told = hello["result"]["instructions"] if hello is not None else ""  # what Claude Code shows at a session's start
    assert told.startswith("F9 AI: the group's shared sources, models and agents") and told.endswith(
        f"{AGENTS_GUIDE}\n\n{OCR_GUIDE}\n\n{USER_STEPS_GUIDE}"
    )  # last, that Claude Code tells its user what only they can do
    assert "subforum" not in told and "swarm" not in [tool["name"] for tool in served["result"]["tools"]]
    assert KNOWLEDGE_GUIDE in told and CODE_GUIDE in told and ATLAS_GUIDE not in told  # no ATLAS token here
    assert "arxiv" not in told.lower()  # your Claude Code searches the web itself
    sources = ResourceTools(tmp_path, "none", ToolsConfig(), tools.client).instructions()  # a Claude subagent's
    assert sources.startswith("F9 AI's shared sources:") and AGENTS_GUIDE not in sources and CODE_GUIDE in sources
    assert f"{KNOWLEDGE_GUIDE} {ARXIV_GUIDE}" in sources  # it has arXiv's search
    tools.call("hire_agent", json.dumps({"task": "Find the bottom paper.", "model": "glm", "mode": "none"}))
    assert started[-1]["client"] == "VS Code"


def test_a_copy_holds_your_folder_as_it_is_and_brings_back_the_agents_changes(tmp_path, monkeypatch):
    def git(folder: Path, *args: str) -> str:
        command = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t", *args]
        return subprocess.run(command, capture_output=True, text=True, check=True).stdout

    proj = repository(tmp_path / "proj")
    (proj / ".gitignore").write_text("data/\n*.dat\n")
    (proj / "old.py").write_text("o = 1\n")
    inner = repository(proj / "inner")  # a repository nested in it, which it tracks as such
    (inner / "table.dat").write_text("1 2\n")  # the top ignores *.dat: inner tracks it all the same
    (inner / ".gitignore").write_text("*.log\n")
    git(inner, "add", "-A")
    git(inner, "commit", "-qm", "Table")
    git(proj, "add", "-A")
    git(proj, "commit", "-qm", "Inner")
    (inner / "loose.py").write_text("l = 1\n")  # new in inner
    (inner / "run.log").write_text("ran\n")  # inner ignores it
    vendor = repository(proj / "vendor")  # another, which the top does not track
    repository(vendor / "deep")  # and one in it
    (proj / "calc.py").write_text("x = 2\n")  # not committed
    (proj / "old.py").unlink()  # deleted, not committed
    (proj / "staged.py").write_text("s = 1\n")
    git(proj, "add", "staged.py")  # staged, not committed
    (proj / "new.py").write_text("y = 1\n")  # not added
    (proj / "data").mkdir()
    (proj / "data" / "big.root").write_text("events")  # ignored: never copied
    (proj / "src").mkdir()
    (proj / "src" / "m.py").write_text("m = 1\n")
    before = [git(folder, "status", "--porcelain") + git(folder, "for-each-ref") for folder in (proj, inner, vendor)]
    shared = tmp_path / "subagents"  # made by the first copy
    copy, subdir = copies.make_copy(shared, ME, proj / "src")
    repo = copy / "repo"
    assert subdir == "src" and (repo / "calc.py").read_text() == "x = 2\n" and (repo / "staged.py").is_file()
    assert (repo / "new.py").is_file() and (repo / "src" / "m.py").is_file() and not (repo / "data").exists()
    assert not (repo / "old.py").exists()
    assert {"inner/table.dat", "inner/loose.py", "vendor/calc.py", "vendor/deep/calc.py"} <= set(
        git(repo, "ls-files").split()
    )
    assert not (repo / "inner" / "run.log").exists()  # each repository's own ignore rules
    assert list(repo.rglob(".git")) == [repo / ".git"]  # one repository, at the top: it holds every change
    assert stat.S_IMODE(copy.stat().st_mode) & 0o070 == 0o070  # the group's: a pledger's runner works in it
    after = [git(folder, "status", "--porcelain") + git(folder, "for-each-ref") for folder in (proj, inner, vendor)]
    assert after == before  # yours untouched: their indexes, branches and stashes as they were
    (repo / "src" / "m.py").write_text("m = 2\n")
    git(repo, "commit", "-qam", "The agent's commit")
    (repo / "added.py").write_text("z = 1\n")
    (repo / "inner" / "calc.py").write_text("x = 3\n")
    (repo / "vendor" / "new.py").write_text("v = 1\n")
    patch = copies.write_changes(copy)
    assert patch is not None and copies.patched_files(patch) == [
        "added.py",
        "inner/calc.py",
        "src/m.py",
        "vendor/new.py",
    ]
    subprocess.run(["git", "-C", str(proj), "apply", str(patch)], check=True)  # one patch, into the nested ones too
    assert (proj / "src" / "m.py").read_text() == "m = 2\n" and (proj / "added.py").is_file()
    assert (inner / "calc.py").read_text() == "x = 3\n" and (vendor / "new.py").is_file()
    plain = tmp_path / "plain"  # in no repository, with one nested in it
    plain.mkdir()
    (plain / "notes.txt").write_text("a\n")
    athena = repository(plain / "athena")
    other, inside = copies.make_copy(shared, ME, plain)
    assert (
        inside == "" and (other / "repo" / "notes.txt").is_file() and (other / "repo" / "athena" / "calc.py").is_file()
    )
    assert copies.write_changes(other) is None and not (plain / ".git").exists()
    (other / "repo" / "athena" / "calc.py").write_text("x = 4\n")
    changed = copies.write_changes(other)
    assert changed is not None
    subprocess.run(["git", "apply", str(changed)], cwd=plain, check=True)
    assert (athena / "calc.py").read_text() == "x = 4\n" and not (plain / ".git").exists()
    monkeypatch.setattr(copies, "MAX_FILES", 0)
    with pytest.raises(copies.CopyError, match="too many to copy for an agent"):
        copies.make_copy(shared, ME, plain)
    assert sorted(path.name for path in (shared / ME).iterdir()) == sorted([copy.name, other.name])


@pytest.fixture
def pool(config_file, tmp_path):
    """Return a pool of the test models with two runners: yours, which pledges your CERN models, and bob's, which
    pledges half the week of his Claude subscription; the masters' budget gives glm two agents and Claude three.
    """
    config = load_config(
        config_file(models={**BASE["models"], "glm": GLM}, daemon={"subagents": str(tmp_path / "subagents")})
    )
    board = Board(tmp_path / "board.db", 100, 1500)
    board.set_pledge(ME, 0.0, True)
    board.set_pledge("bob", 50.0, False)
    found = Pool(config.models, board)
    found.set_budget({"glm": 2, "claude": 3})
    mine = found.hello(ME, "pc", {}, None)
    bobs = found.hello("bob", "pc2", {}, None)
    yield SimpleNamespace(pool=found, config=config, board=board, mine=mine, bobs=bobs)
    board.close()


def test_your_own_session_leases_slots_of_the_gpu_pcs_in_your_fair_share(pool):
    found = pool.pool

    def bob_runs(key: str) -> None:
        found.start("talk", "bob", key, "f9_ai.swarm.member", [], {}, Path("log"), "m", False)  # bob's subforum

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


def test_the_pool_counts_the_gpu_time_that_no_hub_counts(pool, monkeypatch):
    found = pool.pool
    found.models = {**found.models, "m": dataclasses.replace(found.models["m"], args=["--parallel", "2"])}
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(pool_module, "time", SimpleNamespace(time=lambda: clock.now, monotonic=time.monotonic))
    lease = found.lease(pool.mine.token, "m", 4)
    log = Path("log")
    found.start(f"~{ME}", ME, "a1", "f9_ai.swarm.subagent", [], {}, log, "m", True)  # your subagent
    found.start("talk", "bob", "t1", "f9_ai.swarm.member", [], {}, log, "m", False)  # a task: its hub counts it
    found.start("talk", "bob", "wake", "f9_ai.swarm.wake", [], {}, log, "m", False, own=True)  # its Admin's wake
    carol = found.hello("carol", "pc3", {"glm": "no key"}, None)
    assert "lease" in found.route(carol.token, "glm")  # on CERN: no GPU of ours
    for process in found.processes.values():
        process.started = 1000.0
    clock.now = 1030.0
    found.release(pool.mine.token, lease)  # given back after 30 s
    clock.now = 1060.0
    assert found.meter() == {(f"~{ME}", "m"): 45.0, ("talk", "m"): 30.0}  # of a server's two slots, one each
    clock.now = 1090.0
    subagent = found.processes[f"~{ME}/a1"]
    found.poll(subagent.runner, {"exits": {f"~{ME}/a1": 0}, "running": []}, 0)  # it ends
    found.forget(f"~{ME}", "a1")
    clock.now = 1120.0
    assert found.meter() == {(f"~{ME}", "m"): 15.0, ("talk", "m"): 30.0}  # to its end, and the wake goes on
    assert found.meter() == {}  # nothing more till time goes on
    other = found.lease(pool.mine.token, "m", 4)
    found.start(f"~{ME}", ME, "a2", "f9_ai.swarm.subagent", [], {}, log, "m", True)
    found.processes[f"~{ME}/{other}"].started = found.processes[f"~{ME}/a2"].started = 1120.0
    clock.now = 1130.0
    found.end_lease(ME, other)  # its request over
    found.forget(f"~{ME}", "a2")  # stopped before its runner told
    found.bye(pool.bobs.token)  # bob's runner leaves: the wake is over
    clock.now = 1200.0
    assert found.meter() == {(f"~{ME}", "m"): 10.0, ("talk", "m"): 5.0}


def test_a_session_gets_cern_from_the_pledges_of_others_in_its_fair_share(pool):
    found = pool.pool
    carol = found.hello("carol", "pc3", {"glm": "no key"}, None)
    assert found.route(pool.mine.token, "glm") == {"runner": "self"}  # on your own key
    first = found.route(carol.token, "glm")
    assert first["runner"] == ME and found.processes[f"~carol/{first['lease']}"].lease  # on your pledge of two
    assert found.route(carol.token, "glm")["runner"] == ME
    assert found.route(carol.token, "glm") == {"wait": ROUTE_WAIT}  # both in use: carol waits
    found.end_lease("carol", first["lease"])
    assert found.route(carol.token, "glm")["runner"] == ME
    with pytest.raises(ValueError, match="claude is no CERN model"):
        found.route(carol.token, "claude")  # a Claude login serves Claude Code alone: an agent runs whole instead


def test_the_daemon_relays_an_answer_and_puts_what_it_used_on_the_pledge(pool):
    found = pool.pool
    carol = found.hello("carol", "pc3", {"glm": "no key"}, None)
    relays = Relays(found, pool.board, pool.config)
    with pytest.raises(BoardError, match="No lease nope of yours runs"):
        relays.open(carol.token, {"lease": "nope"})
    lease = found.route(carol.token, "glm")["lease"]
    body = {"model": "glm", "messages": [{"role": "user", "content": "Hi"}]}
    relay = relays.open(carol.token, {"lease": lease, "path": "/v1/messages", "body": body, "client": "VS Code"})
    [job] = pool.mine.jobs  # your runner makes the answer, on your key
    assert job == {"kind": "relay", "key": relay.id, "model": "glm", "path": "/v1/messages", "body": body}
    with pytest.raises(BoardError, match="No such relayed request of this runner"):
        relays.put(carol.token, {"id": relay.id, "data": ""})  # only the pledger's runner answers it
    relays.put(pool.mine.token, {"id": relay.id, "status": 200, "data": base64.b64encode(b"event: x\n\n").decode()})
    assert relay.batches.get_nowait()["data"] == b"event: x\n\n"
    relays.close(relay, {"input_tokens": 12, "output_tokens": 7})
    assert f"~carol/{lease}" not in found.processes  # its lease is over
    [used] = pool.board.costs()["by_forum"]
    assert (used["forum"], used["tokens"], used["usd"]) == ("~carol", 19, 0.0)  # carol's own use, on your free key
    assert pool.board.costs()["by_user"][0]["user"] == ME  # on your pledge
    [row] = pool.board._all("SELECT client, requests, role FROM usage")
    assert row == {"client": "VS Code", "requests": 1, "role": "session"}  # one request of carol's VS Code
    assert pool.board._all("SELECT tool FROM tools") == []  # it brought no tool's result back
    for answered in ({"input_tokens": 3, "output_tokens": 1}, {}):  # answered, then one that its runner never answered
        lease = found.route(carol.token, "glm")["lease"]
        data = {
            "lease": lease,
            "path": "/v1/messages",
            "body": {"model": "glm", "messages": RESULTS},
            "client": "VS Code",
        }
        relays.close(relays.open(carol.token, data), answered)
    assert pool.board._all("SELECT forum, tool, calls, via, client FROM tools") == [
        {"forum": "~carol", "tool": "read_file", "calls": 2, "via": "session", "client": "VS Code"},
        {"forum": "~carol", "tool": "get_issue", "calls": 1, "via": "session", "client": "VS Code"},
    ]  # fmt: skip  # the tools whose results the answered request brought back, once
    rows = pool.board._all("SELECT id FROM usage")
    lease = found.route(carol.token, "glm")["lease"]
    data = {"lease": lease, "path": "/v1/messages", "body": body, "client": "Claude Code", "metered": True}
    relays.close(relays.open(carol.token, data), {"input_tokens": 50, "output_tokens": 5})
    assert f"~carol/{lease}" not in found.processes and pool.board._all("SELECT id FROM usage") == rows
    # an Admin's session on carol's endpoint: it records what it used itself, and the books take it once


def test_the_daemon_places_your_subagents_on_the_whole_pledge(pool):
    found = pool.pool
    agents = Subagents(found, pool.config, lambda model: 2, pool.board)
    yours = Path(pool.config.daemon.subagents) / ME

    def copy(name: str) -> str:  # as f9-ai makes it, on your machine
        (yours / name / "repo").mkdir(parents=True)
        return str(yours / name)

    write = {"task": "Fix a.py", "model": "glm", "mode": "write", "workdir": "/data0/me/proj"}
    with pytest.raises(BoardError, match="works on a copy of its folder in the shared folder"):
        agents.start(ME, write)
    with pytest.raises(BoardError, match="works on a copy of its folder"):
        agents.start("bob", {**write, "copy": copy("0000000000aa")})  # yours, not bob's
    with pytest.raises(BoardError, match="is not inside its copy"):
        agents.start(ME, {**write, "copy": copy("0000000000bb"), "subdir": "../x"})
    with pytest.raises(BoardError, match="no chat model nope"):
        agents.start(ME, {"task": "x", "model": "nope", "mode": "none"})
    with pytest.raises(BoardError, match=r"hire_agent\.effort 'huge' does not suit claude, which takes low"):
        agents.start(ME, {"task": "x", "model": "claude", "mode": "none", "effort": "huge"})
    research = agents.start(
        ME, {"task": "Read the charm papers.", "model": "claude", "mode": "none", "client": "VS Code"}
    )
    assert research["status"] == "running" and research["runner"] == "bob"  # on bob's pledge of Claude
    assert "used" not in research and "tools" not in research and research["client"] == "VS Code"
    assert "token" not in research  # its token is its own, never shown
    [job] = pool.bobs.jobs
    assert (job["module"], job["forum"], job["owner"], job["args"]) == (
        "f9_ai.swarm.subagent", f"~{ME}", ME, [research["id"], "claude", "none", "-", "-", "."]
    )  # fmt: skip
    assert job["env"]["F9_AI_SUBAGENT_TASK"] == "Read the charm papers."  # in its environment, not its args
    assert job["env"][EXTRA_VARIABLE] == "0"  # bob pledges no extra usage: it stops if his subscription is spent
    assert job["log"].endswith(f"/{{user}}/subagents/{research['id']}.log")  # on bob's machine, as bob
    coding = agents.start(ME, {**write, "copy": copy("0000000000cc")})
    assert coding["runner"] == ME and pool.mine.jobs[-1]["args"][3:] == [str(yours / "0000000000cc"), "-", "."]
    claude = agents.start(
        ME, {**write, "model": "claude", "mode": "full", "copy": copy("0000000000dd"), "subdir": "src"}
    )
    assert claude["runner"] == "bob"  # with your files too: on bob's Claude login, on its copy, as a board's agent
    assert pool.bobs.jobs[-1]["args"][3:] == [str(yours / "0000000000dd"), "-", "src"]
    assert pool.bobs.jobs[-1]["sandbox"] == str(yours / "0000000000dd")  # sandboxed there, it writes its copy alone
    agents.stop(ME, claude["id"])
    waiting = agents.start(ME, {**write, "copy": copy("0000000000ee")})
    agents.start(ME, {**write, "copy": copy("0000000000ff")})
    assert agents.agents[waiting["id"]].status == "running" and agents.listing(ME)[-1]["status"] == "waiting"
    token = agents.agents[research["id"]].token
    told = {"prompt_tokens": 100, "cached_tokens": 50, "completion_tokens": 10, "usd": 0.5, "turns": 2,
            "tools": {"mcp__f9-ai__knowledge_search": 2, "Read": 1}, "extra_usd": 0.1}  # fmt: skip
    assert agents.progress(token, told) == {"stop": None}
    assert agents.agents[research["id"]].cache_told  # as a runner of before, which does not say
    assert agents.progress(token, {**told, "cache_told": False}) == {"stop": None}  # the same again: nothing more
    assert not agents.agents[research["id"]].cache_told and "cache_told" not in agents.listing(ME)[0]
    with pytest.raises(Forbidden):
        agents.progress("not-a-token", told)
    final = {
        **told,
        "prompt_tokens": 300,
        "usd": 0.75,
        "turns": 3,
        "tools": {**told["tools"], "Read": 4},
        "extra_usd": 0.3,
    }
    assert agents.report(
        token,
        {
            "id": "r1",
            "status": "done",
            "final": "Three papers.",
            "compactions": 2,
            "read_s": 1.5,
            "write_s": 8.0,
            **final,
        },
    ) == {"taken": True}
    used = pool.board._all(
        "SELECT forum, actor, model, tier, input_tokens, usd, requests, role, runner, client FROM usage"
    )
    assert used == [
        {"forum": f"~{ME}", "actor": research["id"], "model": "claude", "tier": "claude", "input_tokens": 100,
         "usd": 0.5, "requests": 2, "role": "subagent", "runner": "bob", "client": "VS Code"},
        {"forum": f"~{ME}", "actor": research["id"], "model": "claude", "tier": "claude", "input_tokens": 200,
         "usd": 0.25, "requests": 1, "role": "subagent", "runner": "bob", "client": "VS Code"},
    ]  # fmt: skip  # as your own use, on bob's pledge, which pays it
    paid = pool.board._all("SELECT SUM(extra_usd) AS usd FROM usage WHERE runner = 'bob'")[0]["usd"]
    assert paid == pytest.approx(0.3)  # of it, what bob's login paid on top of its subscription
    calls = pool.board._all("SELECT tool, SUM(calls) AS n, via FROM tools GROUP BY tool, via ORDER BY tool")
    assert calls == [
        {"tool": "knowledge_search", "n": 2, "via": "agent"},
        {"tool": "read_file", "n": 4, "via": "agent"},
    ]
    with pytest.raises(Forbidden):
        agents.report("not-a-token", {})
    assert (
        agents.agents[research["id"]].status == "done"
        and agents.agents[research["id"]].result["final"] == "Three papers."
        and [agents.agents[research["id"]].result[key] for key in ("compactions", "read_s", "write_s")] == [2, 1.5, 8.0]
    )
    assert agents.of_token(token) is None  # over: its token reads no more
    stopped = agents.stop(ME, coding["id"])
    assert stopped["status"] == "stopped" and {"kind": "terminate", "key": f"~{ME}/{coding['id']}"} in pool.mine.jobs
    with pytest.raises(NotFound):
        agents.stop("bob", waiting["id"])  # not bob's
    found.processes[f"~{ME}/{waiting['id']}"].code = 1  # its process ended, with no report
    began = agents.agents[waiting["id"]].started
    agents.step()
    assert agents.agents[waiting["id"]].status == "failed"
    agents.step()  # the pool has forgotten it by now
    assert agents.agents[waiting["id"]].started == began > 0  # so that a review can say how long it took
    assert agents.listing(ME)[-1]["status"] == "running"  # the one that waited starts in its place
    kept = {
        row["id"]: row for row in pool.board._all("SELECT id, status, runner, client, started, ended FROM subagents")
    }
    assert (
        kept[research["id"]]["status"] == "done" and kept[research["id"]]["client"] == "VS Code"
    )  # for the front page
    assert kept[waiting["id"]]["status"] == "failed" and kept[coding["id"]]["status"] == "stopped"
    assert kept[claude["id"]]["ended"] and len(kept) == 5  # every one it started
    agents.agents[claude["id"]].ended = time.time() - KEEP_SECONDS - 1
    agents.step()
    assert claude["id"] not in agents.agents
    wait_for(lambda: not (yours / "0000000000dd").exists())  # its copy goes with it
    os.utime(yours / "0000000000aa", (1.0, 1.0))  # a day old, and no agent works on it: forgotten in a restart
    os.utime(yours / "0000000000ee", (1.0, 1.0))  # its agent is still known
    agents.sweep()
    assert not (yours / "0000000000aa").exists() and (yours / "0000000000ee").exists()
    assert (yours / "0000000000bb").exists()  # fresh: such as one being made for an agent now


def test_the_daemon_checks_the_limits_a_hirer_gives_and_hands_them_on(pool):
    agents = Subagents(pool.pool, pool.config, lambda model: 2, pool.board)
    with pytest.raises(BoardError, match=r"agent\.max_turns, agent\.max_tokens and agent\.request_timeout must be"):
        agents.start(ME, {"task": "x", "model": "claude", "mode": "none", "max_turns": 0})
    with pytest.raises(BoardError, match=r"agent\.compact_at must be in \(0, 1\], got 2\.0"):
        agents.start(ME, {"task": "x", "model": "claude", "mode": "none", "compact_at": 2})
    with pytest.raises(BoardError, match="The max_compactions of a subagent is a number, not 'many'"):
        agents.start(ME, {"task": "x", "model": "claude", "mode": "none", "max_compactions": "many"})
    sized = agents.start(ME, {"task": "Read it all.", "model": "claude", "mode": "none", "max_turns": 3})
    assert sized["limits"] == {"max_turns": 3}
    env = pool.bobs.jobs[-1]["env"]  # on bob's runner, which pledges Claude
    assert json.loads(env[LIMITS_VARIABLE]) == {"max_turns": 3}
    token = agents.agents[sized["id"]].token
    told = {"prompt_tokens": 100, "cached_tokens": 0, "completion_tokens": 10, "usd": 0.5, "turns": 2, "tools": {}}
    assert agents.progress(token, told) == {"stop": None}
    stop = agents.progress(token, {**told, "turns": 3})  # a Claude session counts no turns of its own
    assert stop == {"stop": "You took 3 turns, as many as you were given: write what you have."}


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

        def get(self, path: str, **params: Any) -> Any:
            assert path in ("/api/relay/atlas", "/api/relay/indico", "/api/relay/gitlab", "/api/relay/cds")
            return {"tools": {}}  # its user added no token

    monkeypatch.setattr(subagent_module, "HubClient", Daemon)
    upstream.plain = True  # the gateway answers in a line
    monkeypatch.setenv("F9_AI_CONFIG", str(path))
    monkeypatch.setenv("F9_AI_TOKEN", "agent-token")
    monkeypatch.setenv("F9_AI_API", "http://127.0.0.1:1")
    monkeypatch.setenv("F9_AI_SUBAGENT_TASK", "Say hi.")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert subagent_module.main(["a1", "glm", "none", "-", "-", "."]) == 0
    [(where, report)] = sent
    assert where == "/api/subagents/report" and report["status"] == "done" and report["final"] == "Hi"
    assert report["host"] == "cern" and report["model"] == "glm"  # on the runner's own CERN key
    assert upstream.seen[-1][1]["auth"] == "Bearer cern-key" and report["patch"] == ""
    monkeypatch.setenv(LIMITS_VARIABLE, json.dumps({"max_turns": 7, "max_compactions": 9}))
    assert subagent_module.main(["a3", "glm", "none", "-", "-", "."]) == 0
    run = json.loads((load_config(path).state_dir / "runs" / f"{sent[-1][1]['id']}.json").read_text())
    assert run["max_turns"] == 7  # as its hirer gave it
    monkeypatch.delenv(LIMITS_VARIABLE)
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("x = 1\n")
    copy, subdir = copies.make_copy(tmp_path / "subagents", ME, proj)
    (copy / "repo" / "a.py").write_text("x = 2\n")  # what the agent changed in its copy
    assert subagent_module.main(["a2", "glm", "write", str(copy), "-", subdir or "."]) == 0
    patch = sent[-1][1]["patch"]
    assert patch == str(copy / "changes.patch") and copies.patched_files(Path(patch)) == ["a.py"]  # for its user


def test_the_endpoint_waits_for_its_lease_and_gives_it_back(config, upstream, monkeypatch):
    monkeypatch.setattr(
        endpoint_module.Places,
        "place",
        lambda places, model, found, key, tools, host="", gone=None: contextlib.nullcontext(upstream),
    )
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
            routes: list[dict[str, Any]] = [{"runner": "self"}, {"wait": 1}, {"lease": "r1", "runner": "bob"}]
            return routes[min(asked.count(f"route {model}"), 3) - 1]

        @contextmanager
        def relay(
            self, lease: str, model: str, path: str, request: dict[str, Any], client: str, metered: bool = False
        ) -> Iterator[tuple[int, str, Iterator[bytes]]]:
            asked.append(f"relay {lease} {model} {path} for {client}{', metered' if metered else ''}")
            yield 200, "text/event-stream", iter([b"event: message_start\n\n", b"event: message_stop\n\n"])

        def used(self, model: str, client: str, usage: dict[str, int], seconds: float, tools: dict[str, int]) -> None:
            told.append((model, client, usage, tools))

        def out(self) -> dict[str, Any]:
            return {}  # no pc is out of a model

    told: list[tuple[str, str, dict[str, int], dict[str, int]]] = []
    endpoint = Endpoint(config, "secret", 0, Runner())
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{endpoint.server_address[1]}"
    try:
        key = {"x-api-key": "secret", "User-Agent": "claude-cli/2.1.322 (external, cli)"}
        answer = httpx.post(f"{url}/v1/messages", json={"model": "m", "messages": RESULTS}, headers=key)
        assert answer.status_code == 200 and asked == ["lease m", "lease m", "release l1"]  # its turn, then back
        wait_for(lambda: told)
        assert told == [
            ("m", "Claude Code", {"input_tokens": 1000, "output_tokens": 100}, {"Read": 2, "mcp__github__get_issue": 1})
        ]  # for F9 AI's books: what it used, and the tools whose results it brought; F9 AI's MCP server's aside
        asked.clear()
        httpx.post(f"{url}/v1/messages", json={"model": "glm", "max_tokens": 5, "messages": RESULTS}, headers=key)
        assert asked == ["route glm"] and upstream.seen[-1][1]["auth"] == "Bearer cern-key"  # on your own CERN key
        wait_for(lambda: len(told) == 2)
        assert told[1][:2] == ("glm", "Claude Code") and told[1][2]["output_tokens"] > 0  # told too
        assert told[1][3] == {"Read": 2, "mcp__github__get_issue": 1}
        httpx.post(f"{url}/v1/messages/count_tokens", json={"model": "glm", "messages": []}, headers=key)
        assert asked == ["route glm"]  # an estimate, made here: no pledge needed
        relayed = httpx.post(f"{url}/v1/messages", json={"model": "glm", "messages": []}, headers=key)
        assert relayed.text == "event: message_start\n\nevent: message_stop\n\n"  # bob's answer, as it came
        assert asked == [
            "route glm",
            "route glm",
            "route glm",
            "relay r1 glm /v1/messages for Claude Code",
        ]  # its turn came
        admin = {**key, ADMIN_HEADER: "a-subforum"}  # an Admin's session, which records what it used itself
        asked.clear()
        told.clear()
        httpx.post(f"{url}/v1/messages", json={"model": "m", "messages": RESULTS}, headers=admin)
        httpx.post(f"{url}/v1/messages", json={"model": "glm", "max_tokens": 5, "messages": RESULTS}, headers=admin)
        httpx.post(f"{url}/v1/messages", json={"model": "glm", "messages": []}, headers=admin)
        assert asked[-1] == "relay r1 glm /v1/messages for Claude Code, metered"  # nor the daemon, of a pledge's
        httpx.post(f"{url}/v1/messages", json={"model": "m", "messages": RESULTS}, headers=key)
        wait_for(lambda: told)
        assert [found[0] for found in told] == ["m"]  # the last alone, which was no Admin's
    finally:
        endpoint.shutdown()


def hang_up(port: int, request: dict[str, Any], hung_up: threading.Event) -> None:
    """Send `request` to the endpoint on `port` as a client would, then hang up once `hung_up` is set, unanswered."""
    body = json.dumps(request).encode()
    head = f"POST /v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: secret\r\nContent-Length: {len(body)}\r\n\r\n"
    with socket.create_connection(("127.0.0.1", port)) as client:
        client.sendall(head.encode() + body)
        hung_up.wait(10)


def test_the_endpoint_stops_waiting_and_gives_its_lease_back_when_its_client_hangs_up(config, monkeypatch, caplog):
    monkeypatch.setattr(logger, "propagate", True)  # its log, for caplog
    caplog.set_level(logging.INFO, logger="f9_ai")
    asked: list[str] = []
    seen: list[bool] = []  # what the endpoint found each time it looked whether the client was still there
    real = endpoint_module.EndpointHandler.gone

    def gone(handler: Any) -> bool:
        seen.append(real(handler))
        return seen[-1]

    monkeypatch.setattr(endpoint_module.EndpointHandler, "gone", gone)
    turn = {"comes": False}

    class Runner:  # your runner, which asks the daemon's pool
        def lease(self, model: str) -> dict[str, Any]:
            asked.append("lease")
            return {"lease": "l1"} if turn["comes"] else {"wait": 0.01}

        def release(self, key: str) -> None:
            asked.append(f"release {key}")

        def out(self) -> dict[str, Any]:
            return {}

    def choose(pcs: list[Any], model: Any, run: Any, store: Any, abort: Any, join: bool = False) -> Any:
        while not abort():  # the model loads meanwhile, for minutes
            time.sleep(0.01)
        raise hosts.Aborted("Stopped waiting: the run no longer needs it.")

    monkeypatch.setattr(endpoint_module, "choose_server", choose)
    endpoint = Endpoint(config, "secret", 0, Runner())
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    port = endpoint.server_address[1]
    request = {"model": "m", "max_tokens": 5, "messages": RESULTS, "tools": [{"name": "Read", "input_schema": {}}]}
    try:
        hung_up = threading.Event()
        client = threading.Thread(target=hang_up, args=(port, request, hung_up))
        client.start()
        wait_for(lambda: seen)
        assert not any(seen) and "release l1" not in asked  # it waits for its turn while its client waits
        hung_up.set()
        client.join()
        wait_for(lambda: any(seen))
        before = len(asked)
        time.sleep(0.2)
        assert len(asked) == before and set(asked) == {"lease"}  # it stopped asking for a turn, holding none
        turn["comes"], seen[:] = True, []
        hung_up = threading.Event()
        client = threading.Thread(target=hang_up, args=(port, request, hung_up))
        client.start()
        wait_for(lambda: seen)
        hung_up.set()  # the client gives up while the model loads
        client.join()
        wait_for(lambda: "release l1" in asked)  # its lease went back
        assert not list(endpoint.places.store.directory.glob("*.json"))  # and its place
        assert "The endpoint's request to m stopped: Stopped waiting" in caplog.text  # as a stop, not a failure
    finally:
        endpoint.shutdown()


def test_a_request_brings_back_the_results_of_the_tools_its_client_ran():
    assert called_tools({"messages": RESULTS}) == {"Read": 2, "mcp__github__get_issue": 1}  # the swarm's tell of theirs
    run = [
        {"role": "system", "content": "You are an agent."},
        {"role": "user", "content": "Fix a.py"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            {"id": "c2", "type": "function", "function": {"name": "knowledge_search", "arguments": "{}"}},
            {"id": "c3", "type": "function", "function": {"name": "mcp_f9-ai_knowledge_read", "arguments": "{}"}},
        ]},
        *({"role": "tool", "tool_call_id": f"c{n}", "content": "x"} for n in range(1, 4)),
    ]  # fmt: skip  # f9-ai run's, in OpenAI's API, its tools by their own names; and VS Code's of the swarm's server
    assert called_tools({"messages": run}) == {"read_file": 1, "knowledge_search": 1}
    assert called_tools({"messages": run[:4]}) == {"read_file": 1}  # the results it brought alone
    partly = [*RESULTS[:2], {"role": "user", "content": [RESULTS[2]["content"][0]]}]
    assert called_tools({"messages": partly}) == {"Read": 1}
    assert called_tools({"messages": run[:-3]}) == {}  # the answer last: no result yet
    assert called_tools({"messages": [*run, {"role": "assistant", "content": "Done."}]}) == {}
    assert called_tools({"messages": [{"role": "user", "content": "Hi"}]}) == {}  # a session's first
    assert called_tools({"messages": [{"role": "tool", "tool_call_id": "c1", "content": "x"}]}) == {}  # of no answer
    assert called_tools({"messages": "nonsense"}) == {} and called_tools({}) == {}


def test_the_endpoint_finds_why_an_answer_ended_as_it_passes():
    called = [  # llama.cpp's: why it ended in a chunk of its own, after chunks that say not yet
        {"choices": [{"finish_reason": None, "index": 0, "delta": {"content": 'Read "a": {"stop_reason":"end"}'}}]},
        {"choices": [{"finish_reason": None, "index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c1"}]}}]},
        {"choices": [{"finish_reason": "tool_calls", "index": 0, "delta": {}}]},
        {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 7}},
    ]
    body = "".join(f"data: {json.dumps(chunk, separators=(',', ':'))}\n\n" for chunk in called).encode()
    stream = endpoint_module.Metered()
    assert b"".join(stream.watch(iter([body[:70], body[70:], b"data: [DONE]\n\n"]), "text/event-stream")) == (
        body + b"data: [DONE]\n\n"
    )
    assert stream.stop() == "tool_use" and len(stream.found) == 2  # the line that says it and the usage: no other
    unended = body[: body.index(b'\n\ndata: {"choices":[]')]  # no usage asked for, nor an end after its last line
    last = endpoint_module.Metered()
    assert b"".join(last.watch(iter([unended]), "text/event-stream")) == unended and last.stop() == "tool_use"
    ended = [
        ("message_start", {"message": {"stop_reason": None, "usage": {"input_tokens": 10, "output_tokens": 0}}}),
        ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": '"stop_reason":"tool_use"'}}),
        ("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 5}}),
        ("message_stop", {}),
    ]
    body = b"".join(translate.event(kind, data) for kind, data in ended)
    stream = endpoint_module.Metered()
    assert b"".join(stream.watch(iter([body]), "text/event-stream")) == body
    assert stream.stop() == "end_turn" and stream.usage() == {"input_tokens": 10, "output_tokens": 5}
    cut = endpoint_module.Metered()
    assert b"".join(cut.watch(iter([body[:200]]), "text/event-stream")) and cut.stop() == ""  # cut off: it does not say
    for answer, stop in (
        (
            {"content": [{"type": "tool_use", "id": "t", "name": "read", "input": {}}], "stop_reason": "tool_use"},
            "tool_use",
        ),
        ({"choices": [{"message": {"content": "Hi"}, "finish_reason": "length"}]}, "max_tokens"),
        ({"choices": [{"message": {"content": "Hi"}, "finish_reason": "stop"}]}, "end_turn"),
    ):
        whole = endpoint_module.Metered()
        data = json.dumps(answer).encode()
        assert b"".join(whole.watch(iter([data]), "application/json")) == data and whole.stop() == stop


def test_the_endpoint_finds_what_an_answer_used_as_it_passes():
    stream = endpoint_module.Metered()
    chunks = [
        b'data: {"choices": [{"delta": {"content": "Hi"}}]}\n\nda',
        b'ta: {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 7,',
        b' "prompt_tokens_details": {"cached_tokens": 100}}}\n\ndata: [DONE]\n\n',
    ]
    assert b"".join(stream.watch(iter(chunks), "text/event-stream")) == b"".join(chunks)  # passed on as it came
    assert stream.usage() == {"input_tokens": 20, "cache_read_input_tokens": 100, "output_tokens": 7}  # as Anthropic's
    whole = endpoint_module.Metered()
    body = json.dumps({"content": [], "usage": {"input_tokens": 5, "output_tokens": 2}}).encode()
    assert b"".join(whole.watch(iter([body[:10], body[10:]]), "application/json")) == body
    assert whole.usage() == {"input_tokens": 5, "output_tokens": 2}
    said = ("claude-cli/2.1.322 (external, cli)", "GitHubCopilotChat/0.31.0", "Visual Studio Code", "f9-ai",
            "VS Code", "Claude Code", "curl/8.5.0", "")  # fmt: skip
    assert [client_name(name) for name in said] == [
        "Claude Code", "VS Code", "VS Code", "f9-ai run", "VS Code", "Claude Code", "curl", "other"
    ]  # fmt: skip  # named once, and the same when named again
    run = Run.new("x", "none", Path("."), "")
    run.earlier = [{"role": "assistant", "tool_calls": [{"function": {"name": "read"}}]}]  # before a compaction
    run.messages.append(
        {"role": "assistant", "tool_calls": [{"function": {"name": "read"}}, {"function": {"name": "bash"}}]}
    )
    assert run.tool_counts() == {"read": 2, "bash": 1}


def test_your_mcp_server_tells_the_daemon_of_its_session():
    told: list[dict[str, Any]] = []

    class Daemon:  # the daemon's API, as you
        def post(self, path: str, data: dict[str, Any], timeout: float = 60.0) -> Any:
            told.append({**data, "path": path})
            return {"taken": True}

    class Tools:
        upfront: tuple[str, ...] = ()

        def schemas(self) -> list[dict[str, Any]]:
            return []

        def call(self, name: str, arguments: str) -> str:
            return "ok"

        def instructions(self) -> str:
            return ""

    server = BoardServer(Tools())
    server.session = Session(Daemon())  # as `f9-ai mcp` has it
    asked = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "claude-code"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "knowledge_search", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "knowledge_search", "arguments": {}}},
    ]
    server.serve(io.StringIO("".join(json.dumps(message) + "\n" for message in asked)), io.StringIO())
    assert [message["event"] for message in told] == ["open", "close"] and {message["path"] for message in told} == {
        "/api/mcp"
    }
    assert {message["client"] for message in told} == {"claude-code"} and len(
        {message["session"] for message in told}
    ) == 1
    counted: dict[str, int] = {}
    for message in told:
        for name, count in message["tools"].items():
            counted[name] = counted.get(name, 0) + count
    assert counted == {"knowledge_search": 2}  # every call, told once
    quiet = BoardServer(Tools())  # the server of an agent's own tools tells nothing: its heartbeats do
    quiet.serve(io.StringIO(json.dumps(asked[1]) + "\n"), io.StringIO())
    assert len(told) == 2


def test_the_chat_needs_you_logged_in_and_the_mcp_server_answers_with_how(config, tmp_path, monkeypatch, capsys):
    args = SimpleNamespace(model="m", small_model=None, workdir=str(tmp_path), claude_args=[])
    with pytest.raises(ValueError, match="Log in first, with `f9-ai login`"):
        chat_module.chat(args, config, tmp_path / "config.yaml")
    asked = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "claude-code"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "knowledge_search", "arguments": {"query": "charm"}}},
    ]  # fmt: skip
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("".join(json.dumps(line) + "\n" for line in asked)))
    monkeypatch.setattr(cli, "atlas_tools", lambda config: None)
    assert cli.main(["mcp", "--config", str(tmp_path / "config.yaml")]) == 0  # it answers Claude Code, not logged in
    sent = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert sent[0]["id"] == 1 and sent[1]["result"]["isError"]
    assert "You are not logged in to F9 AI: log in with `f9-ai login`" in sent[1]["result"]["content"][0]["text"]


def test_chat_runs_claude_codes_terminal_on_a_model_of_the_swarm(config, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "claude").write_text("#!/bin/sh\n")
    (bin_dir / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "yours")
    monkeypatch.delenv("CLAUDE_CODE_MAX_OUTPUT_TOKENS", raising=False)  # as you may have set it for Claude
    models = config.models
    with pytest.raises(ValueError, match="Your runner serves F9 AI's models to the chat"):
        chat_module.chat_command(config, tmp_path / "config.yaml", models["m"], models["m"], tmp_path, [])
    path = endpoint_module.endpoint_file(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"port": 18095, "key": "k", "pid": os.getpid()}))
    argv, env = chat_module.chat_command(
        config, tmp_path / "config.yaml", models["glm"], models["small"], tmp_path, ["--", "--resume"]
    )
    assert argv[0] == str(bin_dir / "claude") and argv[-1] == "--resume" and "--" not in argv
    assert argv[1:3] == ["--disallowedTools", "WebSearch"] and argv[3].startswith("--")  # no model here searches so
    assert "CLAUDE_CODE_MAX_OUTPUT_TOKENS" not in env  # a CERN model's window is large: Claude Code as it is
    local, room = chat_module.chat_command(
        config, tmp_path / "config.yaml", models["m"], models["m"], tmp_path, [], 81920
    )
    assert room["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "81920" and room["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "16384"
    assert local[local.index("--disallowedTools") + 1 : local.index("--mcp-config")] == [
        "WebSearch",
        *chat_module.NOT_LOCAL,
    ]
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18095" and env["ANTHROPIC_AUTH_TOKEN"] == "k"  # noqa: S105  a test's key
    assert (env["ANTHROPIC_MODEL"], env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], env["CLAUDE_CODE_SUBAGENT_MODEL"]) == (
        "glm", "small", "glm"
    )  # fmt: skip
    assert "ANTHROPIC_API_KEY" not in env  # your own Claude's key would win over the endpoint
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "8192"  # it compacts in time: the window of the model is its own
    assert env["API_TIMEOUT_MS"] == "3600000"  # it waits for a model to load, rather than ask again meanwhile
    picked = json.loads(argv[argv.index("--settings") + 1])["modelPicker"]  # its /model: F9 AI's models alone,
    assert picked["replaceBuiltInOptions"] is True and [row["model"] for row in picked["options"]] == [
        "m",
        "small",
        "glm",
    ]
    assert "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY" not in env  # whose discovery keeps none without claude in it
    assert (
        picked["options"][2]["description"]
        == "Free, on the CERN AI Gateway, which gets what you write; no effort levels"
    )
    thinking = json.loads(chat_module.picker([dataclasses.replace(models["m"], effort="medium")]))
    assert thinking["modelPicker"]["options"][0]["description"] == "Free, on F9 AI's GPU pcs; efforts low, medium, high"
    only, _ = chat_module.chat_command(
        config, tmp_path / "config.yaml", models["glm"], models["glm"], tmp_path, [], None, [models["glm"]]
    )
    assert [row["model"] for row in json.loads(only[only.index("--settings") + 1])["modelPicker"]["options"]] == ["glm"]
    assert env["ENABLE_TOOL_SEARCH"] == "false"  # F9 AI's tools at once: no model here loads them later
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"  # no claude.ai connectors without the claude.ai login
    assert chat_module.window(models["m"]) is None  # a local model whose args set no context
    servers = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text())["mcpServers"]
    assert servers["f9-ai"]["args"][:3] == ["-m", "f9_ai.cli.main", "mcp"]  # F9 AI's tools in the chat
    assert "on glm, a model of F9 AI" in argv[argv.index("--append-system-prompt") + 1]
    claude, env = chat_module.chat_command(
        config, tmp_path / "config.yaml", models["claude"], models["claude"], tmp_path, []
    )
    assert claude[-2:] == ["--model", "claude-test"] and "ANTHROPIC_BASE_URL" not in env  # your own Claude login
    assert "--settings" not in claude  # with Claude's own /model
    assert "ENABLE_CLAUDEAI_MCP_SERVERS" not in env  # with your claude.ai connectors
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-login"))
    with pytest.raises(ValueError, match="Claude in the chat runs on your own Claude Code login"):
        chat_module.chat_command(config, tmp_path / "config.yaml", models["claude"], models["claude"], tmp_path, [])
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert chat_module.pick(config) == "m"  # the default, as the list offers it first
    monkeypatch.setattr("builtins.input", lambda prompt: "3")
    assert chat_module.pick(config) == "glm"
    monkeypatch.setattr("builtins.input", lambda prompt: "9")
    with pytest.raises(ValueError, match="Pick a number from 1 to 4"):
        chat_module.pick(config)


def test_the_models_say_which_efforts_each_takes(config):
    local = dataclasses.replace(config.models["m"], effort="medium")
    assert resources_module.efforts_text(local) == "efforts low, medium, high, medium by default"
    assert resources_module.efforts_text(config.models["m"]) == "no effort levels"  # its template reads none
    cern = dataclasses.replace(config.models["glm"], efforts=["none", "low", "high"], effort="low")
    assert resources_module.efforts_text(cern) == "efforts none, low, high, low by default"


def test_chat_offers_only_the_models_the_masters_agent_budget_turns_on(config, tmp_path, monkeypatch):
    names = [model.name for model in chat_module.offered(config)]
    assert names == ["m", "small", "glm", "claude"]  # the budget unknown: all of them
    budget = {"small": 0, "glm": 2}  # a local model left out runs as its servers allow; Claude and CERN need agents
    assert [model.name for model in chat_module.offered(config, budget)] == ["m", "glm"]
    monkeypatch.setattr("builtins.input", lambda prompt: "2")
    assert chat_module.pick(config, budget) == "glm"
    with pytest.raises(ValueError, match="turns every model off"):
        chat_module.pick(config, {"m": 0, "small": 0})

    class Daemon:
        def get(self, path):
            assert path == "/api/pledge"
            return {"budget": budget}

    assert chat_module.budget_of(Daemon()) == budget
    monkeypatch.setattr(chat_module, "user_client", lambda config: Daemon())
    args = SimpleNamespace(model="claude", small_model=None, workdir=str(tmp_path), claude_args=[], window=None)
    with pytest.raises(ValueError, match="The masters' agent budget turns claude off: pick one of m, glm"):
        chat_module.chat(args, config, tmp_path / "config.yaml")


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
    assert chat_module.window(found["pair"], largest=True) == 8192  # what a free GPU starts it with
    assert chat_module.window(found["shared"]) == 16384  # slots that share their memory: the whole of it

    class Daemon:  # the GPU pcs, as the runners last saw them
        def __init__(self, servers: list[dict[str, Any]]) -> None:
            self.servers = servers

        def get(self, path: str, **params: Any) -> Any:
            assert path == "/api/compute"
            return [{"name": "pc04", "servers": self.servers}]

    running = [{"name": "pair", "healthy": True, "slots": [{"n_ctx": 6144}, {"n_ctx": 6144}]},
               {"name": "pair", "healthy": False, "slots": []}, {"name": "shared", "healthy": True, "slots": [{"n_ctx": 99}]}]  # fmt: skip
    assert chat_module.served(found["pair"], Daemon(running)) == (6144, "of its servers that run now")
    assert chat_module.served(found["pair"], Daemon([])) == (8192, "of a free GPU")  # none runs: a free GPU's
    assert chat_module.served(found["pair"], None) == (8192, "of a free GPU")


def test_the_endpoint_command_gives_the_swarms_models_to_vs_codes_own_chat(config, tmp_path, capsys):
    path = endpoint_module.endpoint_file(config)
    args = ["endpoint", "--config", str(tmp_path / "config.yaml")]
    assert cli.main(args) == 1  # no runner serves one
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"port": 18095, "key": "the-key", "pid": os.getpid()}))
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "Your endpoint: http://127.0.0.1:18095" in out and "Custom Endpoint" in out and "Remote-SSH" in out
    assert "an API key: any word, such as f9, as the endpoint knows you by your user here" in out
    assert "f9-ai endpoint --tools" in out and "MCP: Open Remote User Configuration" in out  # and F9 AI's tools
    tools = tmp_path / "copilot" / "mcp-config.json"  # Copilot's, which VS Code's chat connected here reads
    tools.parent.mkdir()
    pasted = {"type": "stdio", "command": "f9-ai", "args": ["mcp"]}  # VS Code's format, which Copilot ignores
    tools.write_text(json.dumps({"servers": {"f9-ai": pasted}, "mcpServers": {"github": {"type": "http"}}}))
    assert cli.main([*args, "--tools", str(tools)]) == 0 and "MCP: List Servers shows f9-ai" in capsys.readouterr().out
    written = json.loads(tools.read_text())
    assert "servers" not in written and written["mcpServers"]["github"] == {"type": "http"}  # the others kept
    server = written["mcpServers"]["f9-ai"]
    assert (server["type"], server["args"][-1], server["tools"]) == ("local", "mcp", ["*"])  # f9-ai mcp, all tools
    tools.write_text("[]")
    assert cli.main([*args, "--tools", str(tools)]) == 1 and "add the server by hand" in capsys.readouterr().err
    assert "the-key" not in out  # unless asked
    assert (
        cli.main([*args, "--show-key"]) == 0
        and "Your key, for a program of another user: the-key" in capsys.readouterr().out
    )
    assert cli.main([*args, "--json"]) == 0
    provider = json.loads(capsys.readouterr().out)
    assert {key: provider[key] for key in ("name", "vendor", "apiKey", "apiType")} == {
        "name": "F9 AI",
        "vendor": "customendpoint",
        "apiKey": "f9",
        "apiType": "chat-completions",
    }  # fmt: skip: your key stays in your private folder
    models = {model["id"]: model for model in provider["models"]}
    assert list(models) == ["m", "small", "glm"]  # its local and CERN models, never Claude
    assert models["glm"] == {
        "id": "glm", "name": "glm (F9, CERN)", "url": "http://127.0.0.1:18095/v1/chat/completions", "toolCalling": True,
        "vision": False, "maxInputTokens": 6144, "maxOutputTokens": 2048,
    }  # fmt: skip
    user = tmp_path / "Code" / "User"  # VS Code's, on the machine it runs on
    user.mkdir(parents=True)
    (user / "chatLanguageModels.json").write_text(json.dumps([{"name": "Mistral"}, {"name": "F9 AI", "old": 1}]))
    assert cli.main([*args, "--vscode", str(user)]) == 0
    assert "F9 AI's models are in VS Code's chat now" in capsys.readouterr().out
    written = user / "chatLanguageModels.json"
    assert json.loads(written.read_text()) == [{"name": "Mistral"}, provider]  # the others kept, the old one replaced
    assert stat.S_IMODE(written.stat().st_mode) == 0o600  # it holds your key
    assert cli.main([*args, "--vscode", str(tmp_path / "laptop" / "chatLanguageModels.json")]) == 1
    assert "VS Code keeps its settings on the machine it runs on" in capsys.readouterr().err
    (tmp_path / "Code2").mkdir()  # VS Code's folder, with no User folder: it runs elsewhere
    assert cli.main([*args, "--vscode", str(tmp_path / "Code2" / "User")]) == 1
    assert "No folder" in capsys.readouterr().err and list((tmp_path / "Code2").iterdir()) == []  # nothing written
    (user / "chatLanguageModels.json").write_text("// a comment\n[]")
    assert (
        cli.main([*args, "--vscode", str(user)]) == 1 and "add what `--json` prints by hand" in capsys.readouterr().err
    )


def fake_opencode(script: Path, version: str, folder: Path) -> None:
    """Write an opencode at `script` that says it is `version` and keeps its config in `folder`."""
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(f'#!/bin/sh\nif [ "$1" = --version ]; then echo {version}; else echo {folder}; fi\n')
    script.chmod(0o755)


def test_the_endpoint_command_adds_the_models_and_tools_to_opencode_2_alone(config_file, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CERN_API_KEY", "cern-key")
    models = {
        **BASE["models"],
        "m": {**BASE["models"]["m"], "efforts": ["off", "low", "high"], "effort": "high"},  # thinks not at all at off
        "glm": {**GLM, "efforts": ["low", "max"]},
    }
    cern = {"url": "http://127.0.0.1:9/v1", "private_dir": str(tmp_path / "private"), "proxy": ""}
    path = config_file(models=models, cern=cern, daemon={"endpoint_port": 18095}, agent={"models": ["m"]})
    found = endpoint_module.endpoint_file(load_config(path))
    found.parent.mkdir(parents=True, exist_ok=True)
    found.write_text(json.dumps({"port": 18095, "key": "the-key", "pid": os.getpid()}))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))  # never the machine's own opencode, nor its config
    installed = tmp_path / "home" / ".opencode" / "bin" / "opencode"  # where its installer puts it, off PATH
    monkeypatch.setattr(chat_module, "OPENCODE_BIN", installed)
    folder = tmp_path / "home" / ".config" / "opencode"
    args = ["endpoint", "--config", str(path), "--opencode"]
    assert cli.main(args) == 1 and "opencode does not run here" in capsys.readouterr().err
    for old in ("1.0.150", "opencode v1.0.150", "0.15.8"):  # bare, or as opencode 2 says its own
        fake_opencode(installed, old, folder)
        assert cli.main(args) == 1 and f"opencode, {old}, is opencode 1" in capsys.readouterr().err
    for new in ("2.6.4", "opencode v2.10.1", "0.0.0-beta-17236", "opencode v12.0.0"):
        assert not chat_module.OPENCODE_1.search(new)
    fake_opencode(tmp_path / "bin" / "opencode", "opencode v2.6.4", folder)  # on PATH, found first
    assert cli.main(args) == 1 and "start opencode once" in capsys.readouterr().err
    assert not (tmp_path / "home" / ".config").exists()  # nothing written
    folder.mkdir(parents=True)
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "in opencode's config now" in out and "such as f9/m" in out and "plain JSON" not in out
    written = folder / "opencode.jsonc"
    assert stat.S_IMODE(written.stat().st_mode) == 0o600 and "the-key" not in written.read_text()
    data = json.loads(written.read_text())
    assert data["$schema"] == "https://opencode.ai/config.json"
    provider = data["providers"]["f9"]
    assert provider["package"] == "@opencode/ai/providers/openai-compatible"
    assert provider["settings"] == {  # any key: it knows you
        "baseURL": "http://127.0.0.1:18095/v1",
        "apiKey": "f9",
        "headerTimeout": 3_600_000,  # past a model's load, after which opencode would ask again
    }
    assert provider["compatibility"] == {"reasoningField": "reasoning_content", "maxTokensField": "max_tokens"}
    assert list(provider["models"]) == ["m", "small", "glm"]  # its local and CERN models, never Claude
    m = provider["models"]["m"]
    assert m["name"] == "m (F9, local)" and m["capabilities"]["tools"] is True
    assert m["capabilities"]["reasoning"] == {"supported": True, "effort": ["low", "high"]}
    assert m["variants"] == [{"id": "none", "settings": {"reasoningEffort": "none"}}]  # thinking off
    small = provider["models"]["small"]
    assert small["capabilities"]["reasoning"] == {"supported": True} and "variants" not in small  # no default
    glm = provider["models"]["glm"]
    assert glm["capabilities"]["reasoning"] == {"supported": True, "effort": ["low", "max"]} and "variants" not in glm
    assert (glm["name"], glm["limit"]) == ("glm (F9, CERN)", {"context": 8192, "output": 2048})
    server = data["mcp"]["servers"]["f9-ai"]
    assert server["type"] == "local" and server["command"][-1] == "mcp"  # f9-ai mcp


def test_the_endpoint_command_keeps_the_rest_of_opencodes_config(config, tmp_path, monkeypatch, capsys):
    found = endpoint_module.endpoint_file(config)
    found.parent.mkdir(parents=True, exist_ok=True)
    found.write_text(json.dumps({"port": 18095, "key": "the-key", "pid": os.getpid()}))
    folder = tmp_path / "opencode"
    folder.mkdir()
    fake_opencode(tmp_path / "bin" / "opencode", "2.6.4", folder)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(chat_module, "OPENCODE_BIN", tmp_path / "none")
    args = ["endpoint", "--config", str(tmp_path / "config.yaml"), "--opencode"]
    dotfiles = tmp_path / "dotfiles" / "opencode.jsonc"  # elsewhere, linked in, as a dotfile manager does
    dotfiles.parent.mkdir()
    own = (
        '{\r\n  "$schema": "https://opencode.ai/config.json", // its schema\r\n  "model": "acme/coder",\r\n'
        '  /* a "provider", of mine */\r\n'
        '  "providers": {"acme": {"settings": {"baseURL": "http://a.example/v1",},}, "f9": {"old": 1},},\r\n'
        '  "mcp": {"playwright": {"type": "local", "command": ["npx", "@playwright/mcp"]}},\r\n}\r\n'
    )
    dotfiles.write_text(own)
    (folder / "opencode.jsonc").symlink_to(dotfiles)
    assert cli.main(args) == 0
    assert f"with its comments, it is in {folder / 'opencode.jsonc.bak'}" in capsys.readouterr().out
    assert (folder / "opencode.jsonc").is_symlink() and (folder / "opencode.jsonc.bak").read_bytes() == own.encode()
    data = json.loads(dotfiles.read_text())  # written through the link
    assert data["model"] == "acme/coder"
    assert data["providers"]["acme"] == {"settings": {"baseURL": "http://a.example/v1"}}  # its trailing commas gone
    assert data["providers"]["f9"]["settings"]["baseURL"] == "http://127.0.0.1:18095/v1"  # the old one replaced
    assert data["mcp"]["playwright"]["command"] == ["npx", "@playwright/mcp"]  # opencode 1's shape, kept beside
    assert list(data["mcp"]["servers"]) == ["f9-ai"]
    before = dotfiles.read_text()
    assert cli.main(args) == 0 and "plain JSON" not in capsys.readouterr().out  # it is: nothing to keep this time
    assert dotfiles.read_text() == before and (folder / "opencode.jsonc.bak").read_bytes() == own.encode()
    (folder / "opencode.jsonc").unlink()
    (folder / "opencode.json").write_text('{"model": "acme/coder"}')  # its config in opencode.json: kept there
    assert cli.main(args) == 0 and not (folder / "opencode.jsonc").exists()
    assert json.loads((folder / "opencode.json").read_text())["providers"]["f9"]["name"] == "F9 AI"
    (folder / "opencode.json").unlink()
    (folder / "opencode.jsonc").symlink_to(tmp_path / "gone.jsonc")
    assert cli.main(args) == 1 and "which is not there" in capsys.readouterr().err
    assert not (tmp_path / "gone.jsonc").exists()  # nothing made at the end of a broken link
    (folder / "opencode.jsonc").unlink()
    for broken in ("[]", '{"model": ', '{"providers": []}', '{"mcp": {"servers": 1}}'):
        (folder / "opencode.jsonc").write_text(broken)
        assert cli.main(args) == 1 and "fix" in capsys.readouterr().err
        assert (folder / "opencode.jsonc").read_text() == broken  # left as it was


def test_the_endpoint_command_asks_which_models_get_a_general_subagent_of_opencode(
    config_file, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("CERN_API_KEY", "cern-key")
    cern = {"url": "http://127.0.0.1:9/v1", "private_dir": str(tmp_path / "private"), "proxy": ""}
    path = config_file(models={**BASE["models"], "glm": GLM}, cern=cern, daemon={"endpoint_port": 18095})
    found = endpoint_module.endpoint_file(load_config(path))
    found.parent.mkdir(parents=True, exist_ok=True)
    found.write_text(json.dumps({"port": 18095, "key": "the-key", "pid": os.getpid()}))
    folder = tmp_path / "opencode"
    (folder / "agents").mkdir(parents=True)
    (folder / "agents" / "reviewer.md").write_text("---\nmode: subagent\n---\nReview.\n")  # your own: kept
    fake_opencode(tmp_path / "bin" / "opencode", "2.6.4", folder)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(chat_module, "OPENCODE_BIN", tmp_path / "none")
    answers: list[str] = []
    asked: list[str] = []

    def answer(question: str) -> str:
        asked.append(question)
        if not answers:
            raise EOFError
        return answers.pop(0)

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(chat_module.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    args = ["endpoint", "--config", str(path), "--opencode"]
    agents = folder / "agents" / "f9-ai"

    def run(reply: str) -> list[str]:
        answers.append(reply)
        assert cli.main(args) == 0
        return sorted(file.name for file in agents.glob("*.md"))

    assert run("1 3") == ["glm.md", "m.md"]
    out = capsys.readouterr().out
    assert "  1. m: local" in out and "  3. glm: CERN AI Gateway" in out and "Subagents on them" in out
    assert asked[-1].endswith("[none]: ") and "f9-m, f9-glm" in out
    head = (agents / "m.md").read_text().split("---")[1]
    m = yaml.safe_load(head)
    assert (m["name"], m["mode"], m["model"]) == ("f9-m", "subagent", "f9/m")
    assert m["permissions"] == [{"action": "question", "resource": "*", "effect": "deny"}]  # as opencode's general
    assert "General-purpose agent on m, a local model of F9 AI" in m["description"]
    assert "goes to CERN" in yaml.safe_load((agents / "glm.md").read_text().split("---")[1])["description"]
    assert (agents / "m.md").read_text().endswith("---\n")  # no prompt of its own: opencode's
    assert run("") == ["glm.md", "m.md"] and asked[-1].endswith("[1 3]: ")  # Enter keeps them
    assert run("2,2") == ["small.md"]  # the others go
    assert (folder / "agents" / "reviewer.md").is_file()
    (folder / "opencode.jsonc").write_text('{"model": "acme/coder"}')
    answers.append("4")
    assert cli.main(args) == 1 and "Pick numbers from 1 to 3, all or none, not '4'" in capsys.readouterr().err
    assert (folder / "opencode.jsonc").read_text() == '{"model": "acme/coder"}'  # asked first: nothing written
    assert sorted(file.name for file in agents.glob("*.md")) == ["small.md"]
    assert run("all") == ["glm.md", "m.md", "small.md"]
    assert run("none") == [] and "No subagents on them" in capsys.readouterr().out
    run("1")
    assert cli.main(args) == 0 and sorted(file.name for file in agents.glob("*.md")) == ["m.md"]  # Ctrl-D keeps them
    monkeypatch.setattr(chat_module.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    asked.clear()
    assert cli.main(args) == 0 and not asked and [file.name for file in agents.glob("*.md")] == ["m.md"]


def test_jsonc_loses_its_comments_and_trailing_commas_but_no_string():
    text = '{"a": "//no comment", "b": "x\\"/*y*/", /* c */ "d": [1, 2,], // e\n "f": {"g": ",}",},}'
    found = {"a": "//no comment", "b": 'x"/*y*/', "d": [1, 2], "f": {"g": ",}"}}
    assert json.loads(chat_module.uncommented(text)) == found
    assert chat_module.uncommented('{"a": 1}') == '{"a": 1}'  # JSON as it is


def test_the_daemon_leases_slots_and_runs_your_subagents_through_its_api(swarm, runner, monkeypatch, tmp_path):  # noqa: F811
    daemon, config, url = swarm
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
    assert daemon.knowledge_caller(secret) == (f"subagent {agent['id']} of {ME}", "", {"arxiv_search"})  # keeps none
    own = {"Authorization": f"Bearer {secret}"}  # the subagent's, not yours
    assert httpx.post(f"{url}/api/subagents/report", json={"status": "done", "final": "Read."}, headers=own).json() == {
        "taken": True
    }
    assert httpx.get(f"{url}/api/subagents", headers=you).json()[0]["result"]["final"] == "Read."
    nope = {"Authorization": "Bearer nope"}
    assert httpx.post(f"{url}/api/subagents/report", json={}, headers=nope).status_code == 403
    config.daemon.subagents = str(tmp_path / "subagents")
    copy = tmp_path / "subagents" / "bob" / "0000000000aa"
    (copy / "repo").mkdir(parents=True)
    bobs = {"task": "Fix a.py", "model": "claude", "mode": "write", "workdir": "/data0/bob/proj", "copy": str(copy)}
    assert daemon.subagents.start("bob", bobs)["runner"] == ME  # bob's agent, on your pledge of Claude
    wait_for(lambda: any(found.env.get("F9_AI_SANDBOX") == str(copy) for found in FakeProcess.started))


def test_an_agent_never_lands_on_a_model_the_pool_cannot_run(swarm, runner):  # noqa: F811
    daemon, _, _ = swarm
    for found in daemon.pool.runners.values():
        found.ready[LOCAL] = None  # your runner reaches the GPU pcs
    daemon.pool.set_budget({"claude": 2, "m": 0})  # the masters keep agents off m
    with pytest.raises(BoardError) as refused:
        daemon.subagents.start(ME, {"task": "Read.", "model": "m", "mode": "none"})  # it would wait for good
    said = str(refused.value)
    assert (
        said == "No agent runs on m: the masters' budget gives it no agent. Pick one the pool runs now: small, claude."
    )
    assert daemon.subagents.start(ME, {"task": "Read.", "mode": "none"})["model"] == "small"  # none named: one it runs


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
    assert "Log in first, with `f9-ai login`" in capsys.readouterr().err  # every use of the models is shared
    monkeypatch.setattr(cli, "user_client", lambda config: object())  # logged in
    with pytest.raises(SystemExit):
        cli.main(run)
    assert "start it with `f9-ai runner start`" in capsys.readouterr().err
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
    finally:
        endpoint.shutdown()


def test_a_run_on_claude_without_your_login_runs_whole_on_a_pledge_and_brings_its_changes(
    config, tmp_path, monkeypatch, capsys
):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("x = 1\n")
    started: list[dict[str, Any]] = []

    class Daemon:  # the daemon, as you: the agent runs on bob's runner and Claude login
        def __init__(self) -> None:
            self.agent: dict[str, Any] = {}
            self.meanwhile = ""  # what you write in a.py while the agent works

        def post(self, path: str, data: dict[str, Any]) -> Any:
            assert path == "/api/subagents"
            started.append(data)
            copy = Path(data["copy"])
            (copy / "repo" / "a.py").write_text(f"x = {len(started) + 1}\n")  # the agent's change
            if self.meanwhile:
                (proj / "a.py").write_text(self.meanwhile)
            patch = str(copies.write_changes(copy))
            result = {"id": "r1", "status": "done", "final": "Fixed.", "patch": patch}
            self.agent = {**data, "id": f"a{len(started)}", "status": "done", "runner": "bob", "result": result}
            return {**self.agent, "status": "waiting", "result": {}}

        def get(self, path: str, **params: Any) -> Any:
            return [self.agent]

    daemon = Daemon()
    monkeypatch.setattr(cli, "user_client", lambda config: daemon)
    monkeypatch.setattr(cli, "claude_login", lambda command: "Claude Code is not logged in here")
    args = ["run", "--config", str(tmp_path / "config.yaml"), "--model", "claude", "-m", "write", "-C", str(proj)]
    assert cli.main([*args, "Fix a.py"]) == 0
    out, err = capsys.readouterr()
    assert out == "Fixed.\n" and (proj / "a.py").read_text() == "x = 2\n"  # its changes, applied
    assert f"Its changes are applied in {proj}: a.py" in err
    assert (started[0]["model"], started[0]["mode"], started[0]["workdir"]) == ("claude", "write", str(proj))
    daemon.meanwhile = "x = 9\n"
    assert cli.main([*args, "Fix a.py again"]) == 0
    patch = config.state_dir / "subagents" / "a2.patch"
    assert f"they are in {patch}" in capsys.readouterr().err and (proj / "a.py").read_text() == "x = 9\n"  # yours kept


def test_a_session_without_a_cern_key_is_answered_on_a_pledge(swarm, runner, upstream, monkeypatch):  # noqa: F811
    daemon, config, url = swarm
    monkeypatch.setenv("CERN_API_KEY", "pledger-key")  # your runner's key of the gateway
    config.models["glm"] = CernModel("glm", "glm", "glm-x", 8192, 4096)  # of the daemon and of your runner
    config.cern.url, config.cern.proxy = f"{upstream.root}/v1", ""
    [mine] = daemon.pool.runners.values()
    mine.cern = True  # your pledge of your CERN models
    daemon.pool.set_budget({**daemon.pool.budget, "glm": 2})
    carol = daemon.pool.hello("carol", "pc9", {"glm": "no key"}, None)
    theirs = {"Authorization": f"Bearer {carol.token}"}
    assert httpx.post(f"{url}/runner/route", json={"model": "m"}, headers=theirs).status_code == 400  # leased slots
    refused = httpx.post(f"{url}/runner/route", json={"model": "claude"}, headers=theirs)
    assert refused.status_code == 400 and "Claude runs whole on a runner" in refused.text
    routed = httpx.post(f"{url}/runner/route", json={"model": "glm"}, headers=theirs).json()
    assert routed["runner"] == ME and routed["lease"].startswith("lease-")
    body = {"model": "glm", "stream": True, "max_tokens": 100, "messages": [{"role": "user", "content": "Hi"}]}
    request = {"lease": routed["lease"], "model": "glm", "path": "/v1/messages", "body": body}
    relayed = httpx.post(f"{url}/runner/relay", json=request, headers=theirs, timeout=30)
    assert relayed.status_code == 200 and relayed.headers["content-type"] == "text/event-stream"
    assert "event: message_start" in relayed.text and "event: message_stop" in relayed.text  # all of it, in order
    path, sent = upstream.seen[-1]
    assert path == "/v1/chat/completions" and sent["auth"] == "Bearer pledger-key" and sent["model"] == "glm-x"
    wait_for(lambda: any(found["forum"] == "~carol" for found in daemon.board.costs()["by_forum"]))
    assert not any(process.lease for process in daemon.pool.processes.values())  # the lease is over
    again = httpx.post(f"{url}/runner/relay", json=request, headers=theirs)
    assert again.status_code == 400 and "ask for a route again" in again.text
    hers = Runner(config, DaemonLink(config.daemon, [], config.state_dir, base=url), "")  # carol's runner
    hers.runner = carol.token
    # An Admin's session on carol's endpoint, which records what it used itself, then her VS Code, which does not.
    for client, metered in (("Claude Code", True), ("VS Code", False)):
        lease = httpx.post(f"{url}/runner/route", json={"model": "glm"}, headers=theirs).json()["lease"]
        with hers.relay(lease, "glm", "/v1/messages", body, client, metered) as (status, _kind, chunks):
            assert status == 200 and b"event: message_stop" in b"".join(chunks)

    def clients() -> list[str]:
        return [row["client"] for row in daemon.board._all("SELECT client FROM usage")]

    wait_for(lambda: "VS Code" in clients())
    assert "Claude Code" not in clients()  # the books take the Admin's once, from its session


def test_a_claude_subagent_on_another_users_runner_is_sandboxed(config_file, tmp_path, monkeypatch):
    path = config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""})
    seen: list[Any] = []

    caps: list[float] = []

    class Session:  # Claude Code, on the runner's Claude login
        def __init__(self, settings: Any, model: Any, effort: Any, options: Any, before_turn: Any = None) -> None:
            seen.append(options)
            caps.append(settings.run_usd)
            assert before_turn is not None  # it tells the daemon what it used as it goes

        def execute(self, run: Any, store: Any) -> str:
            run.status = "done"
            return "Done."

    monkeypatch.setattr(subagent_module, "ClaudeSession", Session)
    monkeypatch.setenv("F9_AI_CONFIG", str(path))
    monkeypatch.setenv("F9_AI_TOKEN", "agent-token")
    monkeypatch.setenv("F9_AI_API", "http://127.0.0.1:1")
    monkeypatch.setenv("F9_AI_SUBAGENT_TASK", "Fix a.py.")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(subagent_module.HubClient, "post", lambda client, where, data: {"taken": True})
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("x = 1\n")
    copy, _ = copies.make_copy(tmp_path / "subagents", ME, proj)
    assert subagent_module.main(["a1", "claude", "write", str(copy), "-", "."]) == 0
    assert seen[-1].settings is None and seen[-1].sandbox is None  # on its own user's runner: as theirs, unconfined
    server = json.loads(Path(seen[-1].mcp_config).read_text())["mcpServers"]["f9-ai"]
    assert server["args"][0] == "-P"  # F9 AI's own code, whatever its copy holds, such as a change of F9 AI
    assert "mcp__f9-ai__run" in seen[-1].mcp_tools  # without bash: its commands check in run's sandbox
    assert server["env"][RUN_VARIABLE] == str(copy / "repo") and server["env"]["TMPDIR"] == str(tmp_path)
    monkeypatch.setenv("F9_AI_SANDBOX", str(copy))  # the runner of another user sets it: its copy alone
    assert subagent_module.main(["a2", "claude", "write", str(copy), "-", "."]) == 0
    sandbox = json.loads(Path(seen[-1].settings).read_text())["sandbox"]
    assert sandbox["enabled"] and not sandbox["allowUnsandboxedCommands"]
    assert str(copy) in sandbox["filesystem"]["allowWrite"]  # its copy, and no folder of that user's
    assert seen[-1].sandbox == [str(copy), str(tmp_path)]  # the whole session in the sandbox: its copy and scratch
    monkeypatch.setenv(COMPACT_VARIABLE, "1")  # so that what follows is undone with it
    monkeypatch.setenv(LIMITS_VARIABLE, json.dumps({"command_seconds": 900}))
    assert subagent_module.main(["a5", "claude", "full", str(copy), "-", "."]) == 0
    server = json.loads(Path(seen[-1].mcp_config).read_text())["mcpServers"]["f9-ai"]
    assert "mcp__f9-ai__bash" in seen[-1].mcp_tools and "mcp__f9-ai__run" not in seen[-1].mcp_tools
    assert "Run every command with the tool mcp__f9-ai__bash" in seen[-1].instructions
    assert seen[-1].leave == ["Bash"]  # its commands go through ours, which reaches the network and containers
    assert server["env"][BASH_VARIABLE] == "900" and str(copy) in server["env"]["F9_AI_SANDBOX"]
    monkeypatch.delenv("F9_AI_SANDBOX")
    assert os.environ[COMPACT_VARIABLE] == "1"  # Claude Code compacts it where its user has it
    monkeypatch.setenv(LIMITS_VARIABLE, json.dumps({"command_seconds": 900, "compact_tokens": 256000}))
    assert subagent_module.main(["a6", "claude", "full", str(copy), "-", "."]) == 0
    assert os.environ[COMPACT_VARIABLE] == "289000"  # it compacts 33k tokens before the end of its window
    assert "mcp__f9-ai__bash" not in seen[-1].instructions
    assert seen[-1].leave == [] and "mcp__f9-ai__bash" not in seen[-1].mcp_tools  # on its user's own: Claude Code's
    monkeypatch.setenv("F9_AI_SANDBOX", str(copy))
    monkeypatch.delenv(LIMITS_VARIABLE)
    monkeypatch.setenv(EXTRA_VARIABLE, "0.75")  # what the pool gave it to pay on top of the Claude subscription
    assert subagent_module.main(["a3", "claude", "write", str(copy), "-", "."]) == 0
    assert set(caps) == {0.0}  # claude.run_usd, 0: a subagent has no cap of dollars
    assert seen[0].extra_usd is None and seen[-1].extra_usd == 0.75

    class Limited(Session):  # the runner's Claude login met its usage limit
        def execute(self, run: Any, store: Any) -> str:
            run.cost_usd, run.extra_usd = 0.5, 0.25
            raise UsageLimit("The Claude login met its usage limit.", "seven_day", 1800000000.0)

    reports: list[dict[str, Any]] = []
    monkeypatch.setattr(subagent_module, "ClaudeSession", Limited)
    monkeypatch.setattr(
        subagent_module.HubClient, "post", lambda client, where, data: reports.append(data) or {"taken": True}
    )
    assert subagent_module.main(["a4", "claude", "write", str(copy), "-", "."]) == LIMIT_EXIT  # for its runner
    assert (
        reports[-1]["status"] == "error" and "UsageLimit: The Claude login met its usage limit." in reports[-1]["final"]
    )
    assert quota_module.told(tmp_path)["window"] == "seven_day"  # its user hears of it, and the daemon holds the login
    assert (reports[-1]["compactions"], reports[-1]["read_s"], reports[-1]["write_s"]) == (0, 0.0, 0.0)
    assert reports[-1]["extra_usd"] == 0.25  # what it paid on top of the subscription, for the daemon's books


def test_the_chat_says_the_window_it_gives_claude_code(config, tmp_path, monkeypatch, capsys):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "claude").write_text("#!/bin/sh\n")
    (bin_dir / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.chdir(tmp_path)  # the chat moves to its folder: back after the test
    path = endpoint_module.endpoint_file(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"port": 18095, "key": "k", "pid": os.getpid()}))

    class Daemon:  # you, logged in, and the GPU pcs as the runners last saw them
        def get(self, path: str, **params: Any) -> Any:
            return [{"name": "pc04", "servers": [{"name": "m", "healthy": True, "slots": [{"n_ctx": 40960}]}]}]

    monkeypatch.setattr(chat_module, "user_client", lambda config: Daemon())
    started: list[dict[str, str]] = []

    def run(path: str, argv: list[str], env: dict[str, str]) -> None:
        started.append(env)
        raise SystemExit(0)  # in place of Claude Code's terminal

    monkeypatch.setattr(chat_module.os, "execvpe", run)
    args = SimpleNamespace(model="m", small_model=None, workdir=str(tmp_path), claude_args=[], window=None)
    with pytest.raises(SystemExit):
        chat_module.chat(args, config, tmp_path / "config.yaml")
    assert "m: 40,960 tokens a request, of its servers that run now; Claude Code compacts" in capsys.readouterr().err
    assert started[-1]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "40960"
    args.window = 100_000
    with pytest.raises(SystemExit):
        chat_module.chat(args, config, tmp_path / "config.yaml")
    assert "m: 100,000 tokens a request, as you set it" in capsys.readouterr().err
    assert started[-1]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "100000"


def test_the_endpoint_knows_the_user_of_a_connection_on_its_machine():
    table = (
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   0: 0100007F:1F9F 00000000:0000 0A 00000000:00000000 00:00000000 00000000  3448        0 1\n"  # listening
        "   1: 0100007F:1F9F 0100007F:D431 01 00000000:00000000 00:00000000 00000000  3448        0 2\n"  # its side
        "   2: 0100007F:D431 0100007F:1F9F 01 00000000:00000000 00:00000000 00000000  4001        0 3\n"  # the client's
    )
    assert endpoint_module.peer_uid(table, 0xD431, 8095) == 4001  # whoever connected, not the endpoint's user
    assert endpoint_module.peer_uid(table, 0xD432, 8095) is None


def test_no_copy_takes_your_home_folder_in_any_mode(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "proj").mkdir(parents=True)
    (home / "proj" / "a.py").write_text("x = 1\n")
    monkeypatch.setenv("HOME", str(home))
    shared = tmp_path / "subagents"
    for folder in (home, tmp_path):  # your home, or a folder that holds it
        with pytest.raises(copies.CopyError, match="holds your home folder"):
            copies.make_copy(shared, ME, folder)
    copy, _ = copies.make_copy(shared, ME, home / "proj")  # a project in it is fine
    assert (copy / "repo" / "a.py").is_file()
    subprocess.run(["git", "init", "-q", str(home)], check=True)  # such as a repository of your dotfiles
    with pytest.raises(copies.CopyError, match=f"{home / 'proj'} is in the repository at {home}, which holds"):
        copies.make_copy(shared, ME, home / "proj")


def test_vs_codes_workspace_folder_is_the_agents_folder(config, tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("x = 1\n")
    started: list[dict[str, Any]] = []

    class Daemon:  # the daemon's API of your subagents, as you
        def post(self, path: str, data: dict[str, Any]) -> Any:
            started.append(data)
            return {**data, "id": f"a{len(started)}", "status": "waiting"}

        def get(self, path: str, **params: Any) -> Any:
            assert path == "/api/front"  # whether a runner runs the model of an agent that waits: no word
            return {}

    monkeypatch.chdir(proj)  # where the server runs, when the client gives no root
    tools = AssistantTools(config, tmp_path / "config.yaml", Daemon())  # as VS Code starts it: no -C
    server = BoardServer(tools)
    tools.roots = server.roots
    call = {"name": "hire_agent", "arguments": {"task": "Fix a.py", "mode": "write"}}
    roots = {"roots": [{"uri": proj.as_uri(), "name": "proj"}]}
    lines = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"capabilities": {"roots": {"listChanged": True}}},
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": call},
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},  # while the server waits for its roots: answered after
        {"jsonrpc": "2.0", "id": "f9-ai-roots-1", "result": roots},
        {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": call},
        {"jsonrpc": "2.0", "id": "f9-ai-roots-2", "result": {"roots": []}},  # none now
    ]
    out = io.StringIO()
    server.serve(io.StringIO("".join(json.dumps(line) + "\n" for line in lines)), out)
    sent = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [message.get("method") or message.get("id") for message in sent] == [
        1, "roots/list", 2, 3, "roots/list", 4
    ]  # fmt: skip
    assert started[0]["workdir"] == str(proj) and "on a copy of" in sent[2]["result"]["content"][0]["text"]
    assert sent[3] == {"jsonrpc": "2.0", "id": 3, "result": {}}  # the ping, in its turn
    assert started[1]["workdir"] == str(proj)  # no root: where the server runs
    monkeypatch.setenv("HOME", str(tmp_path))  # a server started in your home, as VS Code starts it there
    monkeypatch.chdir(tmp_path)
    plain = AssistantTools(config, tmp_path / "config.yaml", Daemon())
    said = plain.call("hire_agent", json.dumps({"task": "Read a.py", "mode": "read"}))
    assert said.startswith(f"Error: {tmp_path} holds your home folder") and len(started) == 2  # nothing copied


def test_the_mcp_server_speaks_a_revision_it_knows_and_never_answers_a_call_cancelled_while_it_asks_its_client():
    assert (spoken(None), spoken("2025-03-26"), spoken("2026-07-28")) == (PROTOCOL, "2025-03-26", "2025-11-25")

    class Tools:  # a tool that asks the client for its roots, as the agents' default folder does
        upfront: tuple[str, ...] = ()
        server: BoardServer | None = None

        def schemas(self) -> list[dict[str, Any]]:
            return []

        def call(self, name: str, arguments: str) -> str:
            assert self.server is not None
            return json.dumps([str(path) for path in self.server.roots()])

        def instructions(self) -> str:
            return ""

    tools = Tools()
    server = BoardServer(tools)
    tools.server = server
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2026-07-28", "capabilities": {"roots": {}}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "where", "arguments": {}}},
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}},
    ]  # fmt: skip
    out = io.StringIO()
    server.serve(io.StringIO("".join(json.dumps(message) + "\n" for message in messages)), out)
    sent = [json.loads(line) for line in out.getvalue().splitlines()]
    assert sent[0]["result"]["protocolVersion"] == "2025-11-25"  # before servers asked their clients no more
    assert [message.get("id") for message in sent] == [1, "f9-ai-roots-1"]  # a cancelled call is never answered


@pytest.mark.parametrize(("parallel", "order"), [(False, [1, 2, 3]), (True, [1, 3, 2])])
def test_tool_calls_wait_for_each_other_unless_parallel_and_all_are_answered_before_the_server_ends(parallel, order):
    release = threading.Event()

    class Tools:
        upfront: tuple[str, ...] = ()

        def schemas(self) -> list[dict[str, Any]]:
            return []

        def call(self, name: str, arguments: str) -> str:
            if name == "slow":
                release.wait(10)
            return name

        def instructions(self) -> str:
            return ""

    server = BoardServer(Tools(), parallel=parallel)
    reader, writer = os.pipe()
    out = io.StringIO()
    serving = threading.Thread(target=server.serve, args=(os.fdopen(reader), out), daemon=True)
    serving.start()
    for message in [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "slow", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "quick", "arguments": {}}},
    ]:
        os.write(writer, (json.dumps(message) + "\n").encode())
    os.close(writer)  # the client is done sending while the slow call runs
    deadline = time.monotonic() + 0.5
    while '"id": 3' not in out.getvalue() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ('"id": 3' in out.getvalue()) == parallel  # the quick call waits for the slow one, unless parallel
    assert serving.is_alive()  # the slow call's answer is still due
    release.set()
    serving.join(5)
    assert not serving.is_alive()
    assert [json.loads(line)["id"] for line in out.getvalue().splitlines()] == order


def test_f9_ai_mcp_answers_its_tool_calls_in_parallel(config_file, monkeypatch):
    path = str(config_file())
    served: list[bool] = []

    class Served(BoardServer):
        def serve(self, reader: Any, writer: Any) -> None:
            served.append(self.parallel)

    monkeypatch.setattr(cli, "atlas_tools", lambda config: None)
    monkeypatch.setattr(cli, "BoardServer", Served)
    assert cli.main(["mcp", "--config", path]) == 0
    assert served == [True]  # the agents of opencode that share it search while one waits for a hire


def test_the_endpoint_starts_no_server_on_a_pc_out_of_its_model_and_one_a_run_names_alone(
    config, upstream, monkeypatch
):
    chosen: list[list[str]] = []

    def choose(hosts: list[Any], model: Any, run: Any, store: Any, abort: Any, join: bool = False) -> Any:
        chosen.append([host.name for host in hosts])
        return SimpleNamespace(host=hosts[0], ensure=lambda abort=None: None, root=upstream.root)

    monkeypatch.setattr(endpoint_module, "choose_server", choose)
    places = endpoint_module.Places(config)
    model = config.models["m"]
    found = {"out": {"a": ["m"]}, "hours": {}, "closed": []}

    def where(found: dict[str, Any], host: str = "") -> str:
        with places.place(model, found, "k", True, host) as server:
            return str(server.host.name)

    assert where({}) == "a" and chosen == [["a", "b"]]
    assert where(found) == "b" and chosen[-1] == ["b"]  # a went out: another server
    assert where({}, "a") == "a" and chosen[-1] == ["a"]  # the pc a run names
    with pytest.raises(endpoint_module.HostUnavailable, match="F9 AI's masters took a out of m"):
        places.hosts(model, found, "a")
    with pytest.raises(ValueError, match="z is no pc of F9 AI"):
        places.hosts(model, {}, "z")
    asked: list[str] = []

    class Runner:  # your runner, which heard at its last poll that a is out of m
        def lease(self, model: str) -> dict[str, Any]:
            asked.append(model)
            return {"lease": "l1"}

        def release(self, key: str) -> None:
            pass

        def out(self) -> dict[str, Any]:
            return found

    endpoint = Endpoint(config, "secret", 0, Runner())
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    try:
        headers = {"x-api-key": "secret", endpoint_module.HOST_HEADER: "a"}
        url = f"http://127.0.0.1:{endpoint.server_address[1]}/v1/messages"
        answer = httpx.post(url, json={"model": "m", "messages": []}, headers=headers)
        assert answer.status_code == 503 and "F9 AI's masters took a out of m" in answer.text
        assert asked == []  # refused before it waits for its turn
    finally:
        endpoint.shutdown()


def test_the_endpoints_subagents_get_servers_of_their_own_though_they_carry_their_sessions_id(
    config, upstream, monkeypatch
):
    slots = [SlotState(0, False, 1, 65536, 0, 0, 0, 0), SlotState(1, False, 2, 65536, 0, 0, 0, 0)]
    idle = HostState(servers={"m": ServerState(healthy=True, slots=slots)}, gpus=[GpuInfo(0, "RTX", 22000, 24564, 0)])
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: idle)  # a server of two slots on a and b
    monkeypatch.setattr(hosts.Server, "ensure", lambda server, state=None, abort=None, start=True: None)
    monkeypatch.setattr(hosts.Server, "root", property(lambda server: f"{upstream.root}/{server.host.name}"))
    endpoint = Endpoint(config, "secret", 0)
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{endpoint.server_address[1]}"
    headers = {"x-api-key": "secret", "x-session-affinity": "ses_1"}  # opencode's: its main session's, at every request
    tools = [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}]

    def where(path: str, **request: Any) -> str:  # its answer, a stream, calls a tool: the conversation goes on
        sent = {"model": "m", "tools": tools, "stream": True, **request}
        answer = httpx.post(f"{url}{path}", json=sent, headers=headers)
        assert answer.status_code == 200
        return str(upstream.seen[-1][0].split("/")[1])  # the pc whose server it reached

    main = [{"role": "system", "content": "You are a coding agent."}, {"role": "user", "content": "Fix the bug."}]
    sub = [{"role": "system", "content": "You are a subagent."}]
    try:
        assert where("/v1/chat/completions", messages=main) == "a"
        assert where("/v1/chat/completions", messages=[*sub, {"role": "user", "content": "Read a.py."}]) == "b"
        assert where("/v1/chat/completions", messages=[*sub, {"role": "user", "content": "Read b.py."}]) == "a"
        later = [*main, {"role": "assistant", "content": "Reading."}, {"role": "user", "content": "x = 1"}]
        assert where("/v1/chat/completions", messages=later) == "a"  # the main session goes on on its server
        system = [{"type": "text", "text": "You are Claude Code.", "cache_control": {"type": "ephemeral"}}]
        first = {"role": "user", "content": [{"type": "text", "text": "Hi", "cache_control": {"type": "ephemeral"}}]}
        assert where("/v1/messages", system=system, messages=[first]) == "b"  # a is full: its two conversations
        first = {"role": "user", "content": [{"type": "text", "text": "Hi"}]}  # the marks of its cache moved on
        turns = [first, {"role": "assistant", "content": "Hello."}, {"role": "user", "content": "Go on."}]
        assert where("/v1/messages", system=system[0]["text"], messages=turns) == "b"
    finally:
        endpoint.shutdown()


def test_a_subagent_starts_no_server_on_a_pc_out_of_its_model(config, tmp_path, monkeypatch):
    chosen: list[list[str]] = []

    class Chosen(Exception):
        pass

    def choose(hosts: list[Any], *args: Any) -> Any:
        chosen.append([host.name for host in hosts])
        raise Chosen

    monkeypatch.setattr(member, "choose_server", choose)  # through the agents' own client
    client = SimpleNamespace(get=lambda path: {"out": {"a": ["m"]}} if path == "/api/out" else {})
    with pytest.raises(Chosen):
        subagent_module.work(config, client, "m", "none", tmp_path, None, "Say hi.", None, RunStore(tmp_path / "runs"))
    assert chosen == [["b"]]  # as the daemon says


def test_a_run_on_a_pc_you_name_goes_through_your_runner_too(config_file, tmp_path, upstream, monkeypatch, capsys):
    path = config_file(daemon={"login_first": True}, agent={"models": ["m"]})
    config = load_config(path)
    monkeypatch.setattr(cli, "user_client", lambda config: object())  # logged in
    named: list[str] = []

    def place(places: Any, model: Any, found: Any, key: str, tools: bool, host: str = "", gone: Any = None) -> Any:
        named.append(host)
        raise ValueError(f"seen on {host}")  # the run ends here: where it asked is all this test needs

    monkeypatch.setattr(endpoint_module.Places, "place", place)
    run = ["run", "--config", str(path), "--model", "m", "--host", "b", "-m", "none", "Done?"]
    with pytest.raises(SystemExit):
        cli.main(run)
    assert "start it with `f9-ai runner start`" in capsys.readouterr().err  # no pc of its own choosing
    endpoint = Endpoint(config, "secret", 0)
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    try:
        found = endpoint_module.endpoint_file(config)
        found.parent.mkdir(parents=True, exist_ok=True)
        found.write_text(json.dumps({"port": endpoint.server_address[1], "key": "secret", "pid": os.getpid()}))
        with contextlib.suppress(SystemExit):
            cli.main(run)
        assert named == ["b"]  # through your runner, on the pc you named
    finally:
        endpoint.shutdown()
    with pytest.raises(SystemExit):
        cli.main(["run", "--config", str(path), "--model", "claude", "--host", "b", "-m", "none", "Done?"])
    assert "--host names a GPU pc" in capsys.readouterr().err
