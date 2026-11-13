"""The code base: the git repositories the users add, which every agent reads, each with its graph by graphify.

A user adds a repository on the Code base page of the website, or with `f9-swarm code add URL`: their runner clones it
with their ssh key into a folder of `swarm.code_dir` on ceph, where everyone, every agent and the daemon read it. Any
user updates it, or switches it to another branch: their runner fetches it and checks the branch out as it is on the
remote, so a repository of the code base is always a branch of its remote, never changed here and never pushed. After
each change the daemon draws its graph with graphify, beside it: every file, class and function, what calls, imports
and inherits what, and its communities, from the code alone, with no model. The agents of the subforums, the users'
subagents and their own Claude Code search the graph, explain a symbol by what it connects to, and read the files,
through the daemon.
"""

import json
import os
import posixpath
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from f9_swarm.log import logger

if TYPE_CHECKING:
    from f9_swarm.swarm.board import Board
    from f9_swarm.swarm.pool import Pool

SETTING = "code_base"  # the setting of the whole board that keeps the repositories
KIND = "code"  # the kind of the board's events that keep who added, updated and removed which repository
GRAPHS = ".graphs"  # the folder of the code base with each repository's graph, which the daemon writes
CODE = "code-base"  # the readiness of the code base, for a runner: of a version that clones, with git
GIT_SECONDS = 1200.0  # for a runner's clone or update of a repository
INDEX_SECONDS = 1800.0  # for graphify to draw a repository's graph
QUERY_SECONDS = 60.0  # for graphify to answer a search or an explanation
START_SECONDS = 600.0  # for graphify's server to load a repository's graph: one of 0.7 GB took half a minute, idle
# graphify on the daemon's pc, which serves a model too: a graph drawn by few processes, at the lowest priority, so
# that it takes only what the pc has spare; a search, which an agent waits for, below the daemon all the same.
WORKERS = 4
DRAWING = ["nice", "-n", "19"]
ASKING = ["nice", "-n", "10"]
IDLE_SECONDS = 600.0  # a repository's graph stays loaded this long after its last search, for the next ones
# The largest graph.json graphify loads, to search it or to draw it anew, rather than its 512 MiB: athena's is 0.7 GB,
# and a graph of that size holds some 1.5 GB of memory while it is loaded.
GRAPH_BYTES = 1 << 30
TOP = 15  # the most connected symbols, and the largest communities, of a repository's overview
COMMUNITIES = "communities.json"  # beside a graph: its communities' ids, names and sizes
# Beside a graph: graphify's mark of its page as not drawn anew yet, which it sets before it draws and clears once it
# has drawn the page; it stays for a graph too big for a page.
STALE = ".graph.html.stale"
PROTOCOL = "2025-06-18"  # of MCP, which graphify's server speaks
OUTPUT_CHARS = 4000  # of what git said when it failed, kept to say why
READ_CHARS = 20000  # of a file that code_read gives at once, a page
LISTED = 500  # entries of a folder that code_read lists at most
BUDGET = 2000  # tokens of a search's answer, by default
# A repository's name, its path on its host, such as atlas/athena: parts of letters, digits, '.', '_' and '-', each
# from a letter or a digit, so that none goes up a folder.
NAME = re.compile(r"^(?=.{1,200}$)[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*$")
BRANCH = re.compile(r"^(?!-)(?!.*\.\.)(?!.*//)(?!.*@\{)[A-Za-z0-9._/+-]{1,200}(?<![./])(?<!\.lock)$")
GITLAB = re.compile(r"^https://gitlab\.cern\.ch/([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+?)(?:\.git)?/?(?:/-/.*)?$")
SSH_URL = re.compile(r"^ssh://[A-Za-z0-9._-]+@[A-Za-z0-9.-]+(?::\d+)?/[A-Za-z0-9._/~-]+$")
SCP_URL = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[A-Za-z0-9._~-][A-Za-z0-9._/~-]*$")
HTTPS_URL = re.compile(r"^https://[A-Za-z0-9.-]+(?::\d+)?/[A-Za-z0-9._/~-]+$")
# Every git command of a runner: no local or command transports, which would read the runner's files or run commands,
# such as of a submodule's URL; never a password asked; and the repository another user cloned is safe here.
GUARDS = ["-c", "protocol.file.allow=never", "-c", "protocol.ext.allow=never", "-c", "credential.helper="]
NO_PUSH = "push-is-disabled"  # the push URL of every repository: a push goes nowhere


class CodeError(RuntimeError):
    """A repository could not be cloned, updated, removed, searched or read."""


class Missing(CodeError):
    """The code base has no such repository."""


class ServerError(CodeError):
    """graphify's server of a graph did not answer: it stopped, timed out, or said what is no answer."""


def remote_of(url: str) -> tuple[str, str]:
    """Return the remote the runners clone `url` from, and the repository's name, its path on its host, such as
    atlas/athena, so that two forks of one repository are two: a gitlab.cern.ch https URL, even one of a page of the
    repository such as its tree, over ssh, as the runners have their keys there; another ssh or https URL as it is.
    ValueError for any other, such as a path or a file:// URL, which would read a runner's own files.
    """
    url = url.strip()
    found = GITLAB.match(url)
    if found:
        path = found[1].removesuffix(".git")
        remote = f"ssh://git@gitlab.cern.ch:7999/{path}.git"
    elif (SSH_URL.match(url) or HTTPS_URL.match(url)) and not url.startswith("https://gitlab.cern.ch/"):
        remote = url.rstrip("/")
        path = re.sub(r"^[a-z]+://[^/]+/", "", remote)
    elif SCP_URL.match(url):
        remote = url.rstrip("/")
        path = remote.split(":", 1)[1]
    else:
        raise ValueError(
            f"{url or 'No URL'} is no repository the code base clones: give its https URL, such as "
            "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML, or its ssh URL."
        )
    name = path.strip("/").removesuffix(".git")
    if not NAME.match(name):
        raise ValueError(
            f"{name} is no name for a repository of the code base: parts of letters, digits, '.', '_' and '-'."
        )
    return remote, name


def branch_of(text: str) -> str:
    """Return `text` as a branch name, ValueError when git would refuse it, or it could pass for an option."""
    text = text.strip()
    if not BRANCH.match(text):
        raise ValueError(f"{text or 'No branch'} is no branch name.")
    return text


@dataclass
class Repo:
    """A repository of the code base: where it comes from, its branch and commit, and its graph."""

    name: str
    url: str  # as the user gave it
    remote: str  # as the runners clone it
    branch: str  # "" until its clone says the remote's default
    added_by: str
    added: float
    state: str = "cloning"  # cloning, updating, ready, or failed: of its last clone or update
    error: str = ""  # why the last one failed
    updated: float = 0.0
    updated_by: str = ""
    commit: str = ""
    subject: str = ""
    committed: float = 0.0
    branches: list[str] = field(default_factory=list)  # the remote's branches, as of the last fetch
    submodules: list[dict[str, str]] = field(default_factory=list)  # left out: the path and URL of each, to add
    graph: dict[str, Any] = field(default_factory=dict)  # state (indexing, ready, failed), nodes, edges, communities

    @property
    def busy(self) -> bool:
        """Return whether a runner clones or updates it now."""
        return self.state in ("cloning", "updating")


def load(text: str) -> dict[str, Repo]:
    """Return the repositories of the JSON `text`, by name; none when it is empty or not theirs."""
    try:
        data = json.loads(text or "[]")
    except ValueError:
        return {}
    found = {}
    for item in data if isinstance(data, list) else []:
        try:
            repo = Repo(**item)
        except TypeError:
            continue
        found[repo.name] = repo
    return found


def dump(repos: dict[str, Repo]) -> str:
    """Return `repos` as JSON, for the board."""
    return json.dumps([asdict(repo) for repo in repos.values()], sort_keys=True)


# A runner's part: the git commands of the user who asked, on the shared folder.


def git(folder: Path, args: list[str], timeout: float, cwd: Path | None = None) -> str:
    """Run git `args` on repository `folder` with GUARDS, as its group may change it, and return what it said;
    CodeError with why when it fails.
    """
    env = {
        **os.environ, "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new",
    }  # fmt: skip
    command = ["git", *GUARDS, "-c", f"safe.directory={folder}", *args]
    # Its files writable by the group, whoever updates the repository after.
    wrapped = ["sh", "-c", 'umask 002 && exec "$0" "$@"', *command]
    try:
        done = subprocess.run(wrapped, cwd=cwd or folder, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CodeError(f"git {args[0]} took more than {timeout:.0f} s.") from None
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip()
        raise CodeError(f"git {args[0]} failed: {said[-OUTPUT_CHARS:]}")
    return done.stdout


def state_of(folder: Path, timeout: float) -> dict[str, Any]:
    """Return what repository `folder` is now: its branch, its commit with its subject and time, the remote's
    branches as of its last fetch, and its submodules, which it leaves out: the path and the URL of each.
    """
    branch = git(folder, ["rev-parse", "--abbrev-ref", "HEAD"], timeout).strip()
    commit, subject, committed = git(folder, ["log", "-1", "--format=%H%x00%s%x00%ct"], timeout).strip().split("\0")
    refs = git(folder, ["for-each-ref", "--format=%(refname:short)", "refs/remotes/origin"], timeout).split()
    branches = sorted(ref.removeprefix("origin/") for ref in refs if ref.startswith("origin/") and ref != "origin/HEAD")
    return {
        "branch": branch,
        "commit": commit,
        "subject": subject,
        "committed": float(committed),
        "branches": branches,
        "submodules": submodules_of(folder, timeout),
    }


def submodules_of(folder: Path, timeout: float) -> list[dict[str, str]]:
    """Return the submodules of repository `folder`, by its .gitmodules: the path and the URL of each, a relative URL
    as it resolves against the repository's own; none without a .gitmodules.
    """
    if not (folder / ".gitmodules").is_file():
        return []
    try:
        said = git(folder, ["config", "--file", ".gitmodules", "--get-regexp", r"^submodule\..*\.(path|url)$"], timeout)
    except CodeError:
        return []  # one without any path or URL
    entries: dict[str, dict[str, str]] = {}
    for line in said.splitlines():
        key, _, value = line.partition(" ")
        name, _, field_name = key.removeprefix("submodule.").rpartition(".")
        entries.setdefault(name, {})[field_name] = value.strip()
    origin = git(folder, ["remote", "get-url", "origin"], timeout).strip()
    return [
        {"path": entry["path"], "url": resolve_url(origin, entry["url"])}
        for entry in entries.values()
        if entry.get("path") and entry.get("url")
    ]


def resolve_url(base: str, url: str) -> str:
    """Return submodule URL `url` of a repository cloned from `base`: a relative one, such as ../athena.git, as it
    resolves against `base`, of ssh or https, or of the scp form such as git@host:group/repo.git; another as it is.
    """
    if not url.startswith(("./", "../")):
        return url
    found = re.match(r"^([a-z+]+://[^/]+/|[^@/:]+@[^:/]+:)(.*)$", base)
    prefix, path = (found[1], found[2]) if found else ("", base)
    return prefix + posixpath.normpath(posixpath.join(path.rstrip("/"), url))  # as git does: ../x beside the repository


def clone(folder: Path, remote: str, branch: str, timeout: float) -> dict[str, Any]:
    """Clone `remote` into `folder`, of `branch` or else its default, writable by the group and never pushed, without
    its submodules, which are repositories of their own; return what it is now.
    """
    chosen = ["--branch", branch] if branch else []
    shared = ["--config", "core.sharedRepository=group"]
    # The folder of its group, such as atlas, which another user's runner adds to: writable by the group too.
    subprocess.run(["sh", "-c", 'umask 002 && exec mkdir -p -- "$0"', str(folder.parent)], check=True, timeout=60)
    git(folder, ["clone", *shared, *chosen, "--", remote, str(folder)], timeout, cwd=folder.parent)
    git(folder, ["remote", "set-url", "--push", "origin", NO_PUSH], timeout)
    return state_of(folder, timeout)


def sync(folder: Path, remote: str, branch: str, timeout: float) -> dict[str, Any]:
    """Bring repository `folder` to `branch` as it is on its remote now, its changes here, if any, dropped, without
    its submodules; clone it when it is no repository yet. Return what it is now.
    """
    if not (folder / ".git").exists():
        if folder.exists():
            shutil.rmtree(folder)  # a clone that broke off
        return clone(folder, remote, branch, timeout)
    git(folder, ["fetch", "--prune", "origin"], timeout)
    branch = branch or state_of(folder, timeout)["branch"]
    git(folder, ["checkout", "--force", "-B", branch, f"origin/{branch}", "--"], timeout)
    return state_of(folder, timeout)


def prune(root: Path, folder: Path) -> None:
    """Remove the folders between `root` and `folder`, gone, that are empty now, such as a group's of its last
    repository.
    """
    for parent in folder.relative_to(root).parents:
        if parent == Path("."):
            return
        try:
            (root / parent).rmdir()
        except OSError:
            return  # not empty: another repository of the group is in it


def run_job(job: dict[str, Any], code_dir: str) -> list[Any]:
    """Do the code base's job `job` on a runner, of the daemon: clone or update a repository, or remove its folder, in
    `code_dir` alone; return its result as the daemon takes it: done and what the repository is now, or fail and why.
    """
    try:
        root = Path(code_dir) if code_dir else None
        folder = Path(str(job["dir"]))
        if root is None or not folder.is_relative_to(root) or not NAME.match(folder.relative_to(root).as_posix()):
            raise CodeError(f"{folder} is not a folder of the code base here ({code_dir or 'none'}).")
        action = str(job["action"])
        if action == "remove":
            if folder.exists():
                shutil.rmtree(folder)
            prune(root, folder)
            return ["done", 0, "{}"]
        branch = branch_of(str(job["branch"])) if job.get("branch") else ""
        remote = str(job["remote"])
        if action == "clone":
            found = clone(folder, remote, branch, GIT_SECONDS)
        elif action == "sync":
            found = sync(folder, remote, branch, GIT_SECONDS)
        else:
            raise CodeError(f"No action {action} of the code base.")
        return ["done", 0, json.dumps(found)]
    except (CodeError, ValueError, KeyError, OSError) as e:
        return ["fail", None, str(e)[-OUTPUT_CHARS:]]


# The daemon's part: the repositories on the board, their git work handed to the runners, and their graphs.


class GraphServer:
    """graphify's server of the graph of one repository, graphify-mcp over stdio: started for a search, it loads the
    graph once and answers the searches that follow at once, one at a time, until the daemon stops it.
    """

    def __init__(self, command: list[str], cwd: Path, env: dict[str, str]) -> None:
        try:
            self.process = subprocess.Popen(
                command, cwd=cwd, env=env, text=True, bufsize=1,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )  # fmt: skip
        except OSError as e:
            raise ServerError(f"graphify's server did not start: {e}") from None
        self.lock = threading.Lock()  # one question at a time
        self.used = time.monotonic()  # when it last answered: the daemon stops it IDLE_SECONDS later
        self.ident = 0
        hello = {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "f9-swarm", "version": "1"}}
        with self.lock:
            self._call("initialize", hello, START_SECONDS)  # it answers once it has loaded the graph
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def alive(self) -> bool:
        """Return whether the server runs."""
        return self.process.poll() is None

    def _send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None  # noqa: S101  it was started with a pipe
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def _call(self, method: str, params: dict[str, Any], seconds: float) -> dict[str, Any]:
        """Return the result of `method` with `params`, under the lock: a server that takes more than `seconds` is
        stopped, and CodeError says so, as it does when it stopped by itself.
        """
        self.ident += 1
        timer = threading.Timer(seconds, self.process.kill)
        timer.start()
        try:
            self._send({"jsonrpc": "2.0", "id": self.ident, "method": method, "params": params})
            assert self.process.stdout is not None  # noqa: S101  it was started with a pipe
            for line in self.process.stdout:
                found = json.loads(line)
                if found.get("id") != self.ident:
                    continue  # a notification of the server's, such as a log line
                if "error" in found:
                    raise ServerError(f"graphify's server: {found['error'].get('message', found['error'])}")
                return dict(found.get("result") or {})
        except (OSError, ValueError) as e:
            raise ServerError(f"graphify's server failed: {e}") from None
        finally:
            timer.cancel()
        raise ServerError("graphify's server stopped without an answer.")

    def tool(self, name: str, arguments: dict[str, Any]) -> str:
        """Return the text of tool `name` with `arguments`; CodeError when it fails."""
        with self.lock:
            self.used = time.monotonic()  # its 10 minutes start again, and no search lasts them
            result = self._call("tools/call", {"name": name, "arguments": arguments}, QUERY_SECONDS)
        text = "\n".join(
            str(part.get("text", "")) for part in result.get("content") or [] if part.get("type") == "text"
        )
        if result.get("isError"):
            raise CodeError(text or f"graphify's {name} failed.")
        return text

    def stop(self) -> None:
        """Stop the server: it ends at the end of its input, else is killed."""
        try:
            if self.process.stdin is not None:
                self.process.stdin.close()
            self.process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait()


class CodeBase:
    """The code base on the daemon: its repositories, kept on the board; their clones and updates, handed to the runner
    of the user who asks; and their graphs, which graphify draws here, one at a time.
    """

    def __init__(self, folder: Path, board: "Board", pool: "Pool", graphify: str = "") -> None:
        self.folder = folder
        self.graphs = folder / GRAPHS
        self.board = board
        self.pool = pool
        self.graphify = graphify
        self._lock = threading.Lock()
        self.repos = load(board.swarm_setting(SETTING))
        self._queue: queue.Queue[str] = queue.Queue()
        self._servers: dict[str, GraphServer] = {}  # graphify's servers of the graphs searched lately, by repository
        self._starts: dict[str, threading.Lock] = {}  # held while a repository's server starts
        threading.Thread(target=self._index_forever, daemon=True, name="code-graphs").start()
        for repo in self.repos.values():  # the daemon stopped meanwhile: what ran then is over
            if repo.busy:
                repo.state, repo.error = "failed", "The daemon restarted meanwhile: update it again."
            if repo.graph.get("state") == "indexing":
                self._queue.put(repo.name)
        self._save()

    def _save(self) -> None:
        """Keep the repositories on the board."""
        with self._lock:
            text = dump(self.repos)
        self.board.set_swarm_setting(SETTING, text)

    def _get(self, name: str) -> Repo:
        repo = self.repos.get(name)
        if repo is None:
            raise Missing(f"No repository {name} in the code base.")
        return repo

    def resolve(self, name: str) -> str:
        """Return the whole name of repository `name`: itself, or the one repository whose name ends with it, such as
        ijs-f9-ljubljana/SeeSawML of SeeSawML; Missing when none is, CodeError when several are, such as two forks.
        """
        name = name.strip().strip("/")
        with self._lock:
            if name in self.repos:
                return name
            ends = sorted(whole for whole in self.repos if whole.endswith(f"/{name}"))
        if not ends:
            raise Missing(f"No repository {name or 'named'} in the code base.")
        if len(ends) > 1:
            raise CodeError(
                f"{len(ends)} repositories are named {name}: {', '.join(ends)}. Name one by its whole name."
            )
        return ends[0]

    def listing(self) -> list[dict[str, Any]]:
        """Return the repositories, the latest added first, each with its folder, and its submodules each with the
        name it has as a repository of the code base, and whether it is one already.
        """
        with self._lock:
            repos = sorted(self.repos.values(), key=lambda repo: -repo.added)
            listed = []
            for repo in repos:
                submodules = []
                for sub in repo.submodules:
                    try:
                        whole = remote_of(sub["url"])[1]
                    except ValueError:
                        whole = ""  # a URL the code base clones nothing of
                    submodules.append({**sub, "name": whole, "added": whole in self.repos})
                listed.append({**asdict(repo), "folder": str(self.folder / repo.name), "submodules": submodules})
            return listed

    def add(self, user: str, url: str, branch: str = "") -> dict[str, Any]:
        """Add the repository of `url` for `user`, of `branch` or its default: their runner clones it. Return it."""
        remote, name = remote_of(url)
        chosen = branch_of(branch) if branch.strip() else ""
        with self._lock:
            if name in self.repos:
                raise CodeError(f"{name} is in the code base already: update it there, or switch its branch.")
            repo = Repo(name, url.strip(), remote, chosen, user, time.time())
            self.repos[name] = repo
            asked = asdict(repo)  # as it is now: the clone changes it
        self._save()
        self.board.log(KIND, user, name, f"{user} added {name} to the code base, from {url.strip()}")
        threading.Thread(
            target=self._git, args=(user, name, "clone", chosen), daemon=True, name=f"clone-{name}"
        ).start()
        return asked

    def update(self, user: str, name: str, branch: str = "") -> dict[str, Any]:
        """Update repository `name` for `user` to its branch as it is on its remote now, or switch it to `branch`:
        their runner fetches it and checks the branch out. Return it.
        """
        name = self.resolve(name)
        chosen = branch_of(branch) if branch.strip() else ""
        with self._lock:
            repo = self._get(name)
            if repo.busy:
                raise CodeError(f"{name} is being {'cloned' if repo.state == 'cloning' else 'updated'} now.")
            repo.state, repo.error = "updating", ""
            target = chosen or repo.branch
            asked = asdict(repo)  # as it is now: the update changes it
        self._save()
        did = f"switched {name} to {chosen}" if chosen and chosen != asked["branch"] else f"updated {name}"
        self.board.log(KIND, user, name, f"{user} {did}")
        threading.Thread(target=self._git, args=(user, name, "sync", target), daemon=True, name=f"sync-{name}").start()
        return asked

    def remove(self, user: str, name: str, master: bool = False) -> str:
        """Remove repository `name`, its folder and its graph: of `user`, who added it, or a master. Return its whole
        name.
        """
        name = self.resolve(name)
        with self._lock:
            repo = self._get(name)
            if repo.added_by != user and not master:
                raise PermissionError(f"{repo.added_by} added {name}: they remove it, or a master does.")
            if repo.busy:
                raise CodeError(f"{name} is being cloned or updated now: remove it once that is over.")
        job = {"kind": "code", "action": "remove", "dir": str(self.folder / name)}
        status, _, output = self.pool.git(user, job, GIT_SECONDS)
        if status != "done":
            raise CodeError(f"The folder of {name} was not removed: {output}")
        self._drop(name)
        shutil.rmtree(self.graphs / name, ignore_errors=True)
        prune(self.graphs, self.graphs / name)
        with self._lock:
            self.repos.pop(name, None)
        self._save()
        self.board.log(KIND, user, name, f"{user} removed {name} from the code base")
        return name

    def reindex(self, name: str) -> dict[str, Any]:
        """Draw the graph of repository `name` again, after the others that wait. Return it."""
        name = self.resolve(name)
        with self._lock:
            repo = self._get(name)
            if repo.state != "ready":
                raise CodeError(f"{name} is not cloned and up to date: update it first.")
            repo.graph = {**repo.graph, "state": "indexing", "error": ""}
            asked = asdict(repo)  # as it is now: the drawing changes it
        self._save()
        self._queue.put(name)
        return asked

    def _git(self, user: str, name: str, action: str, branch: str) -> None:
        """Have the runner of `user` clone or update repository `name` to `branch`, then draw its graph."""
        repo = self._get(name)
        job = {
            "kind": "code",
            "action": action,
            "dir": str(self.folder / name),
            "remote": repo.remote,
            "branch": branch,
        }
        status, _, output = self.pool.git(user, job, GIT_SECONDS)
        with self._lock:
            if name not in self.repos:
                return
            if status != "done":
                repo.state, repo.error = "failed", output
            else:
                found = json.loads(output)
                repo.state, repo.error, repo.updated, repo.updated_by = "ready", "", time.time(), user
                repo.branch, repo.commit, repo.subject = found["branch"], found["commit"], found["subject"]
                repo.committed, repo.branches = found["committed"], found["branches"]
                repo.submodules = list(found.get("submodules") or [])  # none from a runner of a version before
                repo.graph = {**repo.graph, "state": "indexing", "error": ""}
        self._save()
        if status == "done":
            self._queue.put(name)
        else:
            logger.warning(f"The code base's {action} of {name} for {user} failed: {output[:300]}")

    def _index_forever(self) -> None:
        """Draw the graphs that wait, one at a time, as long as the daemon runs."""
        while True:
            name = self._queue.get()
            try:
                self._index(name)
            except Exception as e:  # noqa: BLE001  a graph that fails must not stop the others
                logger.warning(f"The graph of {name} was not drawn: {e}")

    def _index(self, name: str) -> None:
        """Draw the graph of repository `name` with graphify, beside it, from its code alone."""
        with self._lock:
            repo = self.repos.get(name)
        if repo is None:
            return
        out = self.graphs / name
        graph: dict[str, Any] = {"state": "failed", "built": time.time(), "commit": repo.commit}
        if not self.graphify:
            graph["error"] = "The swarm has no graphify: set swarm.graphify in its config."
        else:
            out.mkdir(parents=True, exist_ok=True)
            try:
                done = subprocess.run(
                    [*DRAWING, self.graphify, "update", ".", "--force"], cwd=self.folder / name, env=self._env(out),
                    capture_output=True, text=True, timeout=INDEX_SECONDS,
                )  # fmt: skip
                said = (done.stderr or done.stdout).strip()[-OUTPUT_CHARS:]
                if done.returncode == 0:
                    data = json.loads((out / "graph.json").read_text(encoding="utf-8"))
                    (out / COMMUNITIES).write_text(json.dumps(communities_of(data)))  # their names, for code_community
                    graph.update(counts(data), state="ready", page=not (out / STALE).exists())
                else:
                    graph["error"] = said or f"graphify ended with code {done.returncode}"
            except (OSError, subprocess.TimeoutExpired, ValueError) as e:
                graph["error"] = str(e)
        with self._lock:
            if name in self.repos:
                self.repos[name].graph = graph
        self._save()
        self._drop(name)  # its server holds the graph before: the next search loads this one
        logger.info(f"The graph of {name}: {graph.get('nodes', 0)} nodes, {graph['state']}")

    def _env(self, out: Path) -> dict[str, str]:
        """Return the environment of graphify: its output and home in `out`, no tips, and none of the daemon's keys,
        so that it never calls a model.
        """
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(out / "home"), "GRAPHIFY_OUT": str(out),
            "GRAPHIFY_NO_TIPS": "1", "GRAPHIFY_MAX_WORKERS": str(WORKERS), "GRAPHIFY_MAX_GRAPH_BYTES": str(GRAPH_BYTES),
            "LANG": "C.UTF-8", "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*",
        }  # fmt: skip

    def _graph(self, name: str) -> Path:
        """Return the graph of repository `name`, CodeError when it has none yet."""
        repo = self._get(name)
        path = self.graphs / name / "graph.json"
        if repo.graph.get("state") != "ready" or not path.is_file():
            raise CodeError(
                f"{name} has no graph yet: {repo.graph.get('error') or 'graphify draws it after its clone'}."
            )
        return path

    def _ask(self, name: str, tool: str, arguments: dict[str, Any]) -> str:
        """Return the answer of tool `tool` of graphify's server of the graph of repository `name`, with `arguments`:
        of the one that runs, else of one started now, which loads the graph and keeps it for the searches that follow.
        A server that fails is dropped, and the next search starts another.
        """
        server = self._server(name)
        try:
            said = server.tool(tool, arguments)
        except ServerError:  # a server that failed goes; an answer that says no, such as of a name no node has, stays
            self._drop(name, server)
            raise
        return said.strip() or f"graphify found nothing in {name}."

    def _server(self, name: str) -> GraphServer:
        """Return graphify's server of the graph of repository `name`: the one that runs, else one started now. One
        starts at a time for a repository, as it loads the whole graph: the searches that come meanwhile, of any user or
        agent, wait for it rather than load the graph again.
        """
        graph = self._graph(name)
        with self._lock:
            start = self._starts.setdefault(name, threading.Lock())
        with start:
            with self._lock:
                server = self._servers.get(name)
                if server is not None and server.alive():
                    return server
            command = [*ASKING, str(Path(self.graphify).with_name("graphify-mcp")), "--graph", str(graph)]
            server = GraphServer(command, self.folder / name, self._env(graph.parent))
            with self._lock:
                self._servers[name] = server
            return server

    def _drop(self, name: str, server: "GraphServer | None" = None) -> None:
        """Stop the server of the graph of repository `name`, or that one alone when it is `server`."""
        with self._lock:
            found = self._servers.get(name)
            if found is None or (server is not None and found is not server):
                return
            del self._servers[name]
        found.stop()

    def reap(self) -> list[str]:
        """Stop the servers of the graphs searched no more for IDLE_SECONDS; return their repositories."""
        now = time.monotonic()
        with self._lock:
            idle = [
                name for name, server in self._servers.items() if now - server.used > IDLE_SECONDS or not server.alive()
            ]
        for name in idle:
            self._drop(name)
        return idle

    def close(self) -> None:
        """Stop every server of a graph, as the daemon stops."""
        with self._lock:
            names = list(self._servers)
        for name in names:
            self._drop(name)

    def search(self, name: str, question: str, budget: int = BUDGET) -> str:
        """Return the part of the graph of repository `name` that answers `question`: its nodes, the files and lines
        they are at, and how they connect.
        """
        name = self.resolve(name)
        if not question.strip():
            return self._overview(name)
        budget = max(200, min(int(budget), 20000))
        return self._ask(name, "query_graph", {"question": question.strip(), "depth": 2, "token_budget": budget})

    def _overview(self, name: str) -> str:
        """Return what repository `name` is made of, for a first look: its counts, its most connected symbols, which
        everything flows through, and its largest communities, by id.
        """
        stats = self._ask(name, "graph_stats", {})
        hubs = self._ask(name, "god_nodes", {"top_n": TOP})
        largest = ", ".join(f"{ident} {label} ({size})" for ident, label, size in self._communities(name)[:TOP])
        return (
            f"{stats}\n\n{hubs}\n\nThe largest communities, by id: {largest or 'none'}.\n\nNext: code_community for a "
            "community's members, code_explain for a symbol, code_path for how two connect, code_search with a question."
        )

    def _communities(self, name: str) -> list[list[Any]]:
        """Return the communities of the graph of repository `name`, as communities_of gives them; none without."""
        try:
            return list(json.loads((self._graph(name).parent / COMMUNITIES).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return []

    def path(self, name: str, source: str, target: str) -> str:
        """Return how symbols `source` and `target` of repository `name` connect: the shortest path between them in its
        graph, hop by hop, with how sure each hop is.
        """
        name = self.resolve(name)
        if not source.strip() or not target.strip():
            raise CodeError("Name the two symbols, such as two classes or functions.")
        return self._ask(name, "shortest_path", {"source": source.strip(), "target": target.strip()})

    def community(self, name: str, which: str, budget: int = BUDGET) -> str:
        """Return the members of community `which` of repository `name`, by its id or its name, each with its file."""
        name = self.resolve(name)
        which = which.strip()
        if which.isdigit():
            ident = int(which)
        else:
            found = [entry for entry in self._communities(name) if str(entry[1]).lower() == which.lower()]
            if not found:
                largest = ", ".join(f"{entry[0]} {entry[1]}" for entry in self._communities(name)[:TOP])
                raise CodeError(f"No community {which or 'named'} in {name}: the largest are {largest or 'none'}.")
            if len(found) > 1:
                ids = ", ".join(f"{entry[0]} ({entry[2]} nodes)" for entry in found)
                return f"Several communities of {name} are named {which}: {ids}. Ask for one by its id."
            ident = int(found[0][0])
        budget = max(200, min(int(budget), 20000))
        return self._ask(name, "get_community", {"community_id": ident, "token_budget": budget})

    def explain(self, name: str, symbol: str) -> str:
        """Return what symbol `symbol` of repository `name` is and what it connects to: what it calls, what calls it,
        what it imports and inherits, each with its file and line.
        """
        name = self.resolve(name)
        if not symbol.strip():
            raise CodeError("Name a file, class or function.")
        node = self._ask(name, "get_node", {"label": symbol.strip()})
        if not node.startswith("Node:"):  # several match, or none: graphify says which, and how to name one
            return node
        neighbors = self._ask(name, "get_neighbors", {"label": symbol.strip(), "token_budget": BUDGET})
        return f"{node}\n\n{neighbors}"

    def read(self, name: str, path: str = "", offset: int = 0) -> str:
        """Return file `path` of repository `name`, a page from `offset`; or a folder's entries, its root without
        `path`. Nothing of its .git, nor outside it.
        """
        name = self.resolve(name)
        root = (self.folder / self._get(name).name).resolve()
        target = (root / path.strip().lstrip("/")).resolve()
        if not target.is_relative_to(root) or ".git" in target.relative_to(root).parts:
            raise CodeError(f"{path} is no file of {name}.")
        if target.is_dir():
            entries = sorted(target.iterdir(), key=lambda entry: (not entry.is_dir(), entry.name))
            listed = [f"{entry.name}/" if entry.is_dir() else entry.name for entry in entries if entry.name != ".git"]
            more = f"\n... and {len(listed) - LISTED} more" if len(listed) > LISTED else ""
            where = target.relative_to(root).as_posix() if target != root else "its root"
            return f"{name}, {where}:\n" + "\n".join(listed[:LISTED]) + more
        if not target.is_file():
            raise CodeError(f"{path} is no file of {name}.")
        data = target.read_bytes()
        if b"\0" in data[:8000]:
            return f"{path} of {name} is a binary file of {len(data)} bytes."
        text = data.decode("utf-8", errors="replace")
        start = max(0, int(offset))
        page = text[start : start + READ_CHARS]
        left = len(text) - start - len(page)
        more = f"\n\n[{left} more characters: read on with offset {start + len(page)}]" if left > 0 else ""
        return page + more

    def graph_html(self, name: str) -> bytes:
        """Return the page of the graph of repository `name` that graphify draws, to look at in a browser."""
        name = self.resolve(name)
        page = self._graph(name).parent / "graph.html"
        if not page.is_file():
            raise CodeError(f"{name} has no page of its graph.")
        return page.read_bytes()


def counts(data: dict[str, Any]) -> dict[str, Any]:
    """Return how big graph `data`, of a graph.json, is: its nodes, edges and communities."""
    nodes = data.get("nodes") or []
    edges = data.get("links") or data.get("edges") or []
    communities = {node.get("community") for node in nodes if node.get("community") is not None}
    return {"nodes": len(nodes), "edges": len(edges), "communities": len(communities)}


def communities_of(data: dict[str, Any]) -> list[list[Any]]:
    """Return the communities of graph `data`, of a graph.json: the id, name and size of each, the largest first."""
    sizes: Counter[int] = Counter()
    names: dict[int, str] = {}
    for node in data.get("nodes") or []:
        ident = node.get("community")
        if ident is None:
            continue
        sizes[ident] += 1
        names.setdefault(ident, str(node.get("community_name") or f"Community {ident}"))
    return [[ident, names[ident], size] for ident, size in sorted(sizes.items(), key=lambda item: (-item[1], item[0]))]
