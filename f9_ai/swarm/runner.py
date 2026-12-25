"""The runner of a user: it gives F9 AI what the user pledged, and runs the work the daemon hands it.

What you pledge, you set with `f9-ai login` or on the website, by clicking your name; the runner gives it while it
runs, and a change counts at once.

It runs as you, with your Kerberos ticket, your Claude login and your CERN key:
- the agents of tasks from any subforum, on the models you pledged and on the GPU pcs, which F9 pledges;
- the Admin's sessions of your own subforums;
- probes of the GPU pcs, when the daemon asks;
- readings of what your Claude login used of its quota, while you pledge Claude: see `quota`.

The processes it starts reach the daemon through it: it serves the daemon's API on 127.0.0.1 and passes each call
on. A task from another user's subforum, or from one of yours opened without a folder, runs its commands in a
sandbox that sees its work, not your home. It also brings the branches of your subforums into the checkouts they
were copied from.

    python -m f9_ai.swarm.runner [CONFIG]        # `f9-ai runner start` runs it in the background
"""

import base64
import contextlib
import getpass
import importlib.util
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import FrameType
from typing import Any

import httpx

from f9_ai.agents.claude import ClaudeModel
from f9_ai.agents.sandbox import HIDE_VARIABLE, SANDBOX_VARIABLE
from f9_ai.atlas.search import AtlasTools, McpError
from f9_ai.cds import has_ticket
from f9_ai.cds import renew as renew_ticket
from f9_ai.cern import vpn
from f9_ai.cern.gateway import CernModel, GatewayError, proxy_url, ready
from f9_ai.compute.docling import markdown
from f9_ai.compute.embed import embed, embedding_model, find_servers, rerank, reranking_model
from f9_ai.compute.hosts import HostUnavailable, probe_all
from f9_ai.config import Config, config_path, load_config
from f9_ai.gitlab import GitLabError, GitLabTools
from f9_ai.log import logger, setup_logging
from f9_ai.review import packages, share
from f9_ai.review.copies import ACTION as REVIEW_COPIES
from f9_ai.review.copies import make_review
from f9_ai.swarm import copies, forums
from f9_ai.swarm.cds import CdsError, CdsSession, CdsTools
from f9_ai.swarm.client import API_VARIABLE, HubError
from f9_ai.swarm.codebase import CODE, run_job
from f9_ai.swarm.endpoint import Endpoint, answer, open_endpoint
from f9_ai.swarm.executor import NOT_STARTED, LocalExecutor
from f9_ai.swarm.indico import IndicoError, IndicoTools
from f9_ai.swarm.indico import get as indico_get
from f9_ai.swarm.knowledge import CDS_HOSTS, KnowledgeError, Page, fetch, short_hash
from f9_ai.swarm.link import FORUM_HEADER, DaemonLink, prepare_shared, user_token
from f9_ai.swarm.pool import (
    ATLAS,
    CDS,
    DOCLING,
    GITLAB,
    INDICO,
    LOCAL,
    PART_BYTES,
    RERANK,
    TUNNEL,
    embeds,
    pledge_text,
    state_to_json,
)
from f9_ai.swarm.quota import LIMIT_EXIT, QuotaReader, told
from f9_ai.swarm.subagents import GPU_VARIABLE, KEEP_SECONDS, KEEP_VARIABLE, REVIEW_VARIABLE
from f9_ai.swarm.translate import usage_of

RESULT_BYTES = 3_000_000  # of a result a poll brings: with the rest of the poll, within the daemon's BODY_LIMIT
# The longest path of a task's scratch, its TMPDIR: Claude Code's sandbox makes its sockets there, such as
# claude-socks-<16 hex digits>.sock, and the path of a socket holds 107 characters at most.
SCRATCH_CHARS = 72
SCRATCH = "/tmp/f9-ai-{user}/scratch"  # noqa: S108  the folder of the scratches: per user, on local disk
READY_SECONDS = 120.0  # how often the runner says again what is ready
RENEW_SECONDS = 3600.0  # how often it renews your Kerberos ticket and AFS token, see renew_login
RENEW_COMMANDS = (("kinit", "-R"), ("aklog",))  # the ticket, then an AFS token with it
RENEW_TIMEOUT = 30.0  # seconds each of them may take
ANSWER_SECONDS = 5.0  # how long the CERN AI Gateway may take to answer the runner's check that the way is open
NO_ANSWER = (
    "The CERN AI Gateway does not answer through the eduVPN tunnel, whose session CERN may have dropped: sign in "
    "again with `f9-ai cern vpn login`."
)
SYNC_SECONDS = 60.0  # how often it brings the branches of your subforums into your checkouts
BUSY_WAIT = 5.0  # seconds a poll waits while processes run, so their ends are told soon
RETRY_SECONDS = 5.0  # how long the runner waits for a daemon that does not answer before it polls again
RELAY_BYTES = 16_384  # a relayed answer goes back in batches of this many bytes at most
RELAY_SECONDS = 0.2  # or of what came in this long


def claude_login(command: str) -> str | None:
    """Return why Claude Code cannot run on your account here, None when it can: its command, and its login, a key
    in the environment or the credentials of `claude` and /login, where Claude Code keeps them.
    """
    if shutil.which(command) is None:
        return f"no `{command}` command here"
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return None
    folder = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    if (folder / ".credentials.json").is_file():
        return None
    return f"Claude Code is not logged in here ({folder}): run `claude` and /login"


def renew_login() -> str | None:
    """Renew your Kerberos ticket and take a new AFS token with it, with RENEW_COMMANDS, and return why not, None when
    done. A ticket lasts a day and may be renewed for a week after your `kinit`: renewed, it keeps the runner's way to
    the GPU pcs, and to your AFS home with your `claude` and tokens, that week long. A command not here, such as
    aklog on a machine without AFS, is left out.
    """
    for command in RENEW_COMMANDS:
        if shutil.which(command[0]) is None:
            continue
        line = " ".join(command)
        try:
            done = subprocess.run(list(command), capture_output=True, text=True, timeout=RENEW_TIMEOUT, check=False)
        except subprocess.TimeoutExpired:
            return f"`{line}` took more than {RENEW_TIMEOUT:g} s"
        if done.returncode != 0:
            said = (done.stderr or done.stdout).strip().splitlines()
            return f"`{line}` failed" + (f": {said[-1]}" if said else f" with code {done.returncode}")
    return None


def readiness(config: Config) -> dict[str, str | None]:
    """Return why each Claude and CERN model, the GPU pcs (LOCAL), ATLAS Search (ATLAS), Indico as you (INDICO),
    GitLab as you (GITLAB), CDS as you (CDS), Docling (DOCLING), reranking (RERANK) and the way to CERN (TUNNEL)
    cannot be used from here now; None when they can. The daemon counts what you pledge of those that are ready.
    """
    found: dict[str, str | None] = {}
    answer: list[str | None] = []  # whether the gateway answers, asked once for every CERN model
    for name, model in config.models.items():
        if isinstance(model, ClaudeModel):
            found[name] = claude_login(config.claude.command)
        elif isinstance(model, CernModel):
            why = ready(config.cern, model)
            if why is None:  # a key and a tunnel: the gateway answers through it unless its session was dropped
                if not answer:
                    answer.append(None if vpn.reachable(config.cern, ANSWER_SECONDS) else NO_ANSWER)
                why = answer[0]
            found[name] = why
    kerberos = subprocess.run(["klist", "-s"], capture_output=True, check=False).returncode == 0
    found[LOCAL] = None if kerberos else "no Kerberos ticket to reach the GPU pcs: run kinit"
    has = config.atlas.token(config.cern.private()) is not None
    found[ATLAS] = None if has else "no token of ATLAS Search: `f9-ai login` adds it"
    has = config.indico.token(config.cern.private()) is not None
    found[INDICO] = None if has else "no Indico API token: `f9-ai login` adds it"
    has = config.gitlab.token(config.cern.private()) is not None
    found[GITLAB] = None if has else "no GitLab token: `f9-ai login` adds it"
    found[DOCLING] = None if importlib.util.find_spec("docling") else "Docling is not installed: `uv sync` adds it"
    found[RERANK] = None if reranking_model(config.models) else "the config has no reranking model"
    embedder = embedding_model(config.models)
    if embedder is not None:  # by its name: one that read the config before a change of the model embeds with another
        found[embeds(embedder.name)] = None
    code = (
        "no git here"
        if shutil.which("git") is None
        else ""
        if config.swarm.code_dir
        else "the config has no swarm.code_dir"
    )
    found[CODE] = code or None  # it clones and updates the code base's repositories, with git and its user's ssh key
    try:
        proxy_url(config.cern)  # the tunnel runs here, of a session not over; or this machine is at CERN
        found[TUNNEL] = None
    except GatewayError as e:
        found[TUNNEL] = str(e)
    ticket = config.cds.ticket_path(config.cern.private())
    if not os.path.isfile(ticket):
        found[CDS] = "no CERN login for CDS: `f9-ai login` adds it"
    elif not has_ticket(ticket):
        found[CDS] = "your CERN login for CDS ended: `f9-ai login` renews it"
    else:
        found[CDS] = f"no way to CERN for CDS: {found[TUNNEL]}" if found[TUNNEL] else None
    return found


def cern_session_ends(config: Config) -> float | None:
    """Return when the eduVPN session to CERN of your last sign-in ends, None before the first: the website warns you
    before it does.
    """
    found = vpn.session(config.cern)
    return None if found is None else float(found["ends"])


class Proxy(ThreadingHTTPServer):
    """The daemon's API on 127.0.0.1 of this machine, for the processes the runner starts."""

    daemon_threads = True

    def __init__(self, link: DaemonLink) -> None:
        super().__init__(("127.0.0.1", 0), ProxyHandler)
        self.link = link


class ProxyHandler(BaseHTTPRequestHandler):
    """Pass each call on to the daemon, and its answer back."""

    protocol_version = "HTTP/1.1"
    timeout = 300
    server: Proxy

    def _forward(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        names = ("Authorization", "Content-Type", FORUM_HEADER)
        headers = {name: str(self.headers[name]) for name in names if self.headers.get(name)}
        try:
            response = self.server.link.forward(method, self.path, headers, body)
            status, content = response.status_code, response.content
            kind = response.headers.get("Content-Type", "application/json")
        except HubError as e:
            status, content, kind = 502, json.dumps({"error": str(e)}).encode(), "application/json"
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            logger.debug(f"proxy: the process that asked {self.path} is gone before its answer")

    def do_GET(self) -> None:
        self._forward("GET")

    def do_POST(self) -> None:
        self._forward("POST")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  the signature of the base class
        logger.debug(f"proxy: {format % args}")


class Runner:
    """A runner of the user it runs as, linked to the daemon by `link` and signed in with `token`."""

    def __init__(self, config: Config, link: DaemonLink, token: str, state: Path | None = None) -> None:
        self.config = config
        self.link = link
        self.token = token
        self.state = state  # the file that says it runs, with its pid
        self.user = getpass.getuser()
        self.host = socket.gethostname()
        self.executor = LocalExecutor()
        self.scratch = Path(SCRATCH.format(user=self.user))
        self.copies: dict[str, Path] = {}  # those of the agents of reviews that run, by key
        self.lasting: set[str] = set()  # of them, those that stay after their agent's end, until the daemon drops them
        self.forums = Path(config.daemon.forums)
        self.exits: dict[str, int] = {}
        self.results: dict[str, list[Any]] = {}
        self.probed: tuple[list[dict[str, Any]], list[str]] | None = None
        self.making: set[str] = set()  # the folders of new subforums it makes, by job
        self.runner = ""  # its token with the daemon
        self.proxy: Proxy | None = None
        self.endpoint: Endpoint | None = None  # F9 AI's models behind OpenAI's and Anthropic's APIs, for you
        self.pcs_out: dict[str, Any] = {}  # the pcs out of models now, as the daemon's last answer says
        self.found_servers = False  # whether it looked for the servers of searches, once the pcs out are known
        self.restarting = False  # a master asked it to restart: it starts again once stopped
        self.quota = QuotaReader()  # what your Claude login used of its quota
        self.read_quota = False  # whether the daemon asks for it: while you pledge Claude
        self.limits: dict[str, dict[str, Any]] = {}  # the usage limits the processes that ended met, by key, to tell
        self._lock = threading.Lock()
        self._atlas: AtlasTools | None = (
            None  # a session with ATLAS Search, with this user's token, kept for the next call
        )
        self._atlas_lock = threading.Lock()
        # This user's session of CDS, signed in with the ticket of their CERN account at its first call, the way to
        # CERN of this machine.
        self.cds = CdsSession(config.cds, config.cds.ticket_path(config.cern.private()), lambda: proxy_url(config.cern))
        self._stopping = threading.Event()
        self._probing = False
        self._ready_at = 0.0
        self._synced = 0.0
        self._given = 0.0  # when it last gave work back into the folders it came from
        self._renewed = 0.0  # when it last renewed your Kerberos ticket and AFS token

    @property
    def api(self) -> str:
        """Return the URL of the API for the processes it starts."""
        if self.proxy is None:
            raise RuntimeError("The runner's proxy does not run.")
        return f"http://127.0.0.1:{self.proxy.server_address[1]}"

    def hello(self) -> None:
        """Sign the runner in with the daemon, which gives F9 AI your pledge."""
        answer = self.link.call(
            "POST",
            "/runner/hello",
            self.token,
            {
                "host": self.host, "ready": readiness(self.config), "cern_ends": cern_session_ends(self.config),
                "restarts": True,  # it restarts itself when a master asks
            },
        )  # fmt: skip
        self.runner = str(answer["runner"])
        self.forums = Path(str(answer.get("forums") or self.forums))
        self._ready_at = time.time()
        pledge = answer.get("pledge") or {}
        given = pledge_text({"quota_pct": float(pledge.get("quota_pct") or 0), "cern": bool(pledge.get("cern"))})
        logger.info(f"Signed in with F9 AI, giving {given}: your pledge")

    def lease(self, model: str) -> dict[str, Any]:
        """Ask the daemon's pool for a lease of a slot of local `model`, for a request of your endpoint: in your fair
        share, or how long to wait.
        """
        return dict(self.link.call("POST", "/runner/lease", self.runner, {"model": model}))

    def release(self, key: str) -> None:
        """Give lease `key` back to the daemon's pool: its request is over."""
        self.link.call("POST", "/runner/release", self.runner, {"lease": key})

    def route(self, model: str) -> dict[str, Any]:
        """Ask the daemon's pool where a request of your session to CERN `model` runs: on your own key, on a
        pledger's, with a lease, or how long to wait for your turn.
        """
        return dict(self.link.call("POST", "/runner/route", self.runner, {"model": model}))

    @contextmanager
    def relay(
        self, lease: str, model: str, path: str, request: dict[str, Any], client: str, metered: bool = False
    ) -> Iterator[tuple[int, str, Iterator[bytes]]]:
        """Yield the answer that a pledger's runner makes on `lease` for your request of `client`, as the daemon
        relays it: it records what the request used, unless the asker is `metered` and records it itself.
        """
        data = {"lease": lease, "model": model, "path": path, "body": request, "client": client, "metered": metered}
        with self.link.stream("/runner/relay", self.runner, data) as found:
            yield found.status_code, found.headers.get("Content-Type", "application/json"), found.iter_bytes()

    def used(self, model: str, client: str, usage: dict[str, int], seconds: float, tools: dict[str, int]) -> None:
        """Tell the daemon what a request of your endpoint, of `client`, used of `model` on this runner, and the tool
        calls whose results it brought back, `tools`, for F9 AI's books: as your own use without a board.
        """
        data = {"model": model, "client": client, "usage": usage, "seconds": seconds, "tools": tools}
        self.link.call("POST", "/runner/used", self.runner, data)

    def relayed(self, job: dict[str, Any]) -> None:
        """Make the answer of a request to a CERN model that the daemon relays from another user's session, on this
        runner's key, and send it back as it comes, in batches, with what it used at the end.
        """
        key = str(job["key"])
        sent = bytearray()  # the whole answer, for its usage at the end
        started = False

        def send(data: bytes, **more: Any) -> None:
            self.link.call(
                "POST", "/runner/relayed", self.runner, {"id": key, "data": base64.b64encode(data).decode(), **more}
            )

        try:
            model = self.config.models[str(job["model"])]
            with answer(self.config, model, str(job["path"]), dict(job["body"])) as (status, kind, chunks):
                send(b"", status=status, kind=kind)
                started = True
                batch, last = bytearray(), time.monotonic()
                for chunk in chunks:
                    batch += chunk
                    sent += chunk
                    if len(batch) >= RELAY_BYTES or time.monotonic() - last >= RELAY_SECONDS:
                        send(bytes(batch))
                        batch, last = bytearray(), time.monotonic()
                send(bytes(batch), done=True, usage=usage_of(bytes(sent)))
        except (KeyError, ValueError, HostUnavailable, GatewayError, httpx.HTTPError, HubError, OSError) as e:
            logger.warning(f"The relayed request {key} failed: {e}")
            error = json.dumps(
                {"type": "error", "error": {"type": "api_error", "message": f"The pledger's runner: {e}"}}
            )
            with contextlib.suppress(HubError):
                if started:  # its status went: the error ends its stream, as Anthropic's API sends one
                    send(f"event: error\ndata: {error}\n\n".encode(), done=True, usage=usage_of(bytes(sent)))
                else:
                    send(error.encode(), status=502, kind="application/json", done=True, usage={})

    def stop(self) -> None:
        """Ask the runner to stop, without waiting for a daemon that does not answer, which would hold it minutes."""
        self._stopping.set()
        self.link.cancel()

    def out(self) -> dict[str, Any]:
        """Return the pcs out of models now, as the daemon said at the last poll, with why: the servers that the
        endpoint, the embedder and Docling start leave them out, as an agent's do.
        """
        return self.pcs_out

    def run(self) -> None:
        """Run until stopped: poll the daemon, run its jobs, and tell it what ended."""
        prepare_shared()
        self.proxy = Proxy(self.link)
        threading.Thread(target=self.proxy.serve_forever, daemon=True, name="proxy").start()
        self.endpoint = open_endpoint(self.config, self)
        if self.endpoint is not None:
            threading.Thread(target=self.endpoint.serve_forever, daemon=True, name="endpoint").start()
        threading.Thread(target=self.watch_gpu, daemon=True, name="watch-gpu").start()
        self.hello()
        if self.state is not None:
            self.state.write_text(json.dumps({"pid": os.getpid(), "api": self.api, "started": time.time()}))
        try:
            while not self._stopping.is_set():
                try:
                    self.step()
                except (HubError, httpx.HTTPError) as e:  # such as a poll cut off by the daemon's restart
                    logger.warning(f"The F9 AI daemon does not answer, the runner tries again: {e}")
                    self._stopping.wait(RETRY_SECONDS)
        finally:
            self.shutdown()

    def watch_gpu(self) -> None:
        """Keep the agents of reviews that run here off the GPU, but those that may use it, until the runner stops."""
        while not self._stopping.wait(share.LOOK_SECONDS):
            for pid in share.keep_off_gpu() if self.copies else []:
                logger.warning(f"Killed process {pid} of a review's agent: it used the GPU, which it may not")

    def report(self) -> dict[str, Any]:
        """Return what the next poll tells the daemon."""
        with self._lock:
            running = [key for key in self.executor.keys() if self.executor.poll(key) is None]
            for key, result in self.results.items():
                size = len(json.dumps(result))
                if size > RESULT_BYTES:  # the daemon would refuse every poll that brought it
                    why = f"Its result, of {size} bytes, is larger than a request to the F9 AI daemon may be."
                    self.results[key] = ["fail", None, why]
            report: dict[str, Any] = {"running": running, "exits": dict(self.exits), "results": dict(self.results)}
            if self.limits:
                report["limits"] = dict(self.limits)
            report["wait"] = BUSY_WAIT if running or self.making else self.config.daemon.poll_seconds
            if self.probed is not None:
                report["probe"], report["hosts"] = self.probed
        if time.time() - self._renewed > RENEW_SECONDS:
            self._renewed = time.time()
            threading.Thread(target=self.renew, daemon=True, name="renew").start()  # never in the way of a poll
            threading.Thread(target=self.clean, daemon=True, name="clean").start()
        if time.time() - self._ready_at > READY_SECONDS:
            report["ready"] = readiness(self.config)
            report["cern_ends"] = cern_session_ends(self.config)
            self._ready_at = time.time()
        if self.read_quota:
            self.quota.start()  # in the background, when it is time
            if self.quota.reading is not None:
                report["quota"] = self.quota.reading
        return report

    def renew(self) -> None:
        """Renew your Kerberos ticket and AFS token (see renew_login), and the ticket of your CERN account for CDS,
        when you added it; and log it when they were not.
        """
        ticket = self.config.cds.ticket_path(self.config.cern.private())
        if os.path.isfile(ticket):
            why = renew_ticket(ticket)
            if why is not None:
                logger.warning(
                    f"The ticket of your CERN account for CDS was not renewed: {why}. `f9-ai login` renews it."
                )
        why = renew_login()
        if why is not None:
            logger.warning(
                f"Your Kerberos ticket and AFS token were not renewed: {why}. Once they end, the runner reaches neither "
                "the GPU pcs nor your AFS home: run `kinit && aklog`, then `f9-ai runner stop; f9-ai runner start`."
            )

    def step(self) -> None:
        """Poll the daemon once, and do what it says."""
        self.collect()
        report = self.report()
        try:
            response = self.link.request(
                "POST", "/runner/poll", self.runner, report, timeout=float(report["wait"]) + 30
            )  # fmt: skip
        except HubError as e:
            logger.warning(f"The F9 AI daemon does not answer: {e}")
            self._stopping.wait(5)
            return
        if response.status_code == 404:
            self.hello()  # the daemon restarted, and forgot the runner
            return
        if response.status_code != 200:
            logger.warning(
                f"The F9 AI daemon answered the poll with HTTP {response.status_code}: {response.text[:300]}"
            )
            self._stopping.wait(5)
            return
        answer = response.json()
        self.pcs_out = answer.get("out") or self.pcs_out
        if not self.found_servers:  # the first search after a start would wait for the look, longer than its caller
            self.found_servers = True
            find_servers(self.config, self.pcs_out.get("out") or {})
        self.read_quota = bool(answer.get("quota"))
        with self._lock:
            for key in report["exits"]:
                self.exits.pop(key, None)
            for key in report.get("limits") or {}:
                self.limits.pop(key, None)
            for job in report["results"]:
                self.results.pop(job, None)
            if "probe" in report:
                self.probed = None
        for job in answer.get("jobs") or []:
            try:
                self.handle(job)
            except Exception as e:  # noqa: BLE001  one job that fails must not stop the runner
                logger.warning(f"Job {job.get('kind')} {job.get('key', job.get('id', ''))} failed: {e}")
        if answer.get("probe"):
            self.start_probe()
        self.sync(answer.get("sources") or [])
        self.give_back(answer.get("finished") or [])
        if answer.get("stop"):
            logger.info(f"This runner stops: {answer.get('why') or 'another runner of yours took over'}.")
            self.stop()
        elif answer.get("restart"):
            logger.info(f"This runner restarts on F9 AI's code of now: {answer.get('why') or 'a master asked'}.")
            self.restarting = True
            self.stop()

    def handle(self, job: dict[str, Any]) -> None:
        """Do one job of the daemon."""
        kind = job["kind"]
        if kind == "start":
            self.start(job)
        elif kind in ("kill", "terminate"):
            key = str(job["key"])
            if key in self.executor.keys() and self.executor.poll(key) is None:
                if kind == "kill":
                    self.executor.kill(key)
                else:
                    self.executor.terminate(key)
        elif kind == "folder":
            self.making.add(str(job["id"]))
            threading.Thread(target=self.folder, args=(job,), daemon=True, name=f"folder-{job['id']}").start()
        elif kind == "embed":
            threading.Thread(target=self.embed, args=(job,), daemon=True, name=f"embed-{job['id']}").start()
        elif kind == "rerank":
            threading.Thread(target=self.rerank, args=(job,), daemon=True, name=f"rerank-{job['id']}").start()
        elif kind == "convert":
            threading.Thread(target=self.convert, args=(job,), daemon=True, name=f"convert-{job['id']}").start()
        elif kind == "drop":
            for key, copy in list(self.copies.items()):
                if copy.name in job["copies"]:
                    self.drop(key)
        elif kind == "stop_server":
            threading.Thread(target=self.stop_server, args=(job,), daemon=True, name="stop-server").start()
        elif kind == "code":
            threading.Thread(target=self.code, args=(job,), daemon=True, name=f"code-{job['id']}").start()
        elif kind == "relay":
            threading.Thread(target=self.relayed, args=(job,), daemon=True, name=f"relay-{job['key']}").start()
        elif kind == "cern_fetch":
            threading.Thread(target=self.cern_fetch, args=(job,), daemon=True, name=f"cern-{job['id']}").start()
        elif kind == "indico_fetch":
            threading.Thread(target=self.indico_fetch, args=(job,), daemon=True, name=f"indico-{job['id']}").start()
        elif kind == "cds_fetch":
            threading.Thread(target=self.cds_fetch, args=(job,), daemon=True, name=f"cds-{job['id']}").start()
        elif kind == "tool":
            threading.Thread(target=self.tool, args=(job,), daemon=True, name=f"tool-{job['id']}").start()

    def tool(self, job: dict[str, Any]) -> None:
        """Call a tool of ATLAS Search, Indico or GitLab for an agent or a subagent of this user's work, wherever it
        runs, with this user's own token, as the daemon asks, and send back what it answered; with no name, the tools
        of ATLAS Search. The token stays here: it serves this user's work alone.
        """
        found = job.get("arguments")
        arguments: dict[str, Any] = found if isinstance(found, dict) else {}
        try:
            result: list[Any] = [
                "done",
                0,
                self.call_service(str(job.get("service")), str(job.get("name") or ""), arguments),
            ]
        except (IndicoError, GitLabError, CdsError, McpError, ValueError) as e:
            result = ["fail", None, str(e)]
        try:
            self.link.call("POST", "/runner/result", self.runner, {"id": job["id"], "result": result})
        except HubError:
            with self._lock:
                self.results[str(job["id"])] = result  # the next poll brings it

    def call_service(self, service: str, name: str, arguments: dict[str, Any]) -> str:
        """Return what tool `name` of `service`, atlas, indico, gitlab or cds, answers with `arguments`, with this
        user's token, or their CERN ticket for CDS; with no `name`, the tools of ATLAS Search, as JSON.
        """
        if service == "cds":
            return CdsTools(self.config.cds, self.cds).call(name, arguments)
        if service == "indico":
            token = self.config.indico.token(self.config.cern.private())
            if token is None:
                raise IndicoError(f"{self.user} has no Indico API token here: `f9-ai login` adds it.")
            return IndicoTools(self.config.indico, token).call(name, arguments)
        if service == "gitlab":
            token = self.config.gitlab.token(self.config.cern.private())
            if token is None:
                raise GitLabError(f"{self.user} has no GitLab token here: `f9-ai login` adds it.")
            return GitLabTools(self.config.gitlab, token).call(name, arguments)
        if service != "atlas":
            raise ValueError(f"No service {service}: atlas, indico, gitlab or cds.")
        tools, fresh = self.atlas_session()
        try:
            return (
                json.dumps({tool: list(spec) for tool, spec in tools.specs.items()})
                if not name
                else tools.call(name, arguments)
            )
        except McpError:
            if fresh:
                raise
            tools, _ = self.atlas_session(again=True)  # the session kept may have ended: once more, on a new one
            return (
                json.dumps({tool: list(spec) for tool, spec in tools.specs.items()})
                if not name
                else tools.call(name, arguments)
            )

    def atlas_session(self, again: bool = False) -> tuple[AtlasTools, bool]:
        """Return the session with ATLAS Search, with this user's token, opened now or before, and whether it is new."""
        with self._atlas_lock:
            if self._atlas is not None and not again:
                return self._atlas, False
            token = self.config.atlas.token(self.config.cern.private())
            if token is None:
                raise McpError(f"{self.user} has no ATLAS Search token here: `f9-ai login` adds it.")
            self._atlas = AtlasTools.connect(self.config.atlas, token)
            return self._atlas, True

    def indico_fetch(self, job: dict[str, Any]) -> None:
        """Fetch a page or a file of Indico that Indico protects, for the knowledge base, with this user's Indico API
        token, which goes to Indico alone, at every redirect; and send it back at once, in parts.
        """
        settings = self.config.indico
        token = settings.token(self.config.cern.private())
        try:
            if token is None:
                raise IndicoError(f"{self.user} has no Indico API token here: `f9-ai login` adds it.")
            result: list[Any] = ["done", 0, self.send_page(job, indico_get(settings, token, str(job["url"])))]
        except (IndicoError, HubError) as e:
            result = ["fail", None, str(e)]
        logger.info(f"Fetched {job['url']} from Indico with {self.user}'s token: {result[0]}")
        try:
            self.link.call("POST", "/runner/result", self.runner, {"id": job["id"], "result": result})
        except HubError:
            with self._lock:
                self.results[str(job["id"])] = result  # the next poll brings it

    def cds_fetch(self, job: dict[str, Any]) -> None:
        """Fetch a page or a file of CDS for the knowledge base, signed in with the ticket of this user's CERN
        account, whose session's cookies go to CDS alone, at every redirect; and send it back at once, in parts.
        """
        try:
            result: list[Any] = ["done", 0, self.send_page(job, self.cds.get(str(job["url"])))]
        except (CdsError, HubError) as e:
            result = ["fail", None, str(e)]
        logger.info(f"Fetched {job['url']} from CDS as {self.user}: {result[0]}")
        try:
            self.link.call("POST", "/runner/result", self.runner, {"id": job["id"], "result": result})
        except HubError:
            with self._lock:
                self.results[str(job["id"])] = result  # the next poll brings it

    def send_page(self, job: dict[str, Any], page: Page) -> str:
        """Send `page` to the daemon for `job`, in parts, and return what came: its address, media type and charset, as
        JSON, for the job's result.
        """
        self.send_parts(job, page.body)
        return json.dumps({"url": page.url, "type": page.type, "charset": page.charset})

    def send_parts(self, job: dict[str, Any], body: bytes) -> None:
        """Send `body` to the daemon for `job`, before its result, in parts that each fit a request."""
        for start in range(0, len(body), PART_BYTES):
            data = base64.b64encode(body[start : start + PART_BYTES]).decode()
            self.link.call("POST", "/runner/part", self.runner, {"id": job["id"], "data": data})

    def cern_fetch(self, job: dict[str, Any]) -> None:
        """Fetch a file of CDS for the knowledge base through this machine's way to CERN, as CDS lets CERN's network in
        without its bot check, and send it back at once, in parts: of CDS alone, at every redirect, never another
        address of CERN's network.
        """
        try:
            page = fetch(str(job["url"]), {"Accept": "application/pdf"}, proxy_url(self.config.cern), CDS_HOSTS)
            result: list[Any] = ["done", 0, self.send_page(job, page)]
        except (KnowledgeError, GatewayError, HubError) as e:
            result = ["fail", None, str(e)]
        logger.info(f"Fetched {job['url']} through the tunnel to CERN: {result[0]}")
        try:
            self.link.call("POST", "/runner/result", self.runner, {"id": job["id"], "result": result})
        except HubError:
            with self._lock:
                self.results[str(job["id"])] = result  # the next poll brings it

    def code(self, job: dict[str, Any]) -> None:
        """Clone or update a repository of the code base, with git and this user's ssh key, or remove its folder, or
        make the copies of a review of one of its merge requests, as the daemon asks for this runner's user; and send
        the result back at once, as the daemon waits for it.
        """
        if job.get("action") == REVIEW_COPIES:
            result = make_review(job, self.config.swarm.code_dir, self.config.daemon.subagents)
        else:
            result = run_job(job, self.config.swarm.code_dir)
        logger.info(f"The code base's {job.get('action')} of {Path(str(job.get('dir'))).name}: {result[0]}")
        try:
            self.link.call("POST", "/runner/result", self.runner, {"id": job["id"], "result": result})
        except HubError:
            with self._lock:
                self.results[str(job["id"])] = result  # the next poll brings it

    def stop_server(self, job: dict[str, Any]) -> None:
        """Stop the server of a model on a GPU pc, as a master asked or a user reserved the pc, when it is ours: it
        runs as the user whose agent started it, and the others' runners find none of theirs there.
        """
        why = str(job.get("why") or "F9 AI's master asked")
        for host in self.config.make_hosts():
            server = host.servers.get(str(job["model"])) if host.name == job["host"] else None
            if server is not None:
                try:
                    logger.info(f"{server.name} on {host.name} stops, as {why}: {server.stop()}")
                except HostUnavailable as e:
                    logger.warning(f"The server of {server.name} on {host.name} did not stop: {e}")

    def scratch_of(self, key: str) -> Path:
        """Return the scratch of the process of `key`, named after it: ending in a hash of it in place of the rest
        when its path would be longer than SCRATCH_CHARS, as a long name of a subforum makes it.
        """
        name = key.replace("/", "-")
        room = SCRATCH_CHARS - len(str(self.scratch)) - 1
        if len(name) > room:
            name = f"{name[: max(room - 9, 0)]}-{short_hash(key)}"
        return self.scratch / name

    def start(self, job: dict[str, Any]) -> None:
        """Start the process of a job: an agent's or the Admin's session, with the API, a scratch of its own, and the
        sandbox when its subforum is another user's, or one of yours that confines your agents too; an agent of a
        review within the part of this pc that they all have together.
        """
        key = str(job["key"])
        env = {str(name): str(value) for name, value in (job.get("env") or {}).items()}
        env[API_VARIABLE] = self.api
        scratch = self.scratch_of(key)
        scratch.mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(scratch)
        if job.get("owner") != self.user or job.get("confine"):  # its subforum's folder, or a subagent's copy
            env[SANDBOX_VARIABLE] = str(job.get("sandbox") or self.forums / str(job["forum"]))
            env[HIDE_VARIABLE] = str(self.config.cern.private())  # the private folder, wherever the config puts it
        log = Path(str(job["log"]).replace("{user}", self.user))  # a subagent's: on this machine, as its user
        log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        within = None
        try:
            if REVIEW_VARIABLE in env:
                gpu = GPU_VARIABLE in env and job.get("owner") == self.user  # never another user's GPU
                env.update(share.environment(gpu))
                within = share.within(self.config.review.pc_share, gpu)
            self.executor.start(key, str(job["module"]), [str(arg) for arg in job["args"]], env, log, within=within)
        except (OSError, RuntimeError) as e:
            logger.warning(f"Could not start {key}: {e}")
            with self._lock:
                self.exits[key] = NOT_STARTED
            return
        copy = Path(str(job.get("sandbox") or ""))
        if REVIEW_VARIABLE in env and copies.is_copy(Path(self.config.daemon.subagents), str(job.get("owner")), copy):
            self.copies[key] = copy
            if KEEP_VARIABLE in env:
                self.lasting.add(key)
        logger.info(f"Started {key} on {job.get('model') or 'its model'}")

    def collect(self) -> None:
        """Take in the processes that ended, to tell the daemon."""
        for key in self.executor.keys():
            code = self.executor.poll(key)
            if code is None:
                continue
            self.executor.forget(key)
            scratch = self.scratch_of(key)
            limit = told(scratch) if code == LIMIT_EXIT else None  # the usage limit of your Claude login it met
            copies.discard(scratch)
            if key in self.lasting:  # its agent may go on there: at once, so that nothing of that ends with it
                copies.end_work(self.copies[key])
            elif key in self.copies:
                self.drop(key)
            with self._lock:
                self.exits[key] = code
                if code == LIMIT_EXIT:
                    self.limits[key] = limit or {}
            if code == LIMIT_EXIT:
                self.quota.soon()  # what is left, read again as soon as Anthropic may be asked
                logger.info(f"{key} met the usage limit of your Claude login")
            else:
                logger.info(f"{key} ended with code {code}")

    def drop(self, key: str) -> None:
        """Delete the copy of the agent of a review whose process was `key`, in the background."""
        self.lasting.discard(key)
        copy = self.copies.pop(key, None)
        if copy is not None:
            threading.Thread(target=self.clear, args=(copy,), daemon=True, name="clear").start()

    def clear(self, copy: Path) -> None:
        """Delete `copy`, which an agent of a review worked on, and its environments, and end what it left running
        there: this user made files in it that the daemon perhaps cannot delete.
        """
        copies.end_work(copy)
        self.clean()
        copies.discard(copy)

    def clean(self) -> None:
        """Delete the environments of the agents of reviews that run here no more, and the caches of the weeks before:
        as an agent ends, and as the runner starts and each hour, for what one that was killed left.
        """
        for key, copy in list(self.copies.items()):
            if key in self.lasting and not copy.exists():  # the daemon deleted it, and this runner did not hear so
                self.lasting.discard(key)
                self.copies.pop(key, None)
        packages.clean({copy.name for copy in list(self.copies.values())})

    def embed(self, job: dict[str, Any]) -> None:
        """Embed the texts of a job with F9 AI's embedding model on the GPU pcs, and send the vectors back at once:
        the board waits for them, for a search. Those of a backlog go in parts, as they are larger than a request may
        be.
        """
        try:
            texts, out = [str(text) for text in job["texts"]], self.pcs_out.get("out") or {}
            vectors = embed(self.config, texts, bool(job.get("query")), out, bool(job.get("bulk")))
            text = json.dumps([base64.b64encode(vector).decode() for vector in vectors])
            if len(text) > RESULT_BYTES:
                self.send_parts(job, text.encode())
                text = ""
            result: list[Any] = ["done", 0, text]
        except (HostUnavailable, HubError, RuntimeError, OSError, ValueError, KeyError, httpx.HTTPError) as e:
            result = ["fail", None, f"{type(e).__name__}: {e}"]
        try:
            self.link.call("POST", "/runner/result", self.runner, {"id": job["id"], "result": result})
        except HubError:
            with self._lock:
                self.results[str(job["id"])] = result  # the next poll brings it

    def rerank(self, job: dict[str, Any]) -> None:
        """Score the passages of a job for its search with F9 AI's reranking model on the GPU pcs, and send the scores
        back at once: a search of the knowledge base waits for them.
        """
        try:
            texts, out = [str(text) for text in job["texts"]], self.pcs_out.get("out") or {}
            result: list[Any] = ["done", 0, json.dumps(rerank(self.config, str(job["query"]), texts, out))]
        except (HostUnavailable, RuntimeError, OSError, ValueError, KeyError, httpx.HTTPError) as e:
            result = ["fail", None, f"{type(e).__name__}: {e}"]
        try:
            self.link.call("POST", "/runner/result", self.runner, {"id": job["id"], "result": result})
        except HubError:
            with self._lock:
                self.results[str(job["id"])] = result  # the next poll brings it

    def convert(self, job: dict[str, Any]) -> None:
        """Read a PDF or an image of the knowledge base with Docling, through the vision model of the GPU pcs, and
        send its Markdown back at once, in parts, as a long book's is larger than a request may be; or why not: to
        wait while no pc serves the model, or that it failed.
        """
        try:
            text = markdown(self.config, Path(str(job["path"])), self.pcs_out.get("out") or {})
            self.send_parts(job, text.encode())
            result: list[Any] = ["done", 0, ""]
        except HostUnavailable as e:
            result = ["wait", None, str(e)]
        except Exception as e:  # noqa: BLE001  Docling fails in many ways, and the daemon hears of each
            result = ["fail", None, f"{type(e).__name__}: {e}"]
        try:
            self.link.call("POST", "/runner/result", self.runner, {"id": job["id"], "result": result})
        except HubError:
            with self._lock:
                self.results[str(job["id"])] = result  # the next poll brings it

    def folder(self, job: dict[str, Any]) -> None:
        """Make the folder of a subforum of yours, opened on the website: as you, with a copy of the repository of
        the folder it works on, or an empty repository of its own without one; keep how it went for the next poll.
        """
        directory = Path(str(job["directory"]))
        existed = directory.exists()
        try:
            given = str(job.get("workdir") or "")
            workdir = Path(given).expanduser().resolve() if given else None
            if workdir is not None and not workdir.is_dir():
                raise HubError(f"{given} is no folder on {self.host}, where your runner runs.")
            files = {str(name): Path(str(path)) for name, path in (job.get("files") or {}).items()}
            copied = forums.make_folder(directory, workdir, files)
            forums.set_current(self.config, str(job["forum"]))
            result = ["ok", 0, json.dumps({"repository": copied, "workdir": str(workdir or ""), "host": self.host})]
        except (HubError, OSError, subprocess.SubprocessError) as e:
            if not existed:
                shutil.rmtree(directory, ignore_errors=True)  # a half-made folder: the next try makes another
            result = ["fail", 1, str(e)]
        with self._lock:
            self.results[str(job["id"])] = result
            self.making.discard(str(job["id"]))

    def start_probe(self) -> None:
        """Probe the GPU pcs in the background, for the daemon."""
        if self._probing:
            return
        self._probing = True

        def probe() -> None:
            try:
                hosts = [host for host in self.config.make_hosts() if host.name not in self.config.swarm.skip_hosts]
                states = probe_all(hosts)
                with self._lock:
                    self.probed = ([state_to_json(state) for state in states], [host.name for host in hosts])
            except Exception as e:  # noqa: BLE001  the next request tries again
                logger.warning(f"The probe of the GPU pcs failed: {e}")
            finally:
                self._probing = False

        threading.Thread(target=probe, daemon=True, name="probe").start()

    def sync(self, sources: list[dict[str, Any]]) -> None:
        """Bring the branches of your subforums from their copies into the checkouts on this machine they came from."""
        if not sources or time.time() - self._synced < SYNC_SECONDS:
            return
        self._synced = time.time()
        for source in sources:
            checkout, repo, forum = Path(source["source"]), str(source["repo"]), str(source["forum"])
            if not (checkout / ".git").exists():
                continue  # the checkout is on another machine
            refs = f"+refs/heads/swarm/{forum}/*:refs/heads/swarm/{forum}/*"
            done = subprocess.run(
                ["git", "-C", str(checkout), "fetch", "--quiet", repo, refs],
                capture_output=True,
                text=True,
                check=False,
            )
            if done.returncode != 0:
                logger.warning(f"Could not bring the branches of {forum} into {checkout}: {done.stderr.strip()[:300]}")

    def give_back(self, finished: list[dict[str, Any]]) -> None:
        """Put work that ended into the folders on this machine it came from, every SYNC_SECONDS: the changes of your
        agents that are done, when no session of yours did yet (see copies.give_back); and the accepted work of your
        subforums that ended, `finished`, as the daemon tells (see forums.give_back), which hears what became of it.
        """
        if time.time() - self._given < SYNC_SECONDS:
            return
        self._given = time.time()
        try:
            agents = self.link.call("GET", "/api/subagents", self.token)
        except HubError:
            agents = []
        for agent in agents:
            recent = time.time() - float(agent.get("ended") or 0) < KEEP_SECONDS  # a copy goes a day after its agent
            if agent.get("status") == "done" and agent.get("copy") and recent:
                given = copies.give_back(Path(str(agent["copy"])))
                if given is not None:
                    logger.info(f"Agent {agent['id']}: {given[1]}")
        for found in finished:
            forum = str(found["forum"])
            went, said = forums.give_back(Path(str(found["source"])), Path(str(found["repo"])), forum)
            logger.info(f"Subforum {forum}: {said}")
            with contextlib.suppress(HubError):
                self.link.call("POST", "/runner/given", self.runner, {"forum": forum, "given": went, "said": said})

    def shutdown(self) -> None:
        """Stop the processes, tell the daemon, and stop serving."""
        keys = [key for key in self.executor.keys() if self.executor.poll(key) is None]
        for key in keys:
            self.executor.terminate(key)
        deadline = time.monotonic() + 10  # for all of them together, not 10 s each
        for key in keys:
            if self.executor.wait(key, max(0.0, deadline - time.monotonic())) is None:
                self.executor.kill(key)
        if self.runner:
            with contextlib.suppress(HubError):
                self.link.call("POST", "/runner/bye", self.runner, {}, timeout=10)
        for server in (self.proxy, self.endpoint):
            if server is not None:
                server.shutdown()
                server.server_close()
        if self.state is not None:
            drop_state(self.state, os.getpid())
        self.link.close()
        logger.info("The runner stopped")


def state_file(config: Config) -> Path:
    """Return the file that says your runner on this machine runs, with its pid."""
    return config.state_dir / f"runner-{socket.gethostname().split('.')[0]}.json"


def drop_state(state: Path, pid: int) -> None:
    """Delete `state` if it is the file of the runner `pid`: a runner that took over since wrote its own there."""
    try:
        named = json.loads(state.read_text())["pid"]
    except (OSError, ValueError, KeyError):
        return
    if named == pid:
        state.unlink(missing_ok=True)


def main(argv: list[str]) -> int:
    """Run your runner with the config `argv[0]`, if given."""
    setup_logging(logging.INFO)
    path = config_path(argv[0] if argv else None)
    config = load_config(path)
    if not config.daemon.host:
        logger.error("The config names no daemon of F9 AI (daemon.host).")
        return 1
    try:
        token = user_token(config)
    except HubError as e:
        logger.error(str(e))
        return 1
    state = state_file(config)
    state.parent.mkdir(parents=True, exist_ok=True)
    runner = Runner(config, DaemonLink.of(config), token, state)

    def stop(signum: int, frame: FrameType | None) -> None:
        runner.stop()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        runner.run()
    except HubError as e:
        logger.error(str(e))
        return 1
    if runner.restarting:  # a master asked: the same command again, in this process, on F9 AI's code of now
        logger.info("The runner starts again")
        try:
            os.execv(sys.executable, [sys.executable, "-m", "f9_ai.swarm.runner", *argv])  # noqa: S606  itself
        except OSError as e:
            logger.error(f"The runner could not start again: {e}. Start it with `f9-ai runner start`.")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
