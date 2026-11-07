"""eduVPN to CERN, as your user and without root. `login` signs in to CERN's eduVPN in a browser, once per session
of 12 hours, and keeps the WireGuard configuration it hands out. `up` runs that configuration in userspace with
wireproxy, which offers the tunnel as an HTTP proxy on 127.0.0.1, behind a password of its own, so that other
users of the pc cannot use it. Only what f9-swarm sends to the gateway goes through it; CERN's configuration
routes CERN's networks alone.

Everything lives in the private folder of the `cern` section, whose AFS access list leaves out everyone but you.
"""

import getpass
import http.server
import ipaddress
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from f9_swarm.cern import gateway
from f9_swarm.cern.gateway import CernConfig, GatewayError

SERVER = "https://eduvpn.cern.ch/"
CLIENT_ID = "org.eduvpn.app.linux"  # the eduVPN client for Linux, which CERN's portal knows
CLIENT_VERSION = "4.7.3"
LOGIN_SECONDS = 600  # for the sign-in in the browser
WIREGUARD = 2  # the protocol of eduVPN's WireGuard configurations
PROXY_USER = "f9-swarm"
START_SECONDS = 15.0  # for wireproxy to listen
TRANSLATE = {ord(c): None for c in "[]"}


def private_dir(settings: CernConfig) -> Path:
    """Return the private folder, made first if need be: only you may read it. On AFS, where the mode of a file
    protects nothing and a new folder takes the access list of its parent, every other user and group leaves its
    access list.
    """
    path = settings.private()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    if on_afs(path):
        others = afs_others(path)
        if others:
            dropped = [item for who in others for item in (who, "none")]
            done = subprocess.run(
                ["fs", "setacl", "-dir", str(path), "-acl", *dropped], capture_output=True, text=True, check=False
            )
            if done.returncode != 0:
                raise GatewayError(f"Could not make {path} private: {done.stderr.strip()}")
            others = afs_others(path)
            if others:
                raise GatewayError(f"{path} is still open to {', '.join(others)}: fix its AFS access list.")
    return path


def on_afs(path: Path) -> bool:
    """Return whether `path` is on AFS, whose `fs` command is at hand."""
    return str(path.resolve()).startswith("/afs/") and shutil.which("fs") is not None


def afs_others(path: Path) -> list[str]:
    """Return who else than you, and the cell's administrators, the AFS access list of `path` lets in."""
    me = getpass.getuser()
    listed = subprocess.run(["fs", "listacl", str(path)], capture_output=True, text=True, check=False)
    if listed.returncode != 0:
        raise GatewayError(f"Could not read the AFS access list of {path}: {listed.stderr.strip()}")
    rights = {}
    for line in listed.stdout.splitlines():
        if line.startswith("Negative rights"):
            break  # what they take away lets no one in
        parts = line.split()
        if line.startswith(" ") and len(parts) == 2:  # an entry, under its heading
            rights[parts[0]] = parts[1]
    if me not in rights:  # dropping the others would lock you out too
        raise GatewayError(f"The AFS access list of {path} does not name you, {me}: make it private by hand.")
    return [who for who in rights if who not in (me, "system:administrators")]


def write_private(settings: CernConfig, name: str, text: str) -> Path:
    """Write `text` to file `name` of the private folder, readable by you alone, and return its path."""
    path = private_dir(settings) / name
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(text)
    path.chmod(0o600)
    return path


def login(settings: CernConfig, say: Callable[[str], None]) -> float:
    """Sign in to CERN's eduVPN in a browser, keep the WireGuard configuration it hands out, and return the end of
    the session, in seconds since the epoch. `say` tells the user where to sign in.
    """
    # Here, not at the top: only a sign-in needs the library, which loads a large one of Go.
    from eduvpn_common.event import class_state_transition
    from eduvpn_common.main import EduVPN, ServerType
    from eduvpn_common.state import State, StateType

    directory = private_dir(settings)
    common = EduVPN(CLIENT_ID, CLIENT_VERSION, str(directory / "eduvpn"))
    short: list[http.server.HTTPServer] = []
    # The library logs every step to stdout: while it runs, stdout and stderr go to a file, and only what you must
    # read comes to the terminal.
    path = directory / "eduvpn.log"
    log = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    terminal = [os.dup(1), os.dup(2)]

    def tell(text: str) -> None:
        sys.stdout.flush()
        os.dup2(terminal[0], 1)
        try:
            say(text)
            sys.stdout.flush()
        finally:
            os.dup2(log, 1)

    class Handlers:
        @class_state_transition(State.OAUTH_STARTED, StateType.ENTER)
        def oauth(self, old: Any, url: str) -> None:
            port = int(urlparse(parse_qs(urlparse(url).query)["redirect_uri"][0]).port or 0)
            for wanted in (port + 1, 0):  # a short link, which no terminal breaks: on the next port, else any free one
                try:
                    short.append(serve_redirect(wanted, url))
                    break
                except OSError as e:
                    why = e
            else:
                os.write(log, f"The sign-in link: {url}\n".encode())
                tell(f"Could not serve the sign-in page here ({why}): its link is in {path}.")
                return
            tell(login_help(port, short[-1].server_address[1]))

        @class_state_transition(State.ASK_PROFILE, StateType.ENTER)
        def profile(self, old: Any, data: str) -> None:
            transition = json.loads(data)
            choice = next(iter(transition["data"]["map"]))  # CERN has one, Default, for its networks alone
            common.cookie_reply(transition["cookie"], choice)

    found: dict[str, Any] = {}

    def sign_in() -> None:
        try:
            servers = json.loads(common.get_servers())
            if any(known["identifier"] == SERVER for known in servers.get("institute_access_servers") or []):
                common.remove_server(ServerType.INSTITUTE_ACCESS, SERVER)  # a new session, from a new sign-in
            common.add_server(ServerType.INSTITUTE_ACCESS, SERVER)
            found.update(json.loads(common.get_config(ServerType.INSTITUTE_ACCESS, SERVER, False, False)))
            found["ends"] = float(json.loads(common.get_expiry_times())["end_time"])
        except Exception as e:  # noqa: BLE001  whatever the library raised, the main thread reports it
            found["error"] = e

    sys.stdout.flush()
    sys.stderr.flush()
    os.dup2(log, 1)
    os.dup2(log, 2)
    try:
        common.register_class_callbacks(Handlers())
        common.register()
        # The library blocks until the browser comes back, where Ctrl-C cannot reach: it waits in a thread.
        worker = threading.Thread(target=sign_in, daemon=True)
        worker.start()
        deadline = time.monotonic() + LOGIN_SECONDS
        try:
            while worker.is_alive() and time.monotonic() < deadline:
                worker.join(0.5)
            if worker.is_alive():
                found["late"] = True  # the library's error, once cancelled, would only say so
        finally:
            if worker.is_alive():
                common.cancel()
                worker.join(10)
            for server in short:
                server.shutdown()
            common.deregister()
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        for number, saved in enumerate(terminal, 1):
            os.dup2(saved, number)
            os.close(saved)
        os.close(log)
    if found.get("late") or "error" in found or "config" not in found:
        late = f"no sign-in within {LOGIN_SECONDS // 60} minutes"
        why = late if found.get("late") else str(found.get("error", late)).rstrip(". ")
        raise GatewayError(f"The eduVPN sign-in failed: {why}. See {path}.")
    if found.get("protocol") != WIREGUARD:
        raise GatewayError("CERN's eduVPN gave an OpenVPN configuration, which needs root: ask the admins of the pc.")
    write_private(settings, "eduvpn-wireguard.conf", found["config"])
    write_private(settings, "eduvpn-session.json", json.dumps({"server": SERVER, "ends": found["ends"]}))
    return float(found["ends"])


def login_help(port: int, short: int) -> str:
    """Return how to sign in through the link on port `short` of this machine, whose answer comes back to `port`,
    also from another machine.
    """
    return (
        f"Sign in to CERN's eduVPN in your browser within {LOGIN_SECONDS // 60} minutes:\n\n"
        f"    http://127.0.0.1:{short}/\n\n"
        "Approve eduVPN for Linux, a click when your browser is still signed in at CERN; the page after it says "
        "when you are done. From another machine, forward the "
        "ports first, and keep it running:\n\n"
        f"    ssh -N -L {port}:127.0.0.1:{port} -L {short}:127.0.0.1:{short} {socket.getfqdn()}\n"
    )


def serve_redirect(port: int, url: str) -> http.server.HTTPServer:
    """Serve http://127.0.0.1:`port`/, any free port for 0, which sends a browser to `url`, in a thread until shut
    down.
    """

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", url)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  the signature of the base class
            pass

    server = http.server.HTTPServer(("127.0.0.1", port), Redirect)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def session(settings: CernConfig) -> dict[str, Any] | None:
    """Return the eduVPN session of the last sign-in, with when it ends, or None before the first."""
    try:
        found: dict[str, Any] = json.loads((settings.private() / "eduvpn-session.json").read_text())
    except (OSError, ValueError):
        return None
    return found


def wireproxy_config(wireguard: str, port: int, password: str) -> str:
    """Return wireproxy's configuration: eduVPN's WireGuard one, with the DNS servers of its DNS line alone, as
    wireproxy takes no search domain, and an HTTP proxy on 127.0.0.1:`port` behind `password`.
    """
    lines = []
    for line in wireguard.splitlines():
        key, _, value = line.partition("=")
        if key.strip().lower() == "dns":
            servers = []
            for entry in value.split(","):
                try:
                    servers.append(str(ipaddress.ip_address(entry.strip().translate(TRANSLATE))))
                except ValueError:
                    continue  # a search domain, such as cern.ch
            line = f"DNS = {', '.join(servers)}"
        lines.append(line)
    lines += ["", "[http]", f"BindAddress = 127.0.0.1:{port}", f"Username = {PROXY_USER}", f"Password = {password}"]
    return "\n".join(lines) + "\n"


def host_file(settings: CernConfig, name: str) -> Path:
    """Return file `name` of the tunnel of this machine, such as tunnel.json: each machine has its own."""
    stem, _, suffix = name.partition(".")
    return settings.private() / f"{stem}-{socket.gethostname()}.{suffix}"


def tunnel(settings: CernConfig) -> dict[str, Any] | None:
    """Return the tunnel of this machine, with its process, port and password, or None when it does not run."""
    try:
        found: dict[str, Any] = json.loads(host_file(settings, "tunnel.json").read_text())
        command = Path(f"/proc/{int(found['pid'])}/cmdline").read_bytes()
    except (OSError, ValueError, KeyError):
        return None
    # The process of that number is still our wireproxy, and not another that took its number since.
    if str(host_file(settings, "wireproxy.conf")).encode() not in command:
        return None
    return found


def elsewhere(settings: CernConfig, ends: float) -> str | None:
    """Return another machine that runs a tunnel of the session that `ends`, by its file, or None."""
    mine = host_file(settings, "tunnel.json").name
    for path in sorted(settings.private().glob("tunnel-*.json")):
        try:
            found = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if path.name != mine and found.get("ends") == ends:
            return path.name.removeprefix("tunnel-").removesuffix(".json")
    return None


def free_port() -> int:
    """Return a port of 127.0.0.1 that nothing listens on now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def wireproxy_binary(settings: CernConfig) -> str:
    """Return the path of wireproxy, or raise how to build it."""
    found = shutil.which(settings.wireproxy) or (settings.wireproxy if Path(settings.wireproxy).is_file() else None)
    if found is None:
        raise GatewayError(
            f"wireproxy is missing ({settings.wireproxy}): build it with "
            "`GOBIN=DIR go install github.com/windtf/wireproxy/cmd/wireproxy@v1.1.3` and set cern.wireproxy."
        )
    return found


def up(settings: CernConfig) -> dict[str, Any]:
    """Start the tunnel on this machine, or restart it on the configuration of a newer sign-in, and return its
    state. It needs a session that lasts, which no other machine's tunnel uses.
    """
    found = session(settings)
    wireguard = settings.private() / "eduvpn-wireguard.conf"
    if found is None or not wireguard.is_file():
        raise GatewayError("No eduVPN session: sign in first, with `f9-swarm cern vpn login`.")
    if float(found["ends"]) <= time.time():
        raise GatewayError("The eduVPN session is over: sign in again, with `f9-swarm cern vpn login`.")
    running = tunnel(settings)
    if running is not None and running.get("ends") == found["ends"]:
        return running
    other = elsewhere(settings, found["ends"])
    if other is not None:
        raise GatewayError(
            f"A tunnel of this sign-in runs on {other}, and two on one WireGuard key knock each other out: stop it "
            "there with `f9-swarm cern vpn down`, or sign in again here, with `f9-swarm cern vpn login`, for a key "
            "of this machine's own."
        )
    down(settings)  # a tunnel of an older session, which no longer gets through
    binary = wireproxy_binary(settings)
    port = free_port()
    password = secrets.token_urlsafe(24)
    config = wireproxy_config(wireguard.read_text(), port, password)
    path = write_private(settings, host_file(settings, "wireproxy.conf").name, config)
    log_path = host_file(settings, "wireproxy.log")
    log = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # of every keepalive: one per tunnel
    try:
        process = subprocess.Popen(
            [binary, "-c", str(path)], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True
        )
    finally:
        os.close(log)
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise GatewayError(f"wireproxy stopped at once: see {log_path}.")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                break
        except OSError:
            time.sleep(0.2)
    else:
        process.kill()
        raise GatewayError(f"wireproxy did not listen within {START_SECONDS:g} s: see {log_path}.")
    state = {"pid": process.pid, "port": port, "password": password, "started": time.time(), "ends": found["ends"]}
    write_private(settings, host_file(settings, "tunnel.json").name, json.dumps(state))
    return state


def down(settings: CernConfig) -> bool:
    """Stop the tunnel of this machine, and return whether one ran."""
    running = tunnel(settings)
    host_file(settings, "tunnel.json").unlink(missing_ok=True)
    if running is None:
        return False
    try:
        os.kill(int(running["pid"]), signal.SIGTERM)
    except OSError:
        return False
    return True


def proxy_url(settings: CernConfig) -> str:
    """Return the URL of the tunnel's proxy, with its password, or raise how to start it."""
    running = tunnel(settings)
    if running is None:
        raise GatewayError(
            "The eduVPN tunnel to CERN does not run on this machine: start it with `f9-swarm cern vpn up`, after "
            "`f9-swarm cern vpn login` if the session of 12 hours is over."
        )
    if float(running.get("ends", 0)) <= time.time():
        raise GatewayError("The eduVPN session is over: sign in again with `f9-swarm cern vpn login`.")
    return f"http://{PROXY_USER}:{running['password']}@127.0.0.1:{running['port']}"


def reachable(settings: CernConfig, timeout: float = 15.0) -> bool:
    """Return whether the gateway answers within `timeout` seconds, through the proxy of the section."""
    try:
        proxy = gateway.proxy_url(settings)
    except GatewayError:
        return False
    try:
        httpx.get(f"{settings.url}/models", proxy=proxy, timeout=timeout)
    except httpx.HTTPError:
        return False
    return True  # any answer, a refusal without a key too, means the way is open
