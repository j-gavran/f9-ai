import http.server
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from test_allocations import pool  # noqa: F401  the fixture

from f9_ai.compute import remote
from f9_ai.compute.hosts import HostState, ServerState, host_report
from f9_ai.compute.speeds import Speeds, since_start, speed_between
from f9_ai.config import load_config
from f9_ai.swarm.pool import state_to_json

FRONT = Path(__file__).resolve().parents[1] / "f9_ai" / "web" / "front.html"

# What llama.cpp's server answers at /metrics with --metrics, in part.
METRICS = """# HELP llamacpp:prompt_tokens_total Number of prompt tokens processed, excluding cached tokens
# TYPE llamacpp:prompt_tokens_total counter
llamacpp:prompt_tokens_total 12000
llamacpp:prompt_tokens_cached_total 30000
llamacpp:prompt_seconds_total 5
llamacpp:tokens_predicted_total 4000
llamacpp:tokens_predicted_seconds_total 50
llamacpp:n_tokens_max 41000
llamacpp:spec_decode_num_draft_tokens_total 3000
llamacpp:spec_decode_num_accepted_tokens_total 1800
llamacpp:requests_processing 1
llamacpp:requests_deferred 0
llamacpp:spec_decode_num_accepted_tokens_per_pos_total{position="0"} 632
other_metric 7
"""


def reading(when: float, generated: float, generating: float, read: float = 0.0, reading: float = 0.0) -> dict:
    """Return counters as `remote.metrics` reads them, at `when`."""
    return {
        "time": when, "tokens_predicted_total": generated, "tokens_predicted_seconds_total": generating,
        "prompt_tokens_total": read, "prompt_seconds_total": reading, "prompt_tokens_cached_total": 0.0,
    }  # fmt: skip


def test_the_counters_of_a_llamacpp_server_are_read_from_its_metrics():
    found = remote.parse_metrics(METRICS)
    assert found is not None
    assert found["tokens_predicted_total"] == 4000 and found["prompt_tokens_cached_total"] == 30000
    assert found["requests_processing"] == 1 and "other_metric" not in found and len(found) == 10
    assert remote.parse_metrics("# nothing but comments\n") is None


class Answer(http.server.BaseHTTPRequestHandler):
    """A server at /metrics: with the text of METRICS, or 501 as llama.cpp's without --metrics."""

    enabled = True

    def do_GET(self) -> None:
        if not self.enabled:
            self.send_error(501, "This server does not support metrics endpoint.")
            return
        body = METRICS.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


class StrataAnswer(Answer):
    """Strata's server: JSON at /metrics, and llama.cpp's names at an address of their own."""

    def do_GET(self) -> None:
        if self.path == "/metrics/prometheus":
            super().do_GET()
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"live": {"state": "idle"}}')


def test_strata_s_metrics_are_read_where_it_gives_llamacpp_s_names():
    server = http.server.HTTPServer(("127.0.0.1", 0), StrataAnswer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        found = remote.metrics(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
    assert found is not None and found["tokens_predicted_total"] == 4000


@pytest.mark.parametrize("enabled", [True, False])
def test_a_server_without_metrics_gives_none(enabled):
    handler = type("Handler", (Answer,), {"enabled": enabled})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        before = time.time()
        found = remote.metrics(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
    if enabled:
        assert found is not None and found["tokens_predicted_total"] == 4000 and found["time"] >= before
    else:
        assert found is None


def test_what_a_server_did_between_two_readings_and_how_fast():
    before = reading(100.0, 1000, 20, read=5000, reading=2)
    after = {
        **reading(160.0, 1900, 30, read=29000, reading=12), "prompt_tokens_cached_total": 40000,
        "spec_decode_num_draft_tokens_total": 600, "spec_decode_num_accepted_tokens_total": 360,
    }  # fmt: skip
    assert speed_between(before, after) == {
        "since": 100.0, "until": 160.0, "generated": 900, "generation": 90.0, "read": 24000, "reading": 2400.0,
        "cached": 40000, "drafted": 600, "accepted": 360,
    }  # fmt: skip
    reading_only = speed_between(before, reading(160.0, 1000, 20, read=9000, reading=4))
    assert reading_only is not None and reading_only["generation"] is None and reading_only["reading"] == 2000
    assert speed_between(before, reading(160.0, 1000, 20, read=5000, reading=2)) is None  # it did nothing
    assert speed_between(before, reading(160.0, 50, 1)) is None  # it restarted: its counters went back
    assert speed_between(before, reading(100.0, 1900, 30)) is None  # no time between them


def test_a_server_keeps_its_latest_speed_while_it_idles_and_a_late_probe_changes_nothing():
    speeds = Speeds()
    speeds.observe("pc18", "m", reading(100.0, 0, 0))
    assert speeds.latest == {}  # one reading: no interval yet
    speeds.observe("pc18", "m", reading(160.0, 900, 10))
    worked = speeds.latest[("pc18", "m")]
    assert worked["generation"] == 90.0 and worked["until"] == 160.0
    speeds.observe("pc18", "m", reading(220.0, 900, 10))  # idle since
    assert speeds.latest[("pc18", "m")] == worked
    speeds.observe("pc18", "m", reading(130.0, 400, 5))  # read before the latest, come late
    assert speeds.readings[("pc18", "m")]["time"] == 220.0 and speeds.latest[("pc18", "m")] == worked
    speeds.observe("pc18", "m", reading(280.0, 1500, 16))
    assert speeds.latest[("pc18", "m")]["generation"] == 100.0  # 600 tokens in 6 s


def test_what_a_server_did_since_it_started_in_a_few_words():
    found = remote.parse_metrics(METRICS)
    assert found is not None
    assert since_start(found) == (
        "4000 tokens generated at 80 tok/s, 12000 prompt tokens read at 2400 tok/s, 60 % of the drafted tokens "
        "accepted, since it started"
    )
    assert since_start({"time": 1.0, "tokens_predicted_total": 0.0}) == "no request yet"


def test_the_pool_gives_each_server_the_speed_its_probes_saw_and_the_compute_page_shows_it(
    pool,  # noqa: F811  the fixture
    config_file,
):
    hosts = load_config(config_file()).make_hosts()
    [token] = pool.runners

    def probe(counters: dict | None) -> None:
        states = [HostState(servers={"m": ServerState(healthy=True, metrics=counters)}), HostState()]
        pool.poll(token, {"probe": [state_to_json(state) for state in states], "hosts": ["a", "b"]}, 0)

    probe(reading(100.0, 1000, 20))
    [first, _] = pool.states(hosts)
    assert first.servers["m"].speed is None and first.servers["m"].metrics is not None
    probe(reading(160.0, 1900, 30))
    probe(None)  # a runner of a remote.py before the counters
    [state, other] = pool.states(hosts)
    assert state.servers["m"].speed is not None and state.servers["m"].speed["generation"] == 90.0
    report = host_report(hosts, [state, other])
    [served] = [server for server in report[0]["servers"] if server["name"] == "m"]
    assert served["speed"]["generated"] == 900 and served["metrics"] is None  # the latest probe's, without counters
    lines = HostState(servers={"m": ServerState(healthy=True, metrics=reading(1.0, 4000, 50))}).details(
        [hosts[0].servers["m"].model], 1000
    )
    assert "  speed        4000 tokens generated at 80 tok/s, since it started" in lines


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_compute_page_shows_how_fast_each_server_works(tmp_path):
    page = FRONT.read_text()
    part = (
        page[page.index("const esc = ") : page.index("\n", page.index("const esc = "))]
        + page[page.index("function compact(") : page.index("function dollars(")]
        + page[page.index("function clockText(") : page.index("// The time of a moment to come")]
        + page[page.index("const SPEED_RECENT") : page.index("function hostDetails(")]
    )
    now = time.time()
    counters = {
        "tokens_predicted_total": 4000, "tokens_predicted_seconds_total": 50, "prompt_tokens_total": 12000,
        "prompt_seconds_total": 5, "prompt_tokens_cached_total": 30000, "n_tokens_max": 41000,
        "spec_decode_num_draft_tokens_total": 3000, "spec_decode_num_accepted_tokens_total": 1800,
        "requests_deferred": 2,
    }  # fmt: skip
    speed = {
        "since": now - 70, "until": now - 10, "generated": 900, "generation": 90.4, "read": 24000, "reading": 2400,
        "cached": 0, "drafted": 600, "accepted": 360,
    }  # fmt: skip
    servers = {
        "working": {"healthy": True, "metrics": counters, "speed": speed},
        "idle": {"healthy": True, "metrics": counters, "speed": {**speed, "until": now - 3600}},
        "bare": {"healthy": True, "metrics": None, "speed": None},
    }
    script = tmp_path / "speed.js"
    script.write_text(
        part
        + f"const servers = {json.dumps(servers)};\n"
        + "process.stdout.write(JSON.stringify(Object.fromEntries(Object.entries(servers).map(([name, server]) =>"
        + " [name, {now: speedNow(server), lines: speedLines(server)}]))));\n"
    )
    found = json.loads(
        subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60).stdout
    )
    assert found["working"]["now"] == ", 90 tok/s" and found["idle"]["now"] == ""  # only while recent
    lines = found["working"]["lines"]
    assert (
        ": generated 900 tokens at 90 tok/s a request; read 24.0K prompt tokens at 2,400 tok/s; 60 % of its " in lines
    )
    assert (
        "since it started: generated 4,000 tokens at 80 tok/s a request; read 12.0K prompt tokens at 2,400 tok/s and "
        "took 30.0K from its cache; 60 % of its drafted tokens accepted; its longest request 41.0K tokens; 2 request(s) "
        "waiting for a slot"
    ) in lines
    assert found["bare"] == {"now": "", "lines": ""}  # a server without --metrics says nothing of it
