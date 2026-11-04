import json
import os
import socket
import subprocess
import threading

import httpx
import pytest
import yaml

from local_agents import hosts
from local_agents.config import load_config
from local_agents.hosts import GpuInfo, Host, HostState, SlotState
from local_agents.monitor import Monitor, MonitorConfig, MonitorServer
from local_agents.runs import Run, RunStore

CONFIG = {
    "server": {"binary": "/opt/llama-server", "model": "/m.gguf", "args": []},
    "hosts": [{"name": "a", "ssh": "a.example"}],
}


def make_run(store: RunStore, run_id: str, status: str, pid: int = 0) -> Run:
    run = Run(id=run_id, created="", mode="full", workdir="/w", host="a", status=status, messages=[])
    run.messages = [
        {"role": "system", "content": "prompt"},
        {"role": "user", "content": "Fix the tests.\nMore detail."},
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": "look first",
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": '{"command": "pytest"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "[exit code 0]\n3 passed"},
    ]
    if status == "done":
        run.messages.append({"role": "assistant", "content": "All fixed."})
    run.turns = 2
    run.max_turns = 40
    run.client = socket.gethostname()
    run.pid = pid
    store.save(run)
    return run


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    probes = []

    def probe(host: Host, with_log: bool = False) -> HostState:
        probes.append((host.name, with_log))
        slots = [SlotState(0, True, 5, 131072, 900, 900, 0, 40)]
        log = ["server log line"] if with_log else []
        return HostState(
            healthy=True,
            gpus=[GpuInfo(0, "RTX", 900, 24564, 7)],
            logged_in=["anja"],
            clients=["jang"],
            slots=slots,
            log=log,
        )

    monkeypatch.setattr(hosts.Host, "probe", probe)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({**CONFIG, "state_dir": str(tmp_path / "state")}))
    config = load_config(path)
    store = RunStore(config.state_dir / "runs")
    host_list = [Host(config.hosts[0], config.ssh_options, config.state_dir)]
    monitor = Monitor(host_list, store, MonitorConfig(port=0, runs_refresh=2, hosts_refresh=60))
    server = MonitorServer(("127.0.0.1", 0), monitor)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monitor.base = f"http://127.0.0.1:{server.server_address[1]}"
    monitor.probes = probes
    yield monitor
    server.shutdown()
    server.server_close()


def get(monitor, path: str, auth: str | None = None) -> tuple[int, bytes]:
    key = monitor.token if auth is None else auth
    response = httpx.get(f"{monitor.base}{path}", params={"token": key}, timeout=10)
    return response.status_code, response.content


def test_every_request_needs_the_token(monitor):
    assert get(monitor, "/", auth="wrong")[0] == 403
    assert get(monitor, "/api/runs", auth="")[0] == 403
    status, body = get(monitor, "/")
    assert status == 200
    assert b"<title>Local agents</title>" in body
    assert b"{{" not in body
    assert b"const RUNS_EVERY = 2.0 * 1000;" in body


def test_runs_show_status_last_action_and_lost_processes(monitor):
    store = monitor.store
    dead = subprocess.Popen(["true"])
    dead.wait()
    make_run(store, "20261104-100000-done", "done")
    make_run(store, "20261104-110000-lost", "running", pid=dead.pid)
    make_run(store, "20261104-120000-alive", "running", pid=os.getpid())

    status, body = get(monitor, "/api/runs")
    runs = json.loads(body)
    assert status == 200
    assert [(run["id"], run["status"]) for run in runs] == [
        ("20261104-120000-alive", "running"),
        ("20261104-110000-lost", "lost"),
        ("20261104-100000-done", "done"),
    ]
    assert runs[0]["task"] == "Fix the tests."
    assert (runs[0]["turns"], runs[0]["max_turns"]) == (2, 40)
    assert runs[0]["last_action"] == "bash(command='pytest')"
    assert runs[2]["last_action"] == "final report"


def test_run_detail_is_a_timeline(monitor):
    make_run(monitor.store, "20261104-100000-done", "done")
    status, body = get(monitor, "/api/runs/20261104-100000-done")
    detail = json.loads(body)
    assert status == 200
    assert [event["kind"] for event in detail["events"]] == ["user", "assistant", "tool", "assistant"]
    assert detail["events"][1]["calls"] == [{"name": "bash", "preview": "command='pytest'"}]
    assert detail["events"][1]["reasoning"] == "look first"
    assert detail["events"][2] == {"kind": "tool", "name": "bash", "output": "[exit code 0]\n3 passed", "length": 22}
    assert detail["events"][3]["text"] == "All fixed."
    assert get(monitor, "/api/runs/nope")[0] == 404
    assert get(monitor, "/api/runs/..%2F..%2Fetc")[0] == 404
    assert get(monitor, "/elsewhere")[0] == 404


def test_hosts_are_probed_once_per_refresh_interval(monitor):
    for _ in range(3):
        status, body = get(monitor, "/api/hosts")
        assert status == 200
    report = json.loads(body)
    assert monitor.probes == [("a", False)]
    assert report[0]["name"] == "a"
    assert report[0]["usable"] is True
    assert report[0]["gpus"][0]["utilization"] == 7
    assert report[0]["logged_in"] == ["anja"]


def test_host_panel_shows_activity_and_log(monitor):
    status, body = get(monitor, "/api/hosts/a")
    host = json.loads(body)
    assert status == 200
    assert host["slot_activity"] == ["generating, 40 tokens so far, after a 900-token prompt"]
    assert host["clients"] == ["jang"]
    assert host["log"] == ["server log line"]
    get(monitor, "/api/hosts/a")  # within host_refresh, served from the cache
    assert monitor.probes == [("a", True)]
    assert get(monitor, "/api/hosts/nope")[0] == 404


def test_an_unreadable_run_does_not_hide_the_others(monitor):
    make_run(monitor.store, "20261104-100000-done", "done")
    (monitor.store.directory / "20261104-110000-broken.json").write_text("{not json")
    status, body = get(monitor, "/api/runs")
    assert status == 200
    assert [run["id"] for run in json.loads(body)] == ["20261104-100000-done"]
