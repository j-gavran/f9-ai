"""The way to the F9 AI daemon: its settings, the link from this machine, and your sign-in.

The daemon listens on 127.0.0.1 of its machine. From another machine the link is an ssh tunnel of your own, which
later commands and your runner reuse; on its machine the link is direct. You sign in once: the daemon knows you by
your user on its machine, through its login socket, and hands you a token, which stays in your private folder.
"""

import json
import os
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from f9_ai.compute.tunnel import Tunnel
from f9_ai.swarm.client import TIMEOUT, HubClient, HubError

if TYPE_CHECKING:
    from f9_ai.config import Config

TOKEN_FILE = "swarm.token"  # noqa: S105  the name of the file in your private folder, not a token
RETRY_SECONDS = 120.0  # a call waits this long for a daemon that restarts, or a tunnel that opens again
STREAM_SECONDS = 1800.0  # an answer relayed from another runner, of a slow model, comes this long at most
FORWARD_SECONDS = 1800.0  # a call a runner passes on for a process of its own: the process gives up first, if ever
RETRY_WAIT = 2.0
CHECK_SECONDS = 6.0  # a command that checks whether the daemon runs waits this long
FORUM_HEADER = "X-F9-Forum"  # the subforum a user acts in
# Asks the login socket for your token, with the Python of the daemon's machine and its standard library alone.
ASK = """import socket, sys
with socket.socket(socket.AF_UNIX) as sock:
    sock.settimeout(30)
    sock.connect(sys.argv[1])
    data = b""
    while chunk := sock.recv(65536):
        data += chunk
sys.stdout.write(data.decode())
"""


@dataclass
class DaemonConfig:
    """The F9 AI daemon, from the `daemon` section of the config. Without a host, each swarm runs in a hub of its
    own, on the machine that starts it.
    """

    host: str = ""  # the machine it runs on, by its ssh name
    dir: str = ""  # its folder there: the board, its log and the login socket
    port: int = 8480  # it listens on 127.0.0.1 of its machine
    forums: str = ""  # the folder of each subforum's repository and files, which every runner reaches: group f9
    poll_seconds: float = 20.0  # a runner's poll waits this long for work
    backups: str = ""  # a private folder for a copy of the board each day, empty for none
    keep_backups: int = 14  # the copies kept
    timeout: float = 60.0  # seconds for one call
    masters: list[str] | None = None  # who steers every subforum, job, pc and user; None: the user it runs as
    endpoint_port: int = 0  # your runner's endpoint of F9 AI's models on 127.0.0.1, or the next free port; 0: none
    login_first: bool = False  # every use of F9 AI's models needs your login: shared by pledge and fair share
    subagents: str = ""  # the copies of folders that agents work on without a board, as forums has the subforums'

    def __post_init__(self) -> None:
        if self.masters is not None:
            if not isinstance(self.masters, list) or not all(isinstance(name, str) for name in self.masters):
                raise ValueError(f"daemon.masters must be a list of user names, got {self.masters!r}.")
            self.masters = [name.strip() for name in self.masters if name.strip()]
        self.host = str(self.host or "")
        self.dir = str(self.dir or "")
        self.forums = str(self.forums or "")
        self.subagents = str(self.subagents or "")
        self.backups = str(self.backups or "")
        self.keep_backups = int(self.keep_backups)
        self.port = int(self.port)
        self.endpoint_port = int(self.endpoint_port)
        self.login_first = bool(self.login_first)
        if self.endpoint_port < 0:
            raise ValueError(f"daemon.endpoint_port must be a port, or 0 for none, got {self.endpoint_port}.")
        self.poll_seconds = float(self.poll_seconds)
        self.timeout = float(self.timeout)
        if self.host and (not Path(self.dir).is_absolute() or not Path(self.forums).is_absolute()):
            raise ValueError(
                f"daemon.dir and daemon.forums must be absolute folders, got {self.dir!r} and {self.forums!r}."
            )
        if self.subagents and not Path(self.subagents).is_absolute():
            raise ValueError(f"daemon.subagents must be an absolute folder, got {self.subagents!r}.")
        if not 0 < self.port < 65536:
            raise ValueError(f"daemon.port must be a port number, got {self.port}.")
        if self.poll_seconds <= 0 or self.timeout <= self.poll_seconds:
            raise ValueError("daemon.poll_seconds must be positive, and daemon.timeout longer.")

    def here(self) -> bool:
        """Return whether this machine runs the daemon."""
        return bool(self.host) and socket.gethostname().split(".")[0] == self.host.split(".")[0]

    def socket_path(self) -> Path:
        """Return the daemon's login socket."""
        return Path(self.dir) / "login.sock"


class DaemonLink:
    """Calls to the daemon at `base`, or, without it, directly on its machine or through an ssh tunnel of yours."""

    def __init__(
        self, settings: DaemonConfig, ssh_options: list[str], state_dir: Path, base: str | None = None
    ) -> None:
        self.settings = settings
        self._tunnel = None
        if base is None and not settings.here():
            # The daemon's own port when it is free here, so that the links of the website stay the same.
            self._tunnel = Tunnel(settings.host, ssh_options, settings.port, state_dir, "swarm", settings.port)
        self._base = base or (f"http://127.0.0.1:{settings.port}" if settings.here() else None)
        self._lock = threading.Lock()
        self._client = httpx.Client(timeout=settings.timeout)
        self._cancelled = threading.Event()

    @classmethod
    def of(cls, config: "Config") -> "DaemonLink":
        """Return the link to the daemon of `config`."""
        return cls(config.daemon, config.ssh_options, config.state_dir)

    def base(self, again: bool = False) -> str:
        """Return the URL of the daemon, opening the tunnel, or opening it again when `again`."""
        with self._lock:
            if self._tunnel is not None and (self._base is None or again):
                self._tunnel.open()  # one that runs already is reused
                self._base = self._tunnel.root
            if self._base is None:
                raise HubError("No way to the F9 AI daemon.")
            return self._base

    def request(
        self, method: str, path: str, token: str, data: Any = None, headers: dict[str, str] | None = None,
        timeout: float | None = None, retry: float = RETRY_SECONDS, params: dict[str, Any] | None = None,
    ) -> httpx.Response:  # fmt: skip
        """Send a request to the daemon, with the query `params`, and return its response, waiting up to `retry`
        seconds for a daemon that restarts or a tunnel that broke.
        """
        headers = {**({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})}
        return self._send(method, path, headers, timeout, retry, json=data, params=params)

    @contextmanager
    def stream(self, path: str, token: str, data: Any) -> Iterator[httpx.Response]:
        """Send POST `path` with `data` to the daemon, and yield its response to read as it comes: an answer that it
        relays from another runner.
        """
        timeout = httpx.Timeout(STREAM_SECONDS, connect=self.settings.timeout)
        headers = {"Authorization": f"Bearer {token}"}
        with self._client.stream("POST", f"{self.base()}{path}", json=data, headers=headers, timeout=timeout) as found:
            yield found

    def forward(self, method: str, path: str, headers: dict[str, str], body: bytes | None) -> httpx.Response:
        """Pass a request of a process on this machine on to the daemon, as it came, and return the response: as
        long as the daemon takes, such as for a document of the knowledge base, as the process waits as long as it
        wants, which a cut of the runner's own would leave without an answer.
        """
        return self._send(method, path, headers, FORWARD_SECONDS, RETRY_SECONDS, content=body)

    def _send(
        self, method: str, path: str, headers: dict[str, str], timeout: float | None, retry: float, **body: Any
    ) -> httpx.Response:
        deadline = time.monotonic() + retry
        again = False
        while True:
            try:
                return self._client.request(
                    method, f"{self.base(again)}{path}", headers=headers, timeout=timeout or self.settings.timeout,
                    **body,
                )  # fmt: skip
            except (
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx.RemoteProtocolError,
                httpx.ReadError,
                httpx.WriteError,
                RuntimeError,
                OSError,
            ) as e:
                if self._cancelled.is_set() or time.monotonic() > deadline:
                    if isinstance(e, (RuntimeError, OSError)):  # ssh opened no tunnel, or its files are out of reach
                        raise HubError(
                            f"No tunnel to the F9 AI daemon on {self.settings.host} ({e}): when your Kerberos ticket "
                            "or AFS token expired, `kinit && aklog` renews them, and it opens again at the next call."
                        ) from e
                    raise HubError(
                        f"The F9 AI daemon on {self.settings.host} does not answer ({e}): its owner starts it with "
                        "`f9-ai daemon start`."
                    ) from e
                again = True
                self._cancelled.wait(RETRY_WAIT)
            except httpx.TimeoutException as e:  # it may have done it: not asked again
                waited = timeout or self.settings.timeout
                raise HubError(f"The F9 AI daemon gave no answer to {path} within {waited:g} s.") from e

    def call(
        self, method: str, path: str, token: str, data: Any = None, headers: dict[str, str] | None = None,
        timeout: float | None = None, retry: float = RETRY_SECONDS, params: dict[str, Any] | None = None,
    ) -> Any:  # fmt: skip
        """Return the answer of the daemon to a request, which must succeed."""
        response = self.request(method, path, token, data, headers, timeout, retry, params)
        try:
            answer = response.json()
        except ValueError as e:
            raise HubError(f"The F9 AI daemon answered {path} with HTTP {response.status_code}.") from e
        if response.status_code != 200:
            raise HubError(str(answer.get("error", answer)) if isinstance(answer, dict) else str(answer))
        return answer

    def client(self, token: str, forum: str = "") -> HubClient:
        """Return a client of the daemon's API as the user of `token`, in subforum `forum`: its owner, or a reader of
        another's. Nobody acts as a subforum's Admin from outside its website.
        """
        headers = {FORUM_HEADER: forum} if forum else {}
        return HubClient(0, token, base=self.base(), headers=headers)

    def cancel(self) -> None:
        """Wait no more for a daemon that does not answer: each request tries once from now, as when its process stops."""
        self._cancelled.set()

    def close(self) -> None:
        """Close the connections; the tunnel stays, for later commands."""
        self._client.close()


class LinkedClient(HubClient):
    """Calls to the daemon through `link`, as the user whose token is in file `path`, for a process that runs long,
    such as `f9-ai mcp`: the tunnel opens at the first call and again once it broke, a call waits for a daemon that
    restarts as long as for its answer, and the token is read at the first call after `f9-ai login`, so the process
    never needs to start again.
    """

    def __init__(self, link: DaemonLink, path: Path, headers: dict[str, str] | None = None) -> None:
        super().__init__(0, "", headers=headers)
        self.link = link
        self.path = path

    def _call(
        self, method: str, path: str, params: dict[str, Any] | None = None, data: dict[str, Any] | None = None,
        timeout: float = TIMEOUT,
    ) -> Any:  # fmt: skip
        if not self.token:
            self.token = saved_token(self.path)
        return self.link.call(method, path, self.token, data, self.headers, timeout, timeout, params)


def saved_token(path: Path) -> str:
    """Return the token of your login, in file `path`; raise HubError with what to do when it is out of reach."""
    try:
        token = path.read_text().strip()
    except FileNotFoundError:
        token = ""
    except OSError as e:  # such as a private folder on AFS without your AFS token
        raise HubError(f"Your token of F9 AI is out of reach ({e}): `kinit && aklog` renews your AFS token.") from e
    if not token:
        raise HubError("You are not logged in to F9 AI: log in with `f9-ai login` in a terminal.")
    return token


def token_path(config: "Config") -> Path:
    """Return the file of your token, in your private folder."""
    return config.cern.private() / TOKEN_FILE


def ask(path: Path) -> str:
    """Return what the login socket at `path` answers."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(30)
        sock.connect(str(path))
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    return data.decode()


def sign_in(config: "Config") -> tuple[str, str]:
    """Get your token from the daemon's login socket, which knows you by your user on its machine, keep it in your
    private folder, and return your user name and the token.
    """
    from f9_ai.cern.gateway import GatewayError
    from f9_ai.cern.vpn import write_private

    settings = config.daemon
    if not settings.host:
        raise HubError("The config names no daemon of F9 AI (daemon.host).")
    if settings.here():
        try:
            answer = ask(settings.socket_path())
        except OSError as e:
            raise HubError(f"The F9 AI daemon does not run on {settings.host}: {e}") from e
    else:
        done = subprocess.run(
            ["ssh", *config.ssh_options, settings.host, "python3", "-", str(settings.socket_path())],
            input=ASK, capture_output=True, text=True, timeout=120, check=False,
        )  # fmt: skip
        if done.returncode != 0:
            why = (done.stderr.strip() or done.stdout.strip()).splitlines()[-1:] or ["no output"]
            raise HubError(f"Could not sign in on {settings.host}: {why[0]}")
        answer = done.stdout
    try:
        found = json.loads(answer)
    except ValueError as e:
        raise HubError(f"The login socket answered {answer[:200]!r}.") from e
    if "error" in found:
        raise HubError(str(found["error"]))
    try:
        write_private(config.cern, TOKEN_FILE, str(found["token"]))
    except GatewayError as e:
        raise HubError(str(e)) from e
    return str(found["user"]), str(found["token"])


def user_token(config: "Config", sign: bool = True) -> str:
    """Return your token, signing in first when you have none and `sign`."""
    path = token_path(config)
    if path.is_file():
        return path.read_text().strip()
    if not sign:
        raise HubError("You are not signed in to F9 AI: run `f9-ai login`.")
    return sign_in(config)[1]


def prepare_shared() -> None:
    """Make this process fit to work in the subforums' folders, which the daemon and the runners of every user
    share as group f9: what it makes, the group may change, and git works in repositories of other users, without
    running the hooks or the commands their configuration names.
    """
    os.umask(0o002)
    settings = {"safe.directory": "*", "core.hooksPath": "/dev/null", "core.fsmonitor": "false"}
    os.environ["GIT_CONFIG_COUNT"] = str(len(settings))
    for index, (key, value) in enumerate(settings.items()):
        os.environ[f"GIT_CONFIG_KEY_{index}"] = key
        os.environ[f"GIT_CONFIG_VALUE_{index}"] = value
