"""The code base: the git repositories the users add, which every agent reads, each indexed by codebase-memory-mcp.

A user adds a repository on the Code base page of the website, or with `f9-ai code add URL`: their runner clones it
with their ssh key into a folder of `swarm.code_dir` on ceph, where everyone, every agent and the daemon read it. Any
user updates it, or switches it to another branch: their runner fetches it and checks the branch out as it is on the
remote, so a repository of the code base is always a branch of its remote, never changed here and never pushed. After
each change the daemon indexes it with codebase-memory-mcp, from the code alone, with no model: every file, class and
function, what calls, imports and inherits what, with a search by words and by meaning. The agents of the subforums,
the users' subagents and their own Claude Code have its tools that read the index, through the daemon, and the users
look at it in its Lens, through the website.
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
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from f9_ai.log import logger

if TYPE_CHECKING:
    from f9_ai.swarm.board import Board
    from f9_ai.swarm.pool import Pool

SETTING = "code_base"  # the setting of the whole board that keeps the repositories
KIND = "code"  # the kind of the board's events that keep who added, updated and removed which repository
CODE = "code-base"  # the readiness of the code base, for a runner: of a version that clones, with git
GIT_SECONDS = 1200.0  # for a runner's clone or update of a repository
INDEX_SECONDS = 3600.0  # for codebase-memory-mcp to index a repository: athena took 4 minutes
QUERY_SECONDS = 60.0  # for one of its tools to answer, or one of its commands to run
# codebase-memory-mcp on the daemon's pc, which serves a model too: its daemon below F9 AI's, which every index and
# answer runs in, and an index by few processes, so that it takes what the pc has spare.
NICE = ["nice", "-n", "10"]
WORKERS = 4
ANSWER_CHARS = 30000  # of an answer of one of its tools, at most: a name that thousands of symbols have says it all
# The tools of codebase-memory-mcp that every agent and user has, by their names here: those that read the index. The
# daemon indexes a repository after each clone and update and deletes its index with it; nobody but the users writes
# into the index, which every agent shares: they write a repository's decision record in Lens.
TOOLS = {
    "code_search_graph": "search_graph",
    "code_search_code": "search_code",
    "code_query_graph": "query_graph",
    "code_trace_path": "trace_path",
    "code_get_code_snippet": "get_code_snippet",
    "code_get_file_outline": "get_file_outline",
    "code_get_architecture": "get_architecture",
    "code_get_graph_schema": "get_graph_schema",
    "code_detect_changes": "detect_changes",
    "code_compare_graphs": "compare_graphs",
    "code_index_status": "index_status",
    "code_check_index_coverage": "check_index_coverage",
    "code_manage_adr": "manage_adr",
}
# Their schemas, as codebase-memory-mcp of the version in the config lists them.
SCHEMAS = {tool["name"]: tool for tool in json.loads(Path(__file__).with_name("cbm_tools.json").read_text())}
REPOS = ("project", "base_project", "target_project")  # their parameters that name a repository
HIDDEN = ("config_path", "content", "section_updates")  # a file of any path; a record's text, which agents never write
# Their parameters that tune an answer's size or form, or page a part of it: not offered, as every agent carries the
# tools with each request, but passed on when an agent gives one, such as an answer that names it asks.
QUIET = (
    "format", "max_output_tokens", "debug", "diagnostics", "verbose", "expected_generation",
    "include_behavior_evidence", "semantic_limit", "semantic_offset", "raw_content_offset", "raw_limit", "raw_offset",
    "directory_limit", "directory_offset", "result_limit", "result_offset", "match_limit", "member_limit",
    "member_offset", "section_limit", "section_offset", "path_limit", "path_offset", "scope_limit", "scope_offset",
    "changed_cursor", "changed_limit", "changed_offset", "impact_cursor", "impact_offset", "module_cursor",
    "module_limit", "module_offset", "seed_cursor", "seed_limit", "seed_offset", "scan_limit", "fixpoint",
)  # fmt: skip
ADR_READS = ("outline", "get", "sections")  # the modes of manage_adr that read the record
OUTPUT_CHARS = 4000  # of what git said when it failed, kept to say why
READ_CHARS = 20000  # of a file that code_read gives at once, a page
LISTED = 500  # entries of a folder that code_read lists at most
GREP_LINES = 200  # matching lines that code_grep gives at most
BRANCHES_LISTED = 200  # branches that code_branches lists at most, the latest first
TICK_SECONDS = 60.0  # how often the code base looks for repositories to bring to their branch's latest commit
# A repository's name, its path on its host, such as atlas/athena: parts of letters, digits, '.', '_' and '-', each
# from a letter or a digit, so that none goes up a folder.
NAME = re.compile(r"^(?=.{1,200}$)[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*$")
# The folder of an entry, beside its repository's: a branch added as an entry of its own, such as atlas/athena@dev, in
# athena@dev, the slashes of its branch as '~', which no branch has, such as athena@feature~fit.
FOLDER = re.compile(r"^(?=.{1,400}$)[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*(?:@[A-Za-z0-9._+~-]+)?$")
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
    """A repository could not be cloned, updated, removed, indexed, searched or read."""


class Missing(CodeError):
    """The code base has no such repository."""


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


def folder_of(name: str) -> str:
    """Return the folder of entry `name` in the code base: its own name, the slashes of a branch of its own as '~'."""
    path, at, branch = name.partition("@")
    return path + at + branch.replace("/", "~")


def branch_of(text: str) -> str:
    """Return `text` as a branch name, ValueError when git would refuse it, or it could pass for an option."""
    text = text.strip()
    if not BRANCH.match(text):
        raise ValueError(f"{text or 'No branch'} is no branch name.")
    return text


@dataclass
class Repo:
    """A repository of the code base: where it comes from, its branch and commit, and its index."""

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
    graph: dict[str, Any] = field(default_factory=dict)  # its index: state, nodes, edges, and its branch and commit
    project: str = ""  # its name in codebase-memory-mcp, which has no slashes, such as atlas-athena
    checked: float = 0.0  # when F9 AI last tried to bring it to its branch's latest commit by itself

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
        if root is None or not folder.is_relative_to(root) or not FOLDER.match(folder.relative_to(root).as_posix()):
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
        elif action == "fetch":  # the remote's branches, its checkout as it is
            git(folder, ["fetch", "--prune", "origin"], GIT_SECONDS)
            found = state_of(folder, GIT_SECONDS)
        else:
            raise CodeError(f"No action {action} of the code base.")
        return ["done", 0, json.dumps(found)]
    except (CodeError, ValueError, KeyError, OSError) as e:
        return ["fail", None, str(e)[-OUTPUT_CHARS:]]


# The daemon's part: the repositories on the board, their git work handed to the runners, and their indexes.


class Memory:
    """codebase-memory-mcp on the daemon's machine: its daemon, which indexes the repositories of `root` into `cache`,
    answers its tools and serves Lens on `port` of 127.0.0.1, below the F9 AI daemon; and its commands, which that
    daemon runs.
    """

    def __init__(self, binary: str, cache: Path, root: Path, port: int) -> None:
        self.binary = binary
        self.cache = cache
        self.root = root
        self.port = port

    def _env(self) -> dict[str, str]:
        """Return its environment: its indexes and home in `cache`, of the code base alone, by few processes, and none
        of the daemon's keys.
        """
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.cache / "home"),
            "CBM_CACHE_DIR": str(self.cache), "CBM_ALLOWED_ROOT": str(self.root), "CBM_WORKERS": str(WORKERS),
            "LANG": "C.UTF-8",
        }  # fmt: skip

    def run(self, args: list[str], timeout: float, data: str | None = None) -> str:
        """Return what its command `args` said, given `data`; CodeError with why when it fails."""
        try:
            done = subprocess.run(
                [*NICE, self.binary, *args], input=data or "", env=self._env(), capture_output=True, text=True,
                timeout=timeout,
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            raise CodeError(f"codebase-memory-mcp's {args[-1]} took more than {timeout:.0f} s.") from None
        except OSError as e:
            raise CodeError(f"codebase-memory-mcp did not run: {e}") from None
        if done.returncode != 0:
            said = (done.stderr or done.stdout).strip()
            raise CodeError(said[-OUTPUT_CHARS:] or f"codebase-memory-mcp's {args[-1]} failed.")
        return done.stdout

    def start(self) -> None:
        """Start its daemon, with Lens, or leave the one that runs: with no watcher, which would poll every repository
        on ceph, as the daemon indexes each after its changes.
        """
        (self.cache / "home").mkdir(parents=True, exist_ok=True)
        self.run(["config", "set", "watcher_enabled", "false"], QUERY_SECONDS)
        self.run(["daemon", "start", f"--port={self.port}"], QUERY_SECONDS)

    def stop(self) -> None:
        """Stop its daemon."""
        self.run(["daemon", "stop"], QUERY_SECONDS)

    def tool(self, name: str, arguments: dict[str, Any], timeout: float) -> str:
        """Return the answer of its tool `name` with `arguments`, within `timeout` seconds."""
        return self.run(["cli", "--quiet", name], timeout, json.dumps(arguments))


class CodeBase:
    """The code base on the daemon: its repositories, kept on the board; their clones and updates, handed to the runner
    of the user who asks; and their indexes, which codebase-memory-mcp makes here, one at a time, and reads.
    """

    def __init__(
        self, folder: Path, board: "Board", pool: "Pool", memory: Memory | None = None, update_seconds: float = 0.0
    ) -> None:
        self.folder = folder
        self.update_seconds = update_seconds  # how often each repository goes to its branch's latest commit; 0: never
        self.board = board
        self.pool = pool
        self.memory = memory
        self._lock = threading.Lock()
        self.repos = load(board.swarm_setting(SETTING))
        self._queue: queue.Queue[str] = queue.Queue()
        indexed = self._start()
        for repo in self.repos.values():
            if repo.busy:  # the daemon stopped meanwhile: what ran then is over
                repo.state, repo.error = "failed", "The daemon restarted meanwhile: update it again."
            repo.project = repo.project or self._project(repo.name)
            if repo.state == "ready" and (repo.graph.get("state") == "indexing" or repo.project not in indexed):
                repo.graph = {**repo.graph, "state": "indexing", "error": ""}  # an index lost, or never made
                self._queue.put(repo.name)
        self._save()
        threading.Thread(target=self._index_forever, daemon=True, name="code-indexes").start()
        if update_seconds > 0:
            threading.Thread(target=self._fresh_forever, daemon=True, name="code-updates").start()

    def _start(self) -> set[str]:
        """Start codebase-memory-mcp's daemon; return the repositories it has indexed, by their projects, none without
        it.
        """
        if self.memory is None:
            return set()
        try:
            self.memory.start()
            listing = ["cli", "--quiet", "list_projects", "--format", "json", "--limit", "500"]
            said = json.loads(self.memory.run(listing, QUERY_SECONDS))  # by flags: it reads no input, as it needs none
        except (CodeError, ValueError) as e:
            logger.warning(f"codebase-memory-mcp did not start: {e}")
            return set()
        return {str(found["name"]) for found in said.get("projects") or []}

    def _project(self, name: str) -> str:
        """Return a name for repository `name` in codebase-memory-mcp, as it names it, with dashes for its slashes and
        any '@', that no other has.
        """
        base = re.sub(r"[^A-Za-z0-9._-]", "-", name)
        taken = {repo.project for repo in self.repos.values() if repo.name != name}
        project, number = base, 1
        while project in taken:
            number += 1
            project = f"{base}-{number}"
        return project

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
        ijs-f9-ljubljana/SeeSawML of SeeSawML and of a branch of its own ijs-f9-ljubljana/SeeSawML@dev of SeeSawML@dev,
        or whose project it is; Missing when none is, CodeError when several are, such as two forks.
        """
        name = name.strip().strip("/")
        path, at, branch = name.partition("@")
        with self._lock:
            if name in self.repos:
                return name
            ends = []
            for whole, repo in self.repos.items():
                whole_path, whole_at, whole_branch = whole.partition("@")
                ending = whole_path.endswith(f"/{path}") and (whole_at, whole_branch) == (at, branch)
                if ending or repo.project == name:  # or its project, as codebase-memory-mcp's answers name it
                    ends.append(whole)
            ends.sort()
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
                folder = str(self.folder / folder_of(repo.name))
                listed.append({**asdict(repo), "folder": folder, "submodules": submodules})
            return listed

    def add(self, user: str, url: str, branch: str = "") -> dict[str, Any]:
        """Add the repository of `url` for `user`, of `branch` or its default, or that branch as an entry of its own,
        such as atlas/athena@dev, when the repository is in already: their runner clones it. Return it.
        """
        remote, name = remote_of(url)
        chosen = branch_of(branch) if branch.strip() else ""
        with self._lock:
            if name in self.repos and chosen and chosen != self.repos[name].branch:
                name = f"{name}@{chosen}"  # beside it: the repository stays as it is for everyone
            if name in self.repos:
                raise CodeError(
                    f"{name} is in the code base already: update it there, switch its branch, or add another branch "
                    "of it as an entry of its own."
                )
            repo = Repo(name, url.strip(), remote, chosen, user, time.time(), project=self._project(name))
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
            if "@" in name and chosen and chosen != repo.branch:
                raise CodeError(f"{name} keeps its own branch: add {name.partition('@')[0]}@{chosen} beside it.")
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
        """Remove repository `name`, its folder and its index: of `user`, who added it, or a master. Return its whole
        name.
        """
        name = self.resolve(name)
        with self._lock:
            repo = self._get(name)
            if repo.added_by != user and not master:
                raise PermissionError(f"{repo.added_by} added {name}: they remove it, or a master does.")
            if repo.busy:
                raise CodeError(f"{name} is being cloned or updated now: remove it once that is over.")
        job = {"kind": "code", "action": "remove", "dir": str(self.folder / folder_of(name))}
        status, _, output = self.pool.git(user, job, GIT_SECONDS)
        if status != "done":
            raise CodeError(f"The folder of {name} was not removed: {output}")
        if self.memory is not None:
            try:
                self.memory.tool("delete_project", {"project": repo.project}, QUERY_SECONDS)
            except CodeError as e:  # an index that stays, of a repository gone, takes some disk
                logger.warning(f"The index of {name} was not deleted: {e}")
        with self._lock:
            self.repos.pop(name, None)
        self._save()
        self.board.log(KIND, user, name, f"{user} removed {name} from the code base")
        return name

    def reindex(self, name: str) -> dict[str, Any]:
        """Index repository `name` again, after the others that wait. Return it."""
        name = self.resolve(name)
        with self._lock:
            repo = self._get(name)
            if repo.state != "ready":
                raise CodeError(f"{name} is not cloned and up to date: update it first.")
            repo.graph = {**repo.graph, "state": "indexing", "error": ""}
            asked = asdict(repo)  # as it is now: the index changes it
        self._save()
        self._queue.put(name)
        return asked

    def _git(self, user: str, name: str, action: str, branch: str) -> None:
        """Have the runner of `user` clone or update repository `name` to `branch`, then index it."""
        repo = self._get(name)
        job = {
            "kind": "code",
            "action": action,
            "dir": str(self.folder / folder_of(name)),
            "remote": repo.remote,
            "branch": branch,
        }
        status, _, output = self.pool.git(user, job, GIT_SECONDS)
        changed = False
        with self._lock:
            if name not in self.repos:
                return
            if status != "done" and action != "fetch":
                repo.state, repo.error = "failed", output
            elif status == "done":
                found = json.loads(output)
                changed = found["commit"] != repo.commit or repo.graph.get("state") != "ready"  # else its index holds
                if action != "fetch":  # a fetch moves the remote's branches alone, not its checkout
                    repo.state, repo.error, repo.updated, repo.updated_by = "ready", "", time.time(), user
                repo.branch, repo.commit, repo.subject = found["branch"], found["commit"], found["subject"]
                repo.committed, repo.branches = found["committed"], found["branches"]
                repo.submodules = list(found.get("submodules") or [])  # none from a runner of a version before
                if changed and action != "fetch":
                    repo.graph = {**repo.graph, "state": "indexing", "error": ""}
        self._save()
        if status == "done" and changed and action != "fetch":
            self._queue.put(name)
        elif status != "done":
            logger.warning(f"The code base's {action} of {name} for {user} failed: {output[:300]}")

    def _runner_for(self, repo: Repo) -> str:
        """Return the user whose runner fetches `repo` for F9 AI itself, "" when none runs: of who added it or
        updated it last, whose ssh key reaches its remote; of anyone for a remote over https, which needs no key.
        """
        running = [str(found["user"]) for found in self.pool.listing()]
        for user in (repo.added_by, repo.updated_by):
            if user in running:
                return user
        return running[0] if running and repo.remote.startswith("https://") else ""

    def _fresh_forever(self) -> None:
        """Bring each repository to its branch's latest commit every `update_seconds`, as long as the daemon runs,
        one at a time: its index is made again once its commit changed.
        """
        while True:
            time.sleep(TICK_SECONDS)
            with self._lock:
                due = [repo.name for repo in self.repos.values()
                       if not repo.busy and time.time() - max(repo.updated, repo.checked) >= self.update_seconds]  # fmt: skip
            for name in due:
                try:
                    self._refresh(name)
                except Exception as e:  # noqa: BLE001  one repository that fails must not stop the others
                    logger.warning(f"{name} was not brought to its branch's latest commit: {e}")

    def _refresh(self, name: str) -> None:
        """Bring repository `name` to its branch's latest commit, by the runner of a user who may fetch it."""
        with self._lock:
            repo = self.repos.get(name)
            if repo is None or repo.busy:
                return
            repo.checked = time.time()
        user = self._runner_for(repo)
        with self._lock:
            if not user or repo.busy or name not in self.repos:
                user = ""  # no runner reaches it now, or a user updates it: the next round tries again
            else:
                was, branch = repo.commit, repo.branch
                repo.state, repo.error = "updating", ""
        self._save()
        if not user:
            return
        self._git(user, name, "sync", branch)
        with self._lock:
            now = self.repos[name].commit if name in self.repos else was
        if now != was:
            self.board.log(KIND, "swarm", name, f"F9 AI brought {name} to the latest {branch}, {now[:8]}")

    def _index_forever(self) -> None:
        """Index the repositories that wait, one at a time, as long as the daemon runs."""
        while True:
            name = self._queue.get()
            try:
                self._index(name)
            except Exception as e:  # noqa: BLE001  an index that fails must not stop the others
                logger.warning(f"{name} was not indexed: {e}")

    def _index(self, name: str) -> None:
        """Index repository `name` with codebase-memory-mcp, from its code alone."""
        with self._lock:
            repo = self.repos.get(name)
        if repo is None:
            return
        graph: dict[str, Any] = {"state": "failed", "built": time.time(), "commit": repo.commit, "branch": repo.branch}
        if self.memory is None:
            graph["error"] = "F9 AI has no codebase-memory-mcp: set swarm.cbm in its config."
        else:
            asked = {"repo_path": str(self.folder / folder_of(name)), "name": repo.project}
            try:
                said = json.loads(self.memory.tool("index_repository", asked, INDEX_SECONDS))
                graph.update(state="ready", nodes=int(said["nodes"]), edges=int(said["edges"]))
            except (CodeError, ValueError, KeyError) as e:
                graph["error"] = str(e)
        with self._lock:
            if name in self.repos:
                self.repos[name].graph = graph
        self._save()
        logger.info(f"The index of {name}: {graph.get('nodes', 0)} nodes, {graph['state']}")

    def close(self) -> None:
        """Stop codebase-memory-mcp's daemon, as the daemon stops."""
        if self.memory is None:
            return
        try:
            self.memory.stop()
        except CodeError as e:
            logger.warning(f"codebase-memory-mcp's daemon did not stop: {e}")

    def tool(self, name: str, arguments: dict[str, Any]) -> str:
        """Return the answer of codebase-memory-mcp's tool `name`, one that reads the index, with `arguments`: of the
        repositories it names by their names here, and of its parameters that agents set.
        """
        if name not in TOOLS.values():
            raise CodeError(f"No tool {name} of the code base.")
        if name == "manage_adr" and arguments.get("mode", "outline") not in ADR_READS:
            raise CodeError("The agents read a decision record; the users write it, in Lens.")
        properties = SCHEMAS[name]["inputSchema"]["properties"]
        asked = {key: value for key, value in arguments.items() if key in properties and key not in HIDDEN}
        heads = []
        for key in REPOS:
            if key in properties:
                repo = self._indexed(self.resolve(str(asked.get(key) or "")))
                asked[key] = repo.project
                heads.append(index_line(repo))
        base = str(asked.get("base_branch") or "")
        if base and not base.startswith("origin/"):  # a clone holds its own branch alone: the others are the remote's
            asked["base_branch"] = f"origin/{base}"
        if self.memory is None:
            raise CodeError("F9 AI has no codebase-memory-mcp: set swarm.cbm in its config.")
        said = self.memory.tool(name, asked, QUERY_SECONDS).strip() or "codebase-memory-mcp found nothing."
        if len(said) > ANSWER_CHARS:
            said = f"{said[:ANSWER_CHARS]}\n[... cut at {ANSWER_CHARS} of {len(said)} characters: narrow it, or page]"
        return "\n".join([*heads, said])

    def _indexed(self, name: str) -> Repo:
        """Return repository `name`, CodeError when it has no index yet."""
        repo = self._get(name)
        if repo.graph.get("state") != "ready":
            raise CodeError(f"{name} has no index yet: {repo.graph.get('error') or 'it is indexed after its clone'}.")
        return repo

    def read(self, name: str, path: str = "", offset: int = 0, branch: str = "") -> str:
        """Return file `path` of repository `name`, a page from `offset`, or a folder's entries, its root without
        `path`: of its checkout, or of another `branch` of its remote straight from git, which moves its checkout
        nothing. Its first line names the branch and the commit. Nothing of its .git, nor outside it.
        """
        name = self.resolve(name)
        repo = self._get(name)
        root = (self.folder / folder_of(repo.name)).resolve()
        clean = path.strip().strip("/")
        if ".." in Path(clean).parts or ".git" in Path(clean).parts:
            raise CodeError(f"{path} is no file of {name}.")
        chosen = branch_of(branch) if branch.strip() else repo.branch
        if chosen != repo.branch:
            return self._read_branch(name, root, chosen, clean, offset)
        head = f"{name}, {repo.branch} at {repo.commit[:8]}"
        target = (root / clean).resolve()
        if not target.is_relative_to(root) or ".git" in target.relative_to(root).parts:
            raise CodeError(f"{path} is no file of {name}.")
        if target.is_dir():
            entries = sorted(target.iterdir(), key=lambda entry: (not entry.is_dir(), entry.name))
            listed = [f"{entry.name}/" if entry.is_dir() else entry.name for entry in entries if entry.name != ".git"]
            return listing_text(head, clean, listed)
        if not target.is_file():
            raise CodeError(f"{path} is no file of {name}.")
        return page_text(head, clean, target.read_bytes(), offset)

    def _commit(self, name: str, root: Path, branch: str) -> str:
        """Return the commit of `branch` of repository `name`'s remote, as its clone has it: fetched first by a runner
        when the clone lacks it, such as a branch pushed since its last fetch. CodeError when its remote has none.
        """
        ref = f"refs/remotes/origin/{branch}"
        for fetched in (False, True):
            try:
                return git(root, ["rev-parse", "--verify", "-q", f"{ref}^{{commit}}"], QUERY_SECONDS).strip()
            except CodeError:
                if fetched:
                    break
            repo = self._get(name)
            user = self._runner_for(repo)
            if not user or repo.busy:
                break
            self._git(user, name, "fetch", "")  # the remote's branches, its checkout and its index as they are
        branches = ", ".join(self._get(name).branches[:20]) or "none known"
        raise CodeError(f"{name} has no branch {branch} on its remote. Its branches: {branches}.")

    def _read_branch(self, name: str, root: Path, branch: str, path: str, offset: int) -> str:
        """Return `path` of `branch` of repository `name`, as `read` does, straight from git."""
        commit = self._commit(name, root, branch)
        head = f"{name}, {branch} at {commit[:8]}"
        spec = f"{commit}:{path}" if path else f"{commit}:"
        try:
            kind = git(root, ["cat-file", "-t", spec], QUERY_SECONDS).strip()
        except CodeError:
            raise CodeError(f"{path} is no file of {name} on {branch}.") from None
        if kind == "tree":
            listed = []
            for line in git(root, ["ls-tree", spec], QUERY_SECONDS).splitlines():
                meta, _, entry = line.partition("\t")
                listed.append(f"{entry}/" if meta.split()[1] == "tree" else entry)
            listed.sort(key=lambda entry: (not entry.endswith("/"), entry))
            return listing_text(head, path, listed)
        done = subprocess.run(
            ["git", *GUARDS, "-c", f"safe.directory={root}", "cat-file", "blob", spec],
            cwd=root, capture_output=True, timeout=QUERY_SECONDS, check=False,
        )  # fmt: skip
        if done.returncode != 0:
            raise CodeError(f"{path} is no file of {name} on {branch}.")
        return page_text(head, path, done.stdout, offset)

    def grep(self, name: str, pattern: str, branch: str = "", path: str = "") -> str:
        """Return the lines of repository `name` that match `pattern`, an extended regular expression, with git grep:
        on its checked-out branch, or on another `branch` of its remote, within `path` if given; its first line names
        the branch and the commit searched.
        """
        name = self.resolve(name)
        repo = self._get(name)
        root = (self.folder / folder_of(repo.name)).resolve()
        if not pattern.strip():
            raise CodeError("Give a pattern to search for.")
        clean = path.strip().strip("/")
        if ".." in Path(clean).parts:
            raise CodeError(f"{path} is no folder of {name}.")
        chosen = branch_of(branch) if branch.strip() else repo.branch
        commit = repo.commit if chosen == repo.branch else self._commit(name, root, chosen)
        done = subprocess.run(
            ["git", *GUARDS, "-c", f"safe.directory={root}", "grep", "-n", "-I", "-E", "-e", pattern, commit, "--",
             clean or "."],
            cwd=root, capture_output=True, text=True, timeout=QUERY_SECONDS, check=False,
        )  # fmt: skip
        head = f"{name}, {chosen} at {commit[:8]}"
        if done.returncode == 1:
            return f"{head}: no line matches {pattern}."
        if done.returncode != 0:
            raise CodeError(f"git grep failed: {done.stderr.strip()[-OUTPUT_CHARS:]}")
        lines = [line.removeprefix(f"{commit}:") for line in done.stdout.splitlines()]
        more = f"\n... and {len(lines) - GREP_LINES} more lines: narrow it with path" if len(lines) > GREP_LINES else ""
        text = "\n".join(lines[:GREP_LINES])[:ANSWER_CHARS]
        return f"{head}, {len(lines)} matching line{'' if len(lines) == 1 else 's'}:\n{text}{more}"

    def branches(self, name: str) -> str:
        """Return the branches of repository `name`'s remote, as its clone last fetched them, the latest first, each
        with its commit and date; and the branch its checkout and its index are of, at what commits.
        """
        name = self.resolve(name)
        repo = self._get(name)
        root = (self.folder / folder_of(repo.name)).resolve()
        listed = git(root, ["for-each-ref", "--sort=-committerdate",
                            "--format=%(refname:lstrip=3)\t%(objectname:short=8)\t%(committerdate:short)\t%(subject)",
                            "refs/remotes/origin/"], QUERY_SECONDS).splitlines()  # fmt: skip
        found = [line.replace("\t", " ", 2).replace("\t", ": ", 1) for line in listed if not line.startswith("HEAD\t")]
        more = f"\n... and {len(found) - BRANCHES_LISTED} more" if len(found) > BRANCHES_LISTED else ""
        heads = [f"{name}: its checkout is {repo.branch} at {repo.commit[:8]}", index_line(repo)]
        return "\n".join([*heads, "Its remote's branches, the latest first:", *found[:BRANCHES_LISTED]]) + more


def index_line(repo: Repo) -> str:
    """Return what the index of `repo` is of, in a line: the branch and the commit it was made from, and where the
    branch is now when it moved since; the graph tools read the index alone.
    """
    graph = repo.graph
    if graph.get("state") != "ready":
        return (
            f"{repo.name} has no index for the graph tools yet: {graph.get('error') or graph.get('state') or 'none'}."
        )
    branch, commit = str(graph.get("branch") or repo.branch), str(graph.get("commit") or repo.commit)
    line = f"The index of {repo.name}, which the graph tools read, is of {branch} at {commit[:8]}"
    if commit and repo.commit and commit != repo.commit:
        line += f"; {repo.branch} is at {repo.commit[:8]} now, and the index is made again"
    return f"{line}."


def listing_text(head: str, path: str, listed: list[str]) -> str:
    """Return the entries `listed` of folder `path`, its root when empty, under `head`."""
    more = f"\n... and {len(listed) - LISTED} more" if len(listed) > LISTED else ""
    return f"{head}, {path or 'its root'}:\n" + "\n".join(listed[:LISTED]) + more


def page_text(head: str, path: str, data: bytes, offset: int) -> str:
    """Return a page of file `path`, `data`, from character `offset`, under `head`."""
    if b"\0" in data[:8000]:
        return f"{head}, {path}: a binary file of {len(data)} bytes."
    text = data.decode("utf-8", errors="replace")
    start = max(0, int(offset))
    page = text[start : start + READ_CHARS]
    left = len(text) - start - len(page)
    more = f"\n\n[{left} more characters: read on with offset {start + len(page)}]" if left > 0 else ""
    return f"{head}, {path}:\n{page}{more}"


def tool_specs() -> dict[str, tuple[str, dict[str, Any], list[str]]]:
    """Return the specs of the tools of codebase-memory-mcp that every agent has, as the agents' tools are: by their
    names here, as it describes them, of a repository of the code base where it takes a project, which CODE_GUIDE says
    once, without what agents never set nor QUIET, and manage_adr with its modes that read.
    """
    specs = {}
    for name, tool in TOOLS.items():
        schema = SCHEMAS[tool]["inputSchema"]
        properties: dict[str, Any] = {}
        for key, value in schema["properties"].items():
            if key in REPOS:
                properties[key] = {"type": "string"}
            elif key == "mode" and tool == "manage_adr":
                properties[key] = {"type": "string", "enum": list(ADR_READS), "default": "outline"}
            elif key not in HIDDEN and key not in QUIET:
                properties[key] = value
        description = (
            "Read a repository's architecture decision record: its outline, its whole text with get, or its "
            "sections. The users write it, in Lens."
            if tool == "manage_adr"
            else SCHEMAS[tool]["description"]
        )
        specs[name] = (description, properties, list(schema.get("required") or []))
    return specs
