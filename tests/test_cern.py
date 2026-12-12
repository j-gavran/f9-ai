"""Agents on the CERN AI Gateway, and the eduVPN tunnel that reaches it: with fakes of the gateway, of wireproxy and
of eduVPN's library.
"""

import http.server
import io
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import quote

import httpx
import pytest
import yaml
from conftest import BASE
from test_crew import ROLES, add_task, make_swarm

from f9_ai.agents.runs import Run, RunStore
from f9_ai.cern import gateway, vpn
from f9_ai.cern.gateway import CernClient, CernConfig, CernModel, GatewayError, ModelFailing
from f9_ai.cli import main as cli
from f9_ai.compute import hosts
from f9_ai.compute.hosts import HostState
from f9_ai.config import DEFAULT_PATH, load_config
from f9_ai.swarm import member
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.hub import Hub
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.tools import CODE_TOOLS

KEY = "sk-test-0123"
GLM = {
    "backend": "cern", "family": "glm", "id": "glm-x", "context": 8192, "max_tokens": 4096,
    "efforts": ["none", "low", "high"], "effort": "high", "request": {"reasoning_effort": "{effort}"},
}  # fmt: skip
WIREGUARD = """[Interface]
PrivateKey = c2VjcmV0IGtleSBvZiB0aGUgdGVzdHMgaXMgbm90IGEga2V5IGF0IGFsbA==
Address = 10.8.0.2/32, fd00:8::2/128
DNS = 137.138.16.5, [2001:1458:201::53], cern.ch
MTU = 1392

[Peer]
PublicKey = cHVibGljIGtleSBvZiB0aGUgdGVzdHMgaXMgbm90IGEga2V5IGF0IGFsbA==
AllowedIPs = 188.184.0.0/15
Endpoint = eduvpn-02.cern.ch:51820
"""


def chunk(delta: dict[str, Any] | None, finish: str | None = None, usage: dict[str, Any] | None = None) -> str:
    """Return one event of a streamed reply."""
    choices = [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]
    data = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "glm-x", "choices": choices}
    if usage is not None:
        data["usage"] = usage
    return f"data: {json.dumps(data)}\n\n"


REPLY = [
    chunk({"role": "assistant", "reasoning": "Two words. "}),  # newer vLLM's name of reasoning_content
    chunk({"content": "All "}),
    chunk({"content": "done."}, finish="stop"),
    chunk(None, usage={"prompt_tokens": 120, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 100}}),
    "data: [DONE]\n\n",
]


class FakeGateway:
    """The gateway on 127.0.0.1: it lists `ids` and streams REPLY to a request with the key, keeping each request;
    the first `busy` requests it answers 503, and drops the connection of the first `dropped` without an answer.
    """

    def __init__(self, ids: list[str]) -> None:
        self.ids = ids
        self.busy = 0
        self.dropped = 0
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, code: int, data: dict[str, Any]) -> None:
                body = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def refused(self) -> bool:
                if self.headers.get("Authorization") == f"Bearer {KEY}":
                    return False
                self.answer(401, {"error": {"message": "Authentication Error, invalid key", "code": "401"}})
                return True

            def do_GET(self) -> None:
                if not self.refused():
                    models = [{"id": found, "object": "model", "created": 0, "owned_by": "cern"} for found in outer.ids]
                    self.answer(200, {"object": "list", "data": models})

            def do_POST(self) -> None:
                outer.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                if self.refused():
                    return
                if outer.busy > 0:
                    outer.busy -= 1
                    self.answer(503, {"error": {"message": "busy"}})
                    return
                if outer.dropped > 0:  # as CERN's server of a model did: the connection ends with no answer
                    outer.dropped -= 1
                    self.close_connection = True
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for event in REPLY:
                    self.wfile.write(event.encode())

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  the signature of the base class
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake_gateway():
    found = FakeGateway(["glm-x", "gpt-x"])
    yield found
    found.stop()


def settings_of(tmp_path: Path, url: str = gateway.GATEWAY, proxy: str = "") -> CernConfig:
    return CernConfig(url=url, private_dir=str(tmp_path / "private"), proxy=proxy)


def store_key(tmp_path: Path, name: str = "cern-api.key", key: str = KEY) -> None:
    (tmp_path / "private").mkdir(exist_ok=True)
    (tmp_path / "private" / name).write_text(f"{key}\n")


def glm(**changes: Any) -> CernModel:
    return CernModel(name="glm", **{**{key: value for key, value in GLM.items() if key != "backend"}, **changes})


# The config.


def test_a_cern_model_and_the_cern_section_come_from_the_config(config_file, tmp_path):
    path = config_file(models={**BASE["models"], "glm": GLM}, cern={"wireproxy": "bin/wireproxy", "proxy": None})
    config = load_config(path)
    model = config.models["glm"]
    assert isinstance(model, CernModel)
    assert (model.id, model.efforts, model.effort) == ("glm-x", ["none", "low", "high"], "high")
    assert config.cern.wireproxy == str(tmp_path / "bin" / "wireproxy")  # next to the config
    assert config.cern.proxy == ""  # none, on CERN's network
    bare = config_file()
    data = yaml.safe_load(bare.read_text())
    del data["cern"]  # which the tests' configs have, with a private folder of their own
    bare.write_text(yaml.safe_dump(data))
    assert load_config(bare).cern == CernConfig()  # the defaults, without a cern section
    shipped = load_config(DEFAULT_PATH)
    cern = [model.name for model in shipped.models.values() if isinstance(model, CernModel)]
    assert (
        cern == ["cern-glm-5.3-flash", "cern-qwen3.8-27b", "cern-qwen3.8-flash-next", "cern-gemma-4-12b"]
        and shipped.cern.proxy == "tunnel"
    )


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"effort": "max"}, r"effort 'max' is not one of its efforts: none, low, high"),
        ({"efforts": [], "effort": "low"}, r"effort 'low' is not one of its efforts: none"),
        ({"max_tokens": 8192}, r"max_tokens below context"),
        ({"id": ""}, r"family and id must be set"),
        ({"efforts": "low"}, r"efforts must be a list"),
        ({"request": ["reasoning_effort"]}, r"request and template_kwargs must be mappings"),
        ({"efforts": ["low", "none", "high"]}, r"efforts go lowest first: none, which turns thinking off, first"),
    ],
)
def test_a_cern_model_that_cannot_work_is_refused(changes, error):
    with pytest.raises(ValueError, match=error):
        glm(**changes)


def test_the_gateway_is_reached_over_https_or_through_a_local_proxy():
    assert CernConfig(url="http://127.0.0.1:4000/v1/").url == "http://127.0.0.1:4000/v1"
    with pytest.raises(ValueError, match=r"cern\.url must be an https URL"):
        CernConfig(url="http://aigw.cern.ch/v1")  # the key would go in the clear
    with pytest.raises(ValueError, match=r"cern\.request_timeout must be positive"):
        CernConfig(request_timeout=0)


def test_the_crew_file_takes_a_cern_model_at_its_own_efforts_only(config_file):
    models = {**BASE["models"], "glm": GLM}
    with pytest.raises(ValueError, match=r"models\[0\]\.effort 'max' does not suit glm, which takes none, low, high"):
        load_config(
            config_file(models=models, roles={"worker": {}}, crew={"models": [{"model": "glm", "effort": "max"}]})
        )
    plain = {**GLM, "efforts": [], "effort": None}
    with pytest.raises(ValueError, match=r"does not suit glm, which takes no effort levels"):
        load_config(
            config_file(
                models={**BASE["models"], "glm": plain},
                roles={"worker": {}},
                crew={"models": [{"model": "glm", "effort": "low"}]},
            )
        )
    crew = load_config(config_file(models=models, roles={"worker": {}}, crew={"models": ["local", "glm"]})).crew
    assert [offer.model for offer in crew.models] == ["m", "small", "glm"]  # named: `local` is not the gateway's


# Requests.


def test_a_request_carries_the_effort_and_thinks_as_little_as_it_can_when_asked_not_to():
    model = glm()
    assert model.extra_body("low") == {"reasoning_effort": "low"}
    assert model.extra_body("high", think=False) == {"reasoning_effort": "none"}  # none turns thinking off
    assert model.extra_body(None) == {}  # what needs an effort goes without one
    qwen = glm(efforts=["low", "medium"], effort="medium", template_kwargs={"enable_thinking": True})
    assert qwen.extra_body("medium") == {
        "reasoning_effort": "medium",
        "chat_template_kwargs": {"enable_thinking": True},
    }
    assert qwen.extra_body("medium", think=False) == {
        "reasoning_effort": "low",  # its lowest
        "chat_template_kwargs": {"enable_thinking": False},
    }
    gemma = glm(efforts=[], effort=None, request={}, template_kwargs={"enable_thinking": True})
    assert gemma.extra_body(None, think=False) == {"chat_template_kwargs": {"enable_thinking": False}}
    oss = glm(efforts=["low", "high"], effort="high", template_kwargs={})
    assert oss.extra_body("high", think=False) == {"reasoning_effort": "low"}  # no switch: no template kwargs


def test_the_key_comes_from_the_model_then_the_environment_then_the_file(tmp_path, monkeypatch):
    monkeypatch.delenv(gateway.KEY_ENV, raising=False)
    settings = settings_of(tmp_path)
    with pytest.raises(GatewayError, match=r"No CERN API key in .*cern-api\.key: .*`f9-ai cern key`, or set"):
        gateway.api_key(settings)
    store_key(tmp_path, key="sk-file")
    assert gateway.api_key(settings) == "sk-file"
    monkeypatch.setenv(gateway.KEY_ENV, " sk-env\n")
    assert (gateway.api_key(settings), gateway.key_source(settings)) == ("sk-env", "$CERN_API_KEY")
    team = glm(key_file="team.key")
    with pytest.raises(GatewayError, match=r"No CERN API key in .*team\.key: .*`f9-ai cern key --model glm`\."):
        gateway.api_key(settings, team)  # its own key, which the environment does not stand for
    store_key(tmp_path, "team.key", "sk-team")
    assert gateway.api_key(settings, team) == "sk-team"
    assert gateway.api_key(settings, glm()) == "sk-env"


def test_ready_says_why_a_model_cannot_be_used_yet(tmp_path, monkeypatch):
    monkeypatch.delenv(gateway.KEY_ENV, raising=False)
    assert "No CERN API key" in str(gateway.ready(settings_of(tmp_path), glm()))
    store_key(tmp_path)
    assert gateway.ready(settings_of(tmp_path), glm()) is None  # on CERN's network: no proxy
    assert "does not run on this machine" in str(gateway.ready(settings_of(tmp_path, proxy="tunnel"), glm()))
    assert gateway.proxy_url(settings_of(tmp_path, proxy="http://proxy.example:3128")) == "http://proxy.example:3128"


def test_a_chat_goes_to_the_gateway_with_the_key_and_comes_back_whole(tmp_path, fake_gateway):
    store_key(tmp_path)
    client = CernClient(settings_of(tmp_path, fake_gateway.url), glm(), max_tokens=100000)
    assert (client.model, client.n_ctx, client.max_tokens, client.effort) == ("glm-x", 8192, 4096, "high")
    reply = client.chat([{"role": "user", "content": "Done?"}], [])
    assert (reply.content, reply.reasoning, reply.finish_reason) == ("All done.", "Two words. ", "stop")
    assert (reply.prompt_tokens, reply.cached_tokens, reply.completion_tokens) == (120, 100, 7)
    sent = fake_gateway.requests[-1]
    assert (sent["model"], sent["max_tokens"], sent["reasoning_effort"], sent["stream"]) == (
        "glm-x",
        4096,
        "high",
        True,
    )
    assert "tools" not in sent
    client.chat([{"role": "user", "content": "Notes"}], [], think=False, max_tokens=50)
    assert (fake_gateway.requests[-1]["reasoning_effort"], fake_gateway.requests[-1]["max_tokens"]) == ("none", 50)
    low = CernClient(settings_of(tmp_path, fake_gateway.url), glm(), effort="low")
    low.chat(
        [{"role": "user", "content": "Done?"}], [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    )
    assert fake_gateway.requests[-1]["reasoning_effort"] == "low" and len(fake_gateway.requests[-1]["tools"]) == 1


def test_a_failing_request_is_tried_for_minutes_then_its_model_or_the_gateway_is_reported(
    tmp_path, fake_gateway, monkeypatch
):
    waits: list[float] = []
    monkeypatch.setattr(gateway, "time", types.SimpleNamespace(sleep=waits.append))
    store_key(tmp_path)
    client = CernClient(settings_of(tmp_path, fake_gateway.url), glm())
    asked = [{"role": "user", "content": "Done?"}]
    fake_gateway.busy = 2
    assert client.chat(asked, []).content == "All done."
    assert len(fake_gateway.requests) == 3 and waits == [5, 15]
    fake_gateway.busy = 100  # its model fails every request, while the gateway answers
    with pytest.raises(ModelFailing, match=r"answers, but its model glm failed 6 requests in a row \(InternalServ"):
        client.chat(asked, [])
    assert waits[2:] == [5, 15, 30, 60, 90] and len(fake_gateway.requests) == 9  # a few minutes in all
    fake_gateway.busy, fake_gateway.dropped = 0, 100  # its connections drop with no answer
    with pytest.raises(ModelFailing, match=r"failed 6 requests in a row \(APIConnectionError\): CERN's server of the"):
        client.chat(asked, [])
    fake_gateway.dropped = 0
    fake_gateway.stop()
    with pytest.raises(GatewayError, match=r"The CERN AI Gateway does not answer. Outside CERN it needs") as gone:
        client.chat(asked, [])
    assert not isinstance(gone.value, ModelFailing)  # the gateway itself: no model of it to name


def test_the_gateway_lists_the_models_of_a_key_and_refuses_a_wrong_one(tmp_path, fake_gateway):
    store_key(tmp_path)
    assert gateway.models(settings_of(tmp_path, fake_gateway.url)) == ["glm-x", "gpt-x"]
    store_key(tmp_path, key="sk-wrong")
    with pytest.raises(GatewayError, match=r"The gateway refuses the key: .*Make a new one at https://aigw"):
        gateway.models(settings_of(tmp_path, fake_gateway.url))
    fake_gateway.stop()
    with pytest.raises(GatewayError, match=r"does not answer"):
        gateway.models(settings_of(tmp_path, fake_gateway.url))


# The private folder.


def test_the_private_folder_and_its_files_are_yours_alone(tmp_path):
    settings = settings_of(tmp_path)
    path = vpn.write_private(settings, "secret.txt", "x")
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and path.read_text() == "x"
    path.chmod(0o644)
    vpn.write_private(settings, "secret.txt", "y")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and path.read_text() == "y"


def access_list(*entries: tuple[str, str]) -> str:
    lines = ["Access list for /afs/x/private is", "Normal rights:", *[f"  {who} {rights}" for who, rights in entries]]
    return "\n".join([*lines, "Negative rights:", "  badguy rl", ""])


def test_on_afs_everyone_else_leaves_the_access_list(tmp_path, monkeypatch):
    monkeypatch.setattr(vpn, "on_afs", lambda path: True)
    monkeypatch.setattr(vpn.getpass, "getuser", lambda: "jang")
    lists = [
        access_list(
            ("system:administrators", "rlidwka"), ("system:authuser", "rl"), ("friends", "rl"), ("jang", "rlidwka")
        ),
        access_list(("system:administrators", "rlidwka"), ("jang", "rlidwka")),
    ]
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        stdout = lists[0] if command[1] == "listacl" else ""
        if command[1] == "setacl":
            lists.pop(0)
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(vpn.subprocess, "run", run)
    path = vpn.private_dir(settings_of(tmp_path))
    assert calls[1] == ["fs", "setacl", "-dir", str(path), "-acl", "system:authuser", "none", "friends", "none"]
    assert len(calls) == 3  # read, set, read again: no one else
    calls.clear()
    vpn.private_dir(settings_of(tmp_path))
    assert len(calls) == 1  # private already: read only
    lists[:] = [access_list(("system:authuser", "rl"))]
    with pytest.raises(GatewayError, match=r"does not name you, jang: make it private by hand"):
        vpn.private_dir(settings_of(tmp_path))
    lists[:] = [access_list(("friends", "rl"), ("jang", "all"))] * 2
    with pytest.raises(GatewayError, match=r"is still open to friends"):
        vpn.private_dir(settings_of(tmp_path))


# The tunnel.

FAKE_WIREPROXY = """#!{python}
import socket, sys
text = open(sys.argv[2]).read()
port = int(text.split("BindAddress = 127.0.0.1:")[1].split()[0])
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", port))
server.listen()
while True:
    server.accept()[0].close()
"""


@pytest.fixture
def tunnel_settings(tmp_path):
    """Return the settings of a tunnel run by a fake wireproxy, with a sign-in that lasts an hour."""
    fake = tmp_path / "wireproxy"
    fake.write_text(FAKE_WIREPROXY.format(python=sys.executable))
    fake.chmod(0o755)
    settings = CernConfig(private_dir=str(tmp_path / "private"), wireproxy=str(fake))
    vpn.write_private(settings, "eduvpn-wireguard.conf", WIREGUARD)
    vpn.write_private(settings, "eduvpn-session.json", json.dumps({"server": vpn.SERVER, "ends": time.time() + 3600}))
    yield settings
    vpn.down(settings)


def gone(pid: int) -> bool:
    """Return whether process `pid` ends within a few seconds: gone, or a zombie its parent, the tests, did not reap."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            if Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z":
                return True
        except OSError:
            return True
        time.sleep(0.05)
    return False


def test_the_wireproxy_config_keeps_the_dns_servers_and_puts_a_password_on_the_proxy():
    config = vpn.wireproxy_config(WIREGUARD, 4567, "pw")
    assert "DNS = 137.138.16.5, 2001:1458:201::53\n" in config  # without the search domain wireproxy refuses
    assert "Endpoint = eduvpn-02.cern.ch:51820\n" in config and "MTU = 1392\n" in config
    assert config.endswith("\n[http]\nBindAddress = 127.0.0.1:4567\nUsername = f9-ai\nPassword = pw\n")


def test_the_tunnel_starts_once_per_sign_in_and_stops(tunnel_settings):
    first = vpn.up(tunnel_settings)
    assert vpn.up(tunnel_settings) == first  # it runs: the same one
    assert vpn.proxy_url(tunnel_settings) == f"http://f9-ai:{first['password']}@127.0.0.1:{first['port']}"
    assert gateway.proxy_url(tunnel_settings) == vpn.proxy_url(tunnel_settings)
    config = vpn.host_file(tunnel_settings, "wireproxy.conf")
    assert stat.S_IMODE(config.stat().st_mode) == 0o600 and f"Password = {first['password']}" in config.read_text()
    session = json.loads((tunnel_settings.private() / "eduvpn-session.json").read_text())
    session["ends"] += 60  # a new sign-in: the tunnel starts again on its configuration
    vpn.write_private(tunnel_settings, "eduvpn-session.json", json.dumps(session))
    second = vpn.up(tunnel_settings)
    assert second["pid"] != first["pid"] and gone(first["pid"])
    assert vpn.down(tunnel_settings) and gone(second["pid"])
    assert vpn.tunnel(tunnel_settings) is None and not vpn.down(tunnel_settings)
    with pytest.raises(GatewayError, match=r"does not run on this machine: start it with `f9-ai cern vpn up`"):
        vpn.proxy_url(tunnel_settings)


def test_a_tunnel_on_another_machine_with_the_same_key_comes_first(tunnel_settings):
    ends = json.loads((tunnel_settings.private() / "eduvpn-session.json").read_text())["ends"]
    other = tunnel_settings.private() / "tunnel-pc99.json"
    other.write_text(json.dumps({"pid": 1, "port": 1, "password": "x", "ends": ends}))
    assert vpn.elsewhere(tunnel_settings, ends) == "pc99"
    with pytest.raises(GatewayError, match=r"A tunnel of this sign-in runs on pc99, .* sign in again here"):
        vpn.up(tunnel_settings)
    other.write_text(json.dumps({"pid": 1, "port": 1, "password": "x", "ends": ends - 60}))  # an older sign-in
    assert vpn.elsewhere(tunnel_settings, ends) is None
    assert vpn.up(tunnel_settings)["ends"] == ends


def test_a_tunnel_needs_a_sign_in_that_lasts_and_its_process(tunnel_settings, tmp_path):
    session = tunnel_settings.private() / "eduvpn-session.json"
    session.write_text(json.dumps({"server": vpn.SERVER, "ends": time.time() - 1}))
    with pytest.raises(GatewayError, match=r"The eduVPN session is over: sign in again"):
        vpn.up(tunnel_settings)
    session.unlink()
    with pytest.raises(GatewayError, match=r"No eduVPN session: sign in first"):
        vpn.up(tunnel_settings)
    vpn.write_private(tunnel_settings, session.name, json.dumps({"server": vpn.SERVER, "ends": time.time() + 3600}))
    state = vpn.up(tunnel_settings)
    stale = {**state, "ends": time.time() - 1}  # its sign-in ended while it ran
    vpn.write_private(tunnel_settings, vpn.host_file(tunnel_settings, "tunnel.json").name, json.dumps(stale))
    with pytest.raises(GatewayError, match=r"The eduVPN session is over"):
        vpn.proxy_url(tunnel_settings)
    vpn.down(tunnel_settings)
    other = {**state, "pid": os.getpid()}  # a process that took its number: not ours
    vpn.write_private(tunnel_settings, vpn.host_file(tunnel_settings, "tunnel.json").name, json.dumps(other))
    assert vpn.tunnel(tunnel_settings) is None and not vpn.down(tunnel_settings)
    missing = CernConfig(private_dir=tunnel_settings.private_dir, wireproxy=str(tmp_path / "nowhere"))
    with pytest.raises(GatewayError, match=r"wireproxy is missing .*go install github.com/windtf/wireproxy"):
        vpn.up(missing)
    broken = tmp_path / "broken"
    broken.write_text("#!/bin/sh\necho no such interface >&2\nexit 1\n")
    broken.chmod(0o755)
    with pytest.raises(GatewayError, match=r"wireproxy stopped at once: see .*wireproxy-.*\.log"):
        vpn.up(CernConfig(private_dir=tunnel_settings.private_dir, wireproxy=str(broken)))
    assert "no such interface" in vpn.host_file(tunnel_settings, "wireproxy.log").read_text()


# The sign-in, with a fake of eduVPN's library.


class FakeEduVPN:
    """eduVPN's library: the sign-in sends the browser to `url`, then the server offers its one profile."""

    last: "FakeEduVPN"
    protocol = 2
    fail: Exception | None = None
    block = False
    told: ClassVar[list[str]] = []  # what the sign-in told the user: the fake follows the link in it

    def __init__(self, name: str, version: str, directory: str) -> None:
        self.name, self.directory = name, directory
        self.calls: list[Any] = []
        self.replies: list[tuple[int, str]] = []
        self.port = vpn.free_port()
        self.redirect: httpx.Response | None = None
        self.cancelled = threading.Event()
        FakeEduVPN.last = self

    def register_class_callbacks(self, handlers: Any) -> None:
        self.handlers = handlers

    def register(self) -> None:
        self.calls.append("register")
        os.write(1, b"level=DEBUG msg=registered\n")  # its log, on stdout as the library's, which goes to a file

    def get_servers(self) -> str:
        return json.dumps({"institute_access_servers": [{"identifier": vpn.SERVER}]})

    def remove_server(self, kind: Any, server: str) -> None:
        self.calls.append(("remove", server))

    def add_server(self, kind: Any, server: str) -> None:
        self.calls.append(("add", server))
        if self.fail is not None:
            raise self.fail
        callback = quote(f"http://127.0.0.1:{self.port}/callback", safe="")
        self.url = f"https://eduvpn-02.cern.ch/oauth/authorize?client_id={self.name}&redirect_uri={callback}&state=s"
        self.handlers.oauth(None, self.url)
        link = re.search(r"http://127\.0\.0\.1:\d+/", self.told[-1]) if self.told else None
        self.redirect = httpx.get(link.group(0), timeout=5) if link else None
        if self.block:
            self.cancelled.wait(30)  # the browser never comes back
            raise RuntimeError("cancelled")

    def get_config(self, kind: Any, server: str, prefer_tcp: bool, startup: bool) -> str:
        self.handlers.profile(None, json.dumps({"cookie": 7, "data": {"map": {"default": {}}, "current": ""}}))
        return json.dumps({"config": WIREGUARD, "protocol": self.protocol, "default_gateway": False})

    def cookie_reply(self, cookie: int, data: str) -> None:
        self.replies.append((cookie, data))

    def get_expiry_times(self) -> str:
        return json.dumps({"start_time": 1, "end_time": 2000000000})

    def cancel(self) -> None:
        self.calls.append("cancel")
        self.cancelled.set()

    def deregister(self) -> None:
        self.calls.append("deregister")


@pytest.fixture
def fake_eduvpn(monkeypatch):
    """Put the fake in place of eduVPN's library."""
    monkeypatch.setattr(FakeEduVPN, "protocol", 2)
    monkeypatch.setattr(FakeEduVPN, "fail", None)
    monkeypatch.setattr(FakeEduVPN, "block", False)
    monkeypatch.setattr(FakeEduVPN, "told", [])
    marks = types.SimpleNamespace(OAUTH_STARTED="oauth", ASK_PROFILE="profile", ENTER="enter")
    modules = {
        "eduvpn_common": types.ModuleType("eduvpn_common"),
        "eduvpn_common.event": types.SimpleNamespace(class_state_transition=lambda state, kind: lambda method: method),
        "eduvpn_common.main": types.SimpleNamespace(
            EduVPN=FakeEduVPN, ServerType=types.SimpleNamespace(INSTITUTE_ACCESS=1)
        ),
        "eduvpn_common.state": types.SimpleNamespace(State=marks, StateType=marks),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    return FakeEduVPN


def test_the_sign_in_keeps_the_wireguard_config_and_the_end_of_its_session(tmp_path, fake_eduvpn):
    settings = settings_of(tmp_path)
    said: list[str] = []
    fake_eduvpn.told = said
    before = os.fstat(1), os.fstat(2)
    assert vpn.login(settings, said.append) == 2000000000.0
    fake = fake_eduvpn.last
    assert (os.fstat(1).st_ino, os.fstat(2).st_ino) == (before[0].st_ino, before[1].st_ino)  # stdout and stderr
    assert fake.calls == ["register", ("remove", vpn.SERVER), ("add", vpn.SERVER), "deregister"]  # a new session
    assert fake.replies == [(7, "default")]  # CERN's one profile
    assert fake.redirect is not None and fake.redirect.status_code == 302
    assert fake.redirect.headers["location"] == fake.url  # the short link leads to the long one
    port = fake.port
    assert said[0].startswith("Sign in to CERN's eduVPN in your browser within 10 minutes:\n\n")
    assert f"\n    http://127.0.0.1:{port + 1}/\n" in said[0] and fake.url not in said[0]  # the short link alone
    assert f"ssh -N -L {port}:127.0.0.1:{port} -L {port + 1}:127.0.0.1:{port + 1} " in said[0]
    private = tmp_path / "private"
    assert (private / "eduvpn-wireguard.conf").read_text() == WIREGUARD
    assert json.loads((private / "eduvpn-session.json").read_text()) == {"server": vpn.SERVER, "ends": 2000000000.0}
    assert stat.S_IMODE((private / "eduvpn-wireguard.conf").stat().st_mode) == 0o600
    assert "level=DEBUG msg=registered" in (private / "eduvpn.log").read_text()
    assert fake.directory == str(private / "eduvpn")


def test_a_sign_in_that_fails_says_why_and_keeps_nothing(tmp_path, fake_eduvpn, monkeypatch):
    settings = settings_of(tmp_path)
    fake_eduvpn.protocol = 1
    with pytest.raises(GatewayError, match=r"an OpenVPN configuration, which needs root"):
        vpn.login(settings, lambda text: None)
    fake_eduvpn.fail = RuntimeError("access_denied.")
    with pytest.raises(GatewayError, match=r"The eduVPN sign-in failed: access_denied\. See .*eduvpn\.log"):
        vpn.login(settings, lambda text: None)
    fake_eduvpn.fail = None
    fake_eduvpn.block = True
    monkeypatch.setattr(vpn, "LOGIN_SECONDS", 1)
    with pytest.raises(GatewayError, match=r"The eduVPN sign-in failed: no sign-in within 0 minutes\. See "):
        vpn.login(settings, lambda text: None)
    assert "cancel" in fake_eduvpn.last.calls and fake_eduvpn.last.calls[-1] == "deregister"
    assert not (tmp_path / "private" / "eduvpn-wireguard.conf").exists()


def test_the_short_link_takes_any_free_port_when_its_own_is_taken(tmp_path, fake_eduvpn, monkeypatch):
    serve = vpn.serve_redirect

    def taken(port: int, url: str) -> Any:
        if port:
            raise OSError(98, "Address already in use")
        return serve(port, url)

    monkeypatch.setattr(vpn, "serve_redirect", taken)
    said: list[str] = []
    fake_eduvpn.told = said
    assert vpn.login(settings_of(tmp_path), said.append) == 2000000000.0
    fake = fake_eduvpn.last
    assert fake.redirect is not None and fake.redirect.headers["location"] == fake.url
    found = re.search(r"http://127\.0\.0\.1:(\d+)/", said[0])
    assert found is not None and int(found.group(1)) not in (fake.port, fake.port + 1)
    assert f"-L {found.group(1)}:127.0.0.1:{found.group(1)} " in said[0]
    monkeypatch.setattr(vpn, "serve_redirect", lambda port, url: taken(1, url))  # no port at all: the link is logged
    said.clear()
    assert vpn.login(settings_of(tmp_path), said.append) == 2000000000.0
    assert said[0].startswith("Could not serve the sign-in page here") and fake_eduvpn.last.url not in said[0]
    assert fake_eduvpn.last.url in (tmp_path / "private" / "eduvpn.log").read_text()


def test_the_librarys_log_stays_off_the_terminal(tmp_path, fake_eduvpn, capfd):
    def terminal(text: str) -> None:
        os.write(1, f"{text}\n".encode())  # as a print on a terminal does, which pytest's own print does not

    assert vpn.login(settings_of(tmp_path), terminal) == 2000000000.0
    out, err = capfd.readouterr()
    assert "Sign in to CERN's eduVPN in your browser" in out and "level=DEBUG" not in out + err
    terminal("after")  # the terminal is back
    assert capfd.readouterr().out == "after\n"


@pytest.fixture
def cern_hub(config_file, tmp_path, monkeypatch):
    """Return a hub whose workers are on a model of the gateway, which the crew file caps at three agents."""
    monkeypatch.delenv(gateway.KEY_ENV, raising=False)
    hub = make_swarm(
        config_file, tmp_path, monkeypatch, ROLES, {"worker": ("glm", 2)},
        crew={"models": ["local", {"model": "glm", "agents": 3}]},
        models={**BASE["models"], "glm": GLM}, cern={"private_dir": str(tmp_path / "private"), "proxy": ""},
    )  # fmt: skip
    yield hub
    hub.board.close()


def test_on_the_swarm_of_every_user_the_pool_says_which_pledged_models_can_be_used(config_file, tmp_path, monkeypatch):
    monkeypatch.delenv(gateway.KEY_ENV, raising=False)  # no key, nor a tunnel, on this machine: the daemon's
    hub = make_swarm(
        config_file, tmp_path, monkeypatch, ROLES, {"worker": ("glm", 2)},
        crew={"models": ["local", "claude", {"model": "glm", "agents": 3}]},
        models={**BASE["models"], "glm": GLM}, cern={"private_dir": str(tmp_path / "private"), "proxy": ""},
    )  # fmt: skip
    crew = hub.crew
    supply = {
        "glm": {"backend": "cern", "agents": 3, "users": ["bob"], "online": 3, "why": None},
        "claude": {"backend": "claude", "agents": 0, "users": [], "online": 0, "why": None},
    }
    monkeypatch.setattr(crew.executor, "supply", lambda: supply)  # as the daemon's pool says it
    described = crew.describe()
    assert "- glm (CERN AI Gateway, free; family glm)" in described  # bob's runner gives it, on his tunnel
    assert "glm 1 more agent(s)" in crew.room()
    assert "- claude (Claude, $1 and $5 per million tokens in and out, unusable now: nobody pledges it;" in described
    assert not any(found.startswith("claude") for found in crew.room())
    supply["glm"].update(online=0, why="The eduVPN tunnel to CERN does not run on this machine")
    assert "- glm (CERN AI Gateway, free, unusable now: The eduVPN tunnel to CERN does not run on" in crew.describe()
    assert not any(found.startswith("glm") for found in crew.room())
    supply["glm"]["why"] = None  # bob's runner is gone
    assert "unusable now: no runner of those who pledge it runs now" in crew.describe()
    hub.board.close()


def test_agents_on_the_gateway_work_only_while_it_can_be_used(cern_hub, tmp_path):
    crew = cern_hub.crew
    assert not crew.free("glm", "work")
    assert "- glm (CERN AI Gateway, free, unusable now: No CERN API key in" in crew.describe()
    assert not any(found.startswith("glm") for found in crew.room())
    task = add_task(cern_hub, "Find the NaN")
    crew.schedule()
    assert cern_hub.board.get_task(task)["status"] == "open"  # it waits for the key
    store_key(tmp_path)
    assert crew.free("glm", "work")
    assert (
        "- glm (CERN AI Gateway, free; family glm): effort none, low, high, else high; 2 of 3 agent(s)"
        in crew.describe()
    )
    assert "glm 1 more agent(s)" in crew.room()
    crew.schedule()
    assert cern_hub.board.get_task(task)["status"] == "working"
    agent = cern_hub.board.get_task(task)["assignee"]
    crew.meter(
        Actor(agent, "member"), cern_hub.board.get_task(task), 1, "glm", {"prompt_tokens": 50, "completion_tokens": 5}
    )
    assert [(row["tier"], row["calls"]) for row in cern_hub.board.spend()["by_tier"]] == [("cern", 1)]


def test_a_member_on_the_gateway_chats_with_it(config_file, tmp_path, monkeypatch):
    monkeypatch.delenv(gateway.KEY_ENV, raising=False)
    config = load_config(
        config_file(models={**BASE["models"], "glm": GLM}, cern={"private_dir": str(tmp_path / "private")})
    )
    run = Run.new("task", "read", tmp_path, "system")
    store = RunStore(tmp_path / "runs")
    with pytest.raises(GatewayError, match=r"No CERN API key"):
        member.connect(config, "glm", "low", run, store)
    store_key(tmp_path)
    with pytest.raises(GatewayError, match=r"tunnel to CERN does not run on this machine"):
        member.connect(config, "glm", "low", run, store)  # outside CERN: the tunnel first
    config.cern.proxy = ""
    client = member.connect(config, "glm", "low", run, store)
    assert isinstance(client, CernClient) and client.effort == "low"
    assert (run.host, run.model) == ("cern", "glm")


def test_a_member_that_cannot_reach_the_gateway_reports_and_its_task_goes_on(cern_hub, tmp_path, monkeypatch):
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="no ssh in tests"))
    monkeypatch.setattr(Hub, "meter", lambda hub: None)

    def unreachable(*args: Any) -> Any:
        raise GatewayError(gateway.UNREACHABLE)

    monkeypatch.setattr(member, "connect", unreachable)
    store_key(tmp_path)
    thread = threading.Thread(target=cern_hub.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not (cern_hub.directory / "hub.json").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        task = add_task(cern_hub, "Find where the loss becomes NaN")
        deadline = time.monotonic() + 5
        while cern_hub.board.get_task(task)["status"] != "working" and time.monotonic() < deadline:
            time.sleep(0.05)
        agent = cern_hub.board.get_task(task)["assignee"]
        port = json.loads((cern_hub.directory / "hub.json").read_text())["port"]
        client = HubClient(port, cern_hub.board.token(agent))
        assert member.work(cern_hub.config, cern_hub.directory, client, task, "glm") == 0
        done = cern_hub.board.get_task(task)
        assert done["status"] == "open" and done["attempts"] == 1  # blocked: another attempt goes on from it
        reports = [post for post in cern_hub.board.posts_of_task(task) if post["author"] == agent]
        assert len(reports) == 1 and reports[0]["body"].startswith("Stopped: The CERN AI Gateway does not answer")
    finally:
        cern_hub.stop()
        thread.join(timeout=15)


# The commands.


def cern_config(config_file, tmp_path, url: str = gateway.GATEWAY, **models: Any):
    """Return the path of a config with model glm of the gateway at `url`, and `models` more, on CERN's network."""
    settings = {"url": url, "private_dir": str(tmp_path / "private"), "proxy": ""}
    return config_file(models={**BASE["models"], "glm": GLM, **models}, cern=settings)


def test_cern_key_stores_the_key_unseen_where_only_you_read_it(config_file, tmp_path, monkeypatch, capsys):
    path = cern_config(config_file, tmp_path, team={**GLM, "key_file": "team.key"})
    config = ["cern", "--config", str(path)]
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{KEY}\n"))
    assert cli.main([*config, "key"]) == 0
    stored = tmp_path / "private" / "cern-api.key"
    assert stored.read_text() == f"{KEY}\n" and stat.S_IMODE(stored.stat().st_mode) == 0o600
    out = capsys.readouterr().out
    assert f"Stored in {stored}, which only you can read." in out and KEY not in out
    monkeypatch.setattr(sys, "stdin", io.StringIO("sk-team\n"))
    assert cli.main([*config, "key", "--model", "team"]) == 0
    assert (tmp_path / "private" / "team.key").read_text() == "sk-team\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO("two words\n"))
    assert cli.main([*config, "key"]) == 1
    assert "That is not an API key" in capsys.readouterr().err
    assert stored.read_text() == f"{KEY}\n"  # unchanged
    assert cli.main([*config, "key", "--model", "m"]) == 1
    assert "m is not a model of the CERN AI Gateway" in capsys.readouterr().err
    outside = cern_config(config_file, tmp_path, far={**GLM, "key_file": str(tmp_path / "far.key")})
    assert cli.main(["cern", "--config", str(outside), "key", "--model", "far"]) == 1
    assert "is outside the private folder" in capsys.readouterr().err


def test_cern_check_lists_the_models_of_each_key_and_tries_one(config_file, tmp_path, fake_gateway, capsys):
    missing = {**GLM, "id": "gone-x", "key_file": "team.key"}
    path = cern_config(config_file, tmp_path, fake_gateway.url, gone=missing)
    store_key(tmp_path)
    store_key(tmp_path, "team.key")
    assert cli.main(["cern", "--config", str(path), "check", "--chat", "glm"]) == 1
    out = capsys.readouterr().out
    assert f"key {tmp_path / 'private' / 'cern-api.key'}: the gateway offers it 2 model(s)" in out
    assert "  glm-x                            glm\n" in out
    assert "gone: gone-x is not among them, so its agents would fail" in out
    assert "glm at effort high: 'All done.' in " in out and "120 tokens in and 7 out, 11 characters of reasoning" in out
    assert "session" not in out  # no tunnel on CERN's network
    store_key(tmp_path, "team.key", "sk-wrong")
    path = cern_config(config_file, tmp_path, fake_gateway.url)
    assert cli.main(["cern", "--config", str(path), "check"]) == 0


def test_cern_vpn_status_says_what_to_do(config_file, tmp_path, capsys):
    path = config_file(cern={"private_dir": str(tmp_path / "private")})
    assert cli.main(["cern", "--config", str(path), "vpn", "status"]) == 1
    out = capsys.readouterr().out
    assert "session  none: sign in with `f9-ai cern vpn login`" in out
    assert "tunnel   not running on " in out and "gateway  does not answer" in out
    assert cli.main(["cern", "--config", str(path), "vpn", "up"]) == 1
    assert "No eduVPN session: sign in first" in capsys.readouterr().err
    assert cli.main(["cern", "--config", str(path), "vpn", "down"]) == 0
    assert "No tunnel ran on this machine." in capsys.readouterr().out


def test_cern_vpn_login_signs_in_and_starts_the_tunnel(config_file, tmp_path, fake_eduvpn, monkeypatch, capsys):
    fake = tmp_path / "wireproxy"
    fake.write_text(FAKE_WIREPROXY.format(python=sys.executable))
    fake.chmod(0o755)
    path = config_file(cern={"private_dir": str(tmp_path / "private"), "wireproxy": str(fake)})
    monkeypatch.setattr(vpn, "reachable", lambda settings: True)
    monkeypatch.setattr(fake_eduvpn, "get_expiry_times", lambda self: json.dumps({"end_time": time.time() + 3600}))
    try:
        assert cli.main(["cern", "--config", str(path), "vpn", "login"]) == 0
        out = capsys.readouterr().out
        assert "Sign in to CERN's eduVPN in your browser" in out and "Signed in: the session ends " in out
        assert "(+1.0 h)" in out and "Tunnel up on " in out and "and the gateway answers" in out
        assert cli.main(["cern", "--config", str(path), "vpn", "status"]) == 0
        assert "tunnel   running on " in capsys.readouterr().out
    finally:
        assert cli.main(["cern", "--config", str(path), "vpn", "down"]) == 0
    assert "Tunnel stopped." in capsys.readouterr().out


def test_a_run_reads_the_shared_sources_while_you_are_logged_in(config_file, tmp_path, fake_gateway, monkeypatch):
    path = cern_config(config_file, tmp_path, fake_gateway.url)
    store_key(tmp_path)
    assert cli.main(["run", "--config", str(path), "--model", "glm", "-m", "none", "Done?"]) == 0
    assert not fake_gateway.requests[-1].get("tools")  # not logged in: no tools in mode none
    monkeypatch.setattr(cli, "user_client", lambda config: object())  # logged in
    assert cli.main(["run", "--config", str(path), "--model", "glm", "-m", "none", "Done?"]) == 0
    names = {tool["function"]["name"] for tool in fake_gateway.requests[-1].get("tools") or []}
    shared = {"knowledge_search", "knowledge_read", "arxiv_search", *CODE_TOOLS}
    assert names == shared  # the knowledge base, arXiv and the code base, no board


def test_run_on_a_model_of_the_gateway(config_file, tmp_path, fake_gateway, capsys):
    path = cern_config(config_file, tmp_path, fake_gateway.url)
    store_key(tmp_path)
    assert cli.main(["run", "--config", str(path), "--model", "glm", "-m", "none", "--effort", "low", "Done?"]) == 0
    assert capsys.readouterr().out == "All done.\n"
    assert fake_gateway.requests[0]["reasoning_effort"] == "low"
    run = json.loads(next((tmp_path / "state" / "runs").glob("*.json")).read_text())
    assert (run["host"], run["model"], run["status"]) == ("cern", "glm", "done")
    with pytest.raises(SystemExit):
        cli.main(["run", "--config", str(path), "--model", "glm", "--effort", "max", "Done?"])
    assert "run.effort 'max' does not suit glm, which takes none, low, high" in capsys.readouterr().err
