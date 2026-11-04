"""A local web page that shows the GPU hosts and your agent runs, live.

The server binds to 127.0.0.1 only. Other users of the same machine can reach that address too, and run
transcripts contain code, so every request must carry the random token printed at start.
"""

import json
import os
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from local_agents.agent import preview
from local_agents.hosts import Host, host_report, probe_all
from local_agents.log import logger
from local_agents.runs import Run, RunStore
from local_agents.tools import truncate

PAGE = Path(__file__).with_name("monitor.html")
RUN_ID = re.compile(r"^[\w.-]+$")
MAX_SHOWN = 6000  # chars of a tool output or reasoning sent to the page
MAX_RUNS = 50


@dataclass
class MonitorConfig:
    """Settings of the monitor page, from the `monitor` section of the config."""

    port: int = 8765  # a free port is used instead when this one is taken
    runs_refresh: float = 3.0  # seconds between updates of the runs in the page
    hosts_refresh: float = 15.0  # seconds between host probes, shared by every open page
    host_refresh: float = 5.0  # seconds between updates of an open host panel

    def __post_init__(self) -> None:
        self.port = int(self.port)
        self.runs_refresh = float(self.runs_refresh)
        self.hosts_refresh = float(self.hosts_refresh)
        self.host_refresh = float(self.host_refresh)
        if not 0 <= self.port < 65536:
            raise ValueError(f"monitor.port {self.port} is not a valid port.")
        if min(self.runs_refresh, self.hosts_refresh, self.host_refresh) <= 0:
            raise ValueError("monitor.runs_refresh, hosts_refresh and host_refresh must be positive.")


def run_status(run: Run) -> str:
    """Return the status to show, with `lost` for a run whose process died on this machine."""
    if run.status != "running" or run.client != socket.gethostname() or not run.pid:
        return run.status
    try:
        os.kill(run.pid, 0)
    except (ProcessLookupError, PermissionError):  # PermissionError: the pid was reused by another user
        return "lost"
    return run.status


def last_action(run: Run) -> str:
    """Return what the run did last, in a few words."""
    for message in reversed(run.messages):
        if message["role"] == "assistant":
            calls = message.get("tool_calls") or []
            if not calls:
                return "final report"
            function = calls[-1]["function"]
            return f"{function['name']}({preview(function['arguments'])})"
        if message["role"] == "user":
            return "waiting for the model"
    return ""


def run_summary(run: Run, updated: float) -> dict[str, Any]:
    """Return the fields of the runs table."""
    task = run.task.splitlines()[0][:200] if run.task else ""
    return {
        "id": run.id,
        "task": task,
        "status": run_status(run),
        "host": run.host,
        "mode": run.mode,
        "turns": run.turns,
        "max_turns": run.max_turns,
        "elapsed_s": run.elapsed_s,
        "updated": updated,
        "last_action": last_action(run),
    }


def run_events(run: Run) -> list[dict[str, Any]]:
    """Return the transcript as events for the timeline: tasks, model turns and tool outputs."""
    names = {}
    events: list[dict[str, Any]] = []
    turn = 0
    for message in run.messages[1:]:  # the system prompt is the same for every run
        role = message["role"]
        if role == "user":
            events.append({"kind": "user", "text": message["content"]})
        elif role == "assistant":
            turn += 1
            calls = []
            for call in message.get("tool_calls") or []:
                names[call["id"]] = call["function"]["name"]
                calls.append({"name": call["function"]["name"], "preview": preview(call["function"]["arguments"])})
            reasoning = truncate(message.get("reasoning_content") or "", MAX_SHOWN)
            events.append(
                {"kind": "assistant", "turn": turn, "text": message["content"], "reasoning": reasoning, "calls": calls}
            )
        elif role == "tool":
            output = message["content"]
            name = names.get(message["tool_call_id"], "tool")
            events.append({"kind": "tool", "name": name, "output": truncate(output, MAX_SHOWN), "length": len(output)})
    return events


class Monitor:
    """Serve the page and its JSON API for the hosts and runs in `config` and `store`."""

    def __init__(self, hosts: list[Host], store: RunStore, config: MonitorConfig) -> None:
        self.hosts = hosts
        self.store = store
        self.config = config
        self.token = secrets.token_urlsafe(16)
        self._hosts_lock = threading.Lock()
        self._hosts_report: list[dict[str, Any]] = []
        self._hosts_time = 0.0
        self._host_details: dict[str, tuple[float, dict[str, Any]]] = {}

    def page(self) -> bytes:
        """Return the HTML page with the refresh intervals filled in."""
        html = PAGE.read_text()
        html = html.replace("{{runs_refresh}}", str(self.config.runs_refresh))
        html = html.replace("{{host_refresh}}", str(self.config.host_refresh))
        return html.replace("{{hosts_refresh}}", str(self.config.hosts_refresh)).encode()

    def hosts_report(self) -> list[dict[str, Any]]:
        """Return the host report, probing again only when the cached one is older than `hosts_refresh`."""
        with self._hosts_lock:  # one probe at a time, however many pages are open
            if time.monotonic() - self._hosts_time > self.config.hosts_refresh:
                self._hosts_report = host_report(self.hosts, probe_all(self.hosts))
                self._hosts_time = time.monotonic()
            return self._hosts_report

    def host(self, name: str) -> dict[str, Any] | None:
        """Return what host `name` is doing now, or None when there is no such host."""
        found = None
        for host in self.hosts:
            if host.name == name:
                found = host
        if found is None:
            return None
        with self._hosts_lock:
            cached = self._host_details.get(name)
            if cached is not None and time.monotonic() - cached[0] < self.config.host_refresh:
                return cached[1]
            detail = host_report([found], [found.probe(with_log=True)])[0]
            self._host_details[name] = (time.monotonic(), detail)
            return detail

    def runs(self) -> list[dict[str, Any]]:
        """Return the summaries of the most recent runs, newest first."""
        summaries = []
        for path in sorted(self.store.directory.glob("*.json"), reverse=True)[:MAX_RUNS]:
            try:
                run = self.store.load(str(path))
            except (OSError, ValueError, TypeError) as e:  # one unreadable run must not hide the others
                logger.debug(f"monitor: skipping {path.name}: {e}")
                continue
            summaries.append(run_summary(run, path.stat().st_mtime))
        return summaries

    def run(self, run_id: str) -> dict[str, Any] | None:
        """Return the details and timeline of run `run_id`, or None when there is no such run."""
        path = self.store.directory / f"{run_id}.json"
        if not RUN_ID.match(run_id) or not path.is_file():
            return None
        run = self.store.load(str(path))
        detail = {
            "id": run.id,
            "status": run_status(run),
            "host": run.host,
            "mode": run.mode,
            "model": Path(run.model).name,
            "workdir": run.workdir,
            "turns": run.turns,
            "max_turns": run.max_turns,
            "tool_calls": run.tool_calls,
            "completion_tokens": run.completion_tokens,
            "files_changed": run.files_changed,
            "error": run.error,
        }
        return {**detail, "events": run_events(run)}

    def serve(self) -> None:
        """Serve until interrupted."""
        try:
            server = MonitorServer(("127.0.0.1", self.config.port), self)
        except OSError:
            logger.info(f"Port {self.config.port} is taken, using a free one")
            server = MonitorServer(("127.0.0.1", 0), self)
        port = server.server_address[1]
        logger.info(f"Monitor on http://127.0.0.1:{port}/?token={self.token}")
        logger.info(f"From another machine: ssh -L {port}:127.0.0.1:{port} {socket.gethostname()}, then open the URL")
        try:
            server.serve_forever()
        finally:
            server.server_close()


class MonitorServer(ThreadingHTTPServer):
    """HTTP server that hands requests to a `Monitor`."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], monitor: Monitor) -> None:
        super().__init__(address, MonitorHandler)
        self.monitor = monitor


class MonitorHandler(BaseHTTPRequestHandler):
    """Answer the page and the JSON API, for requests that carry the token."""

    server: MonitorServer

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        monitor = self.server.monitor
        token = parse_qs(url.query).get("token", [""])[0]
        if not secrets.compare_digest(token, monitor.token):
            self._send(403, b"Forbidden: open the URL with the token that local-agent --monitor printed.", "text/plain")
            return
        if url.path == "/":
            self._send(200, monitor.page(), "text/html; charset=utf-8")
        elif url.path == "/api/hosts":
            self._json(monitor.hosts_report())
        elif url.path.startswith("/api/hosts/"):
            host = monitor.host(url.path.removeprefix("/api/hosts/"))
            if host is None:
                self._send(404, b"No such host.", "text/plain")
            else:
                self._json(host)
        elif url.path == "/api/runs":
            self._json(monitor.runs())
        elif url.path.startswith("/api/runs/"):
            detail = monitor.run(url.path.removeprefix("/api/runs/"))
            if detail is None:
                self._send(404, b"No such run.", "text/plain")
            else:
                self._json(detail)
        else:
            self._send(404, b"Not found.", "text/plain")

    def _json(self, data: Any) -> None:
        self._send(200, json.dumps(data).encode(), "application/json")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  the signature of the base class
        logger.debug(f"monitor: {format % args}")
