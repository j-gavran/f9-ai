"""The code base: the git repositories the users add, which their runners clone and update on the shared folder, the
indexes codebase-memory-mcp makes of them, its tools that read them for the agents through the daemon, and its Lens.
"""

import dataclasses
import json
import os
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest
import yaml
from test_daemon import ME, wait_for
from test_master import call, master, swarm  # noqa: F401  the fixtures

from f9_ai.cli import code as code_commands
from f9_ai.swarm import codebase
from f9_ai.swarm.codebase import (
    CODE,
    NO_PUSH,
    QUIET,
    SCHEMAS,
    TOOLS,
    CodeBase,
    CodeError,
    Memory,
    Repo,
    branch_of,
    dump,
    load,
    remote_of,
    resolve_url,
    run_job,
    tool_specs,
)
from f9_ai.swarm.daemon import Swarm
from f9_ai.swarm.lens import Lens
from f9_ai.swarm.link import DaemonLink
from f9_ai.swarm.member import preamble
from f9_ai.swarm.pool import Runner
from f9_ai.swarm.resources import SOURCE_SPECS, ResourceTools
from f9_ai.swarm.roles import CrewAgent
from f9_ai.swarm.tools import CODE_TOOLS, SPECS, SourceTools, repo_line

GITLAB = "ssh://git@gitlab.cern.ch:7999/ijs-f9-ljubljana/{}.git"
FAKE_CBM = """#!{python}
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
assert not any(key.endswith("_API_KEY") for key in os.environ), "codebase-memory-mcp sees no key"
cache = Path(os.environ["CBM_CACHE_DIR"])
assert os.environ["HOME"] == str(cache / "home") and os.environ["CBM_WORKERS"] == "4", "its home in its cache, 4 processes"
assert os.nice(0) >= 10, "below the daemon"
with open(cache / "calls", "a") as calls:
    calls.write(json.dumps(args) + "\\n")
if args[:1] in (["config"], ["daemon"]):
    sys.exit(0)
assert args[:2] == ["cli", "--quiet"], args
tool = args[2]
if tool == "list_projects":  # a tool with no argument it needs reads flags alone, never its input
    names = [path.stem for path in sorted(cache.glob("*.db"))]
    if args[3:] == ["--format", "json", "--limit", "500"]:
        print(json.dumps({"projects": [{"name": name} for name in names]}))
    else:
        print("projects: " + str(len(names)) + "  (cols: name)")
    sys.exit(0)
asked = json.loads(sys.stdin.read())
with open(cache / "asked", "a") as log:
    log.write(json.dumps([tool, asked]) + "\\n")
if tool == "index_repository":
    folder = Path(asked["repo_path"])
    assert str(folder).startswith(os.environ["CBM_ALLOWED_ROOT"]), "the code base's folder alone"
    if (folder / "BROKEN").exists():
        sys.exit(json.dumps({"project": asked["name"], "status": "error", "hint": "Pipeline failed."}))
    files = [path for path in folder.rglob("*") if path.is_file() and ".git" not in path.parts]
    (cache / (asked["name"] + ".db")).write_text("an index")
    print(json.dumps({"project": asked["name"], "status": "indexed", "nodes": 10 * len(files), "edges": 3}))
elif tool == "delete_project":
    (cache / (asked["project"] + ".db")).unlink()
    print(json.dumps({"project": asked["project"], "status": "deleted"}))
elif not (cache / (str(asked.get("project") or asked.get("base_project")) + ".db")).exists():
    sys.exit(json.dumps({"error": "project not found or not indexed"}))
elif asked.get("query") == "slow":
    time.sleep(3)
elif asked.get("query") == "huge":
    print("x" * 40000)
else:
    print(tool + " " + json.dumps(asked, sort_keys=True))
"""


def fake_cbm(tmp_path: Path) -> Path:
    """Return a codebase-memory-mcp whose index of a repository is a file of its cache, and whose other tools say what
    they were asked; it logs every command it ran, and what each tool was asked.
    """
    path = tmp_path / "codebase-memory-mcp"
    path.write_text(FAKE_CBM.replace("{python}", sys.executable))
    path.chmod(0o755)
    return path


def calls(cache: Path) -> list[list[str]]:
    """Return the commands codebase-memory-mcp ran, each by its arguments."""
    return [json.loads(line) for line in (cache / "calls").read_text().splitlines()]


def asked(cache: Path) -> list[list]:
    """Return the tools of codebase-memory-mcp that ran, each with its arguments."""
    return [json.loads(line) for line in (cache / "asked").read_text().splitlines()]


def git_out(folder: Path, *args: str) -> str:
    """Return what git `args` says in `folder`, as a test author."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
    }
    done = subprocess.run(["git", *args], cwd=folder, env=env, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def commit(folder: Path, name: str, text: str, message: str) -> None:
    (folder / name).write_text(text)
    git_out(folder, "add", name)
    git_out(folder, "commit", "-q", "-m", message)


def test_a_repository_comes_from_an_https_or_ssh_url_a_gitlab_one_over_ssh_and_never_from_a_path():
    for url in (
        "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML", "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML.git",
        "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML/", "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML/-/tree/main",
    ):  # fmt: skip
        assert remote_of(url) == (GITLAB.format("SeeSawML"), "ijs-f9-ljubljana/SeeSawML")  # named by its path
    fork = "https://gitlab.cern.ch/atlas-dch-seesaw-analyses/athena"
    assert (
        remote_of(fork)[1] == "atlas-dch-seesaw-analyses/athena"
        and remote_of("https://gitlab.cern.ch/atlas/athena")[1] == "atlas/athena"
    )
    assert remote_of("https://gitlab.cern.ch/a/b/deep") == ("ssh://git@gitlab.cern.ch:7999/a/b/deep.git", "a/b/deep")
    assert remote_of(GITLAB.format("f9-ai")) == (GITLAB.format("f9-ai"), "ijs-f9-ljubljana/f9-ai")
    assert remote_of("https://github.com/Graphify-Labs/graphify") == (
        "https://github.com/Graphify-Labs/graphify", "Graphify-Labs/graphify"
    )  # fmt: skip
    assert remote_of("git@github.com:org/tool.git ") == ("git@github.com:org/tool.git", "org/tool")
    for url in ("", "/ceph/grid/home/x", "file:///etc/passwd", "ext::sh -c touch% /tmp/x", "-uupload-pack=x",
                "https://host/a b", "http://gitlab.cern.ch/a/b", "https://gitlab.cern.ch/only"):  # fmt: skip
        with pytest.raises(ValueError, match="no repository the code base clones"):
            remote_of(url)
    for url in ("https://github.com/a/../etc", "https://github.com/a/.hidden", "git@host:a//b"):
        with pytest.raises(ValueError, match="is no name for a repository"):  # nothing goes up a folder, or hides
            remote_of(url)
    assert [branch_of(text) for text in ("main", "feature/fit", "v1.2", " dev ")] == [
        "main",
        "feature/fit",
        "v1.2",
        "dev",
    ]
    for text in ("", "-x", "a..b", "x.lock", "x/", "a b", "a@{1}", "x."):
        with pytest.raises(ValueError, match="is no branch name"):
            branch_of(text)
    repos = {"a/b": Repo("a/b", "u", "r", "main", "bob", 1.0, branches=["main"], graph={"state": "ready", "nodes": 3})}
    assert load(dump(repos)) == repos and load("") == load("[1]") == load("not json") == load('[{"name": "x"}]') == {}
    assert resolve_url("ssh://git@gitlab.cern.ch:7999/grp/EnhancedCPToolkit.git", "../athena.git") == (
        "ssh://git@gitlab.cern.ch:7999/grp/athena.git"
    )  # beside it, as git resolves it
    assert resolve_url("git@github.com:org/tool.git", "../dep.git") == "git@github.com:org/dep.git"
    assert resolve_url("git@host:/srv/git/tool.git", "../dep.git") == "git@host:/srv/git/dep.git"  # an absolute path
    assert (
        resolve_url("https://gitlab.cern.ch/grp/sub/repo.git", "../../other/x.git")
        == "https://gitlab.cern.ch/grp/other/x.git"
    )
    assert resolve_url("/srv/git/super.git", "../dep.git") == "/srv/git/dep.git"
    assert resolve_url("ssh://git@host/a.git", "https://abs/x.git") == "https://abs/x.git"


def test_a_runner_clones_updates_and_removes_a_repository_with_git_and_never_pushes(tmp_path, monkeypatch):
    dep_source = tmp_path / "dep-source"
    dep_source.mkdir()
    git_out(dep_source, "init", "-q", "-b", "main")
    commit(dep_source, "dep.txt", "dep\n", "Dependency")
    git_out(tmp_path, "clone", "-q", "--bare", str(dep_source), str(tmp_path / "dep.git"))
    source = tmp_path / "source"
    source.mkdir()
    git_out(source, "init", "-q", "-b", "main")
    commit(source, "a.txt", "one\n", "First")
    git_out(source, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(tmp_path / "dep.git"), "dep")
    git_out(source, "config", "--file", ".gitmodules", "submodule.dep.url", "../dep.git")  # beside it, relative
    git_out(source, "config", "--file", ".gitmodules", "submodule.half.path", "half")  # one of no URL: none to add
    git_out(source, "add", ".gitmodules")
    git_out(source, "commit", "-q", "-m", "A submodule")
    git_out(source, "checkout", "-q", "-b", "dev")
    commit(source, "dev.txt", "dev\n", "On dev")
    git_out(source, "checkout", "-q", "main")
    remote = tmp_path / "remote.git"
    git_out(tmp_path, "clone", "-q", "--bare", str(source), str(remote))
    code = tmp_path / "code"
    code.mkdir()
    folder = code / "grp" / "proj"  # named by its path on its host: grp/proj
    job = {"action": "clone", "dir": str(folder), "remote": str(remote), "branch": ""}
    refused = run_job(job, str(code))  # the guards refuse a local remote, as they do a file:// URL
    assert refused[0] == "fail" and "not allowed" in refused[2] and not folder.exists()
    monkeypatch.setattr(codebase, "GUARDS", [])  # a local remote, for the test
    status, _, said = run_job(job, str(code))
    found = json.loads(said)
    assert status == "done" and (found["branch"], found["subject"], found["branches"]) == (
        "main",
        "A submodule",
        ["dev", "main"],
    )
    assert len(found["commit"]) == 40 and found["committed"] > 0
    assert found["submodules"] == [{"path": "dep", "url": str(tmp_path / "dep.git")}]  # a repository of its own
    assert not (folder / "dep" / "dep.txt").exists()  # left out
    assert git_out(folder, "remote", "get-url", "--push", "origin") == NO_PUSH  # a push goes nowhere
    assert git_out(folder, "config", "core.sharedRepository") == "group"
    for made in (folder / "a.txt", folder, code / "grp"):  # the group's runners update it, and add to its group
        assert stat.S_IMODE(made.stat().st_mode) & stat.S_IWGRP
    (folder / "a.txt").write_text("changed in the shared copy\n")
    status, _, said = run_job({**job, "action": "sync", "branch": "dev"}, str(code))
    assert status == "done" and json.loads(said)["branch"] == "dev" and (folder / "dev.txt").exists()
    assert (folder / "a.txt").read_text() == "one\n"  # the branch as it is on its remote, the change dropped
    assert not (folder / "dep" / "dep.txt").exists()  # an update leaves the submodules out too
    commit(source, "a.txt", "two\n", "Second")
    git_out(source, "push", "-q", str(remote), "main")
    status, _, said = run_job({**job, "action": "sync", "branch": "main"}, str(code))
    assert status == "done" and json.loads(said)["subject"] == "Second" and (folder / "a.txt").read_text() == "two\n"
    assert json.loads(run_job({**job, "action": "sync", "branch": ""}, str(code))[2])["branch"] == "main"  # its own
    beside = {**job, "dir": str(code / "grp" / "proj@dev"), "branch": "dev"}  # a branch of its own, beside it
    status, _, said = run_job(beside, str(code))
    assert status == "done" and json.loads(said)["branch"] == "dev" and (code / "grp" / "proj@dev" / "dev.txt").exists()
    assert run_job({"action": "remove", "dir": str(code / "grp" / "proj@dev")}, str(code)) == ["done", 0, "{}"]
    for elsewhere in (
        tmp_path / "elsewhere", code / ".." / "elsewhere", code / "grp" / ".." / ".." / "x", code,
        code / "grp" / "proj@x" / ".." / ".." / "y",
    ):  # fmt: skip
        refused = run_job({**job, "dir": str(elsewhere)}, str(code))
        assert refused[0] == "fail" and "is not a folder of the code base here" in refused[2]
    assert run_job(job, "")[0] == "fail"  # a runner of a config without a code base
    assert run_job({**job, "action": "sync", "branch": "-x"}, str(code))[2] == "-x is no branch name."
    assert run_job({**job, "action": "push"}, str(code)) == ["fail", None, "No action push of the code base."]
    gone = code / "grp" / "broken"
    gone.mkdir()  # a clone that broke off: a sync clones it again
    status, _, said = run_job({**job, "dir": str(gone), "action": "sync", "branch": "dev"}, str(code))
    assert status == "done" and json.loads(said)["branch"] == "dev"
    assert run_job({"action": "remove", "dir": str(folder)}, str(code)) == ["done", 0, "{}"] and not folder.exists()
    assert (code / "grp").exists()  # the group holds another repository yet
    assert run_job({"action": "remove", "dir": str(gone)}, str(code)) == ["done", 0, "{}"]
    assert not (code / "grp").exists() and code.exists()  # its last: the group's folder goes, the code base stays
    assert run_job({"action": "remove", "dir": str(folder)}, str(code)) == ["done", 0, "{}"]  # gone already


def get(found, token, route, **params):
    """Return the daemon's answer to GET `route` with `params`, by the user or agent of `token`."""
    return httpx.get(f"{found.url}{route}", params={"token": token, **params}, timeout=30)


def next_job(runner: Runner) -> dict:
    """Return the next job the pool hands `runner`, waiting for it."""
    wait_for(lambda: runner.jobs)
    return runner.jobs.pop(0)


def answer(daemon, runner: Runner, job: dict, found: dict | None, failed: str = "") -> None:
    """Give the pool `runner`'s result of `job`: what the repository is now, or why it failed."""
    result = ["fail", None, failed] if found is None else ["done", 0, json.dumps(found)]
    daemon.pool.poll(runner.token, {"results": {job["id"]: result}}, 0)


def repo_of(found, token, name):
    return next(repo for repo in call(found, token, "/api/code").json()["repos"] if repo["name"] == name)


def test_a_user_adds_a_repository_that_their_runner_clones_and_codebase_memory_indexes_and_agents_read(
    master,  # noqa: F811  the fixture
    tmp_path,
    monkeypatch,
    capsys,
):
    daemon = master.daemon
    FULL = "ijs-f9-ljubljana/SeeSawML"  # its name: its path on its host
    PROJECT = "ijs-f9-ljubljana-SeeSawML"  # its project in codebase-memory-mcp, which has no slashes
    code = tmp_path / "code"
    code.mkdir()
    cache = tmp_path / "cbm"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a key codebase-memory-mcp never sees")
    memory = Memory(str(fake_cbm(tmp_path)), cache, code, 9749)
    daemon.code = CodeBase(code, daemon.board, daemon.pool, memory)
    assert calls(cache) == [
        ["config", "set", "watcher_enabled", "false"],  # no watcher polls the repositories on ceph
        ["daemon", "start", "--port=9749"],  # its daemon, with Lens
        ["cli", "--quiet", "list_projects", "--format", "json", "--limit", "500"],  # what it has indexed: none
    ]
    runner = Runner("bob", "pc9", {CODE: None}, None)
    daemon.pool.runners[runner.token] = runner
    url = "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML/-/tree/main"
    added = call(master, master.bob, "/api/code", {"url": url}).json()
    remote = GITLAB.format("SeeSawML")
    assert (added["name"], added["remote"], added["state"], added["added_by"], added["project"]) == (
        FULL,
        remote,
        "cloning",
        "bob",
        PROJECT,
    )
    job = next_job(runner)
    assert job == {
        "kind": "code",
        "action": "clone",
        "dir": str(code / "ijs-f9-ljubljana" / "SeeSawML"),
        "remote": remote,
        "branch": "",
        "id": job["id"],
    }
    folder = code / "ijs-f9-ljubljana" / "SeeSawML"
    (folder / "src").mkdir(parents=True)
    (folder / "src" / "fit.py").write_text("def fit():\n    return 1\n" * 2000)
    (folder / ".git").mkdir()
    (folder / ".git" / "config").write_text("[core]\n")
    submodules = [
        {"path": "athena", "url": "ssh://git@gitlab.cern.ch:7999/atlas/athena.git"},
        {"path": "lib", "url": "/srv/lib.git"},
    ]
    state = {"branch": "main", "commit": "a" * 40, "subject": "First", "committed": 1.0, "branches": ["dev", "main"]}
    state["submodules"] = submodules
    answer(daemon, runner, job, state)
    wait_for(lambda: repo_of(master, master.bob, FULL)["graph"].get("state") == "ready")
    repo = repo_of(master, master.bob, FULL)
    assert (repo["state"], repo["branch"], repo["commit"], repo["branches"], repo["updated_by"]) == (
        "ready",
        "main",
        "a" * 40,
        ["dev", "main"],
        "bob",
    )
    assert {key: repo["graph"][key] for key in ("nodes", "edges", "commit")} == {
        "nodes": 10,
        "edges": 3,
        "commit": "a" * 40,
    }
    assert asked(cache)[-1] == ["index_repository", {"repo_path": str(folder), "name": PROJECT}]
    assert repo["submodules"] == [
        {**submodules[0], "name": "atlas/athena", "added": False},
        {**submodules[1], "name": "", "added": False},
    ]  # each a repository of its own, to add; one the code base clones nothing of
    assert repo["folder"] == str(folder)

    def tool(token, name, arguments):
        return call(master, token, "/api/code/tool", {"tool": name, "arguments": arguments})

    indexed = f"The index of {FULL}, which the graph tools read, is of main at aaaaaaaa.\n"  # what each answer is of
    said = tool(master.bob, "search_graph", {"project": "SeeSawML", "query": "fit", "bogus": 1}).json()
    assert (
        said == f'{indexed}search_graph {{"project": "{PROJECT}", "query": "fit"}}'
    )  # its last part, and no parameter it lacks
    said = tool(master.bob, "search_graph", {"project": "SeeSawML", "query": "fit", "max_output_tokens": 900}).json()
    assert '"max_output_tokens": 900' in said  # not offered, but passed on when an agent gives it
    assert tool(master.bob, "trace_path", {"project": PROJECT, "function_name": "fit"}).json() == (
        f'{indexed}trace_path {{"function_name": "fit", "project": "{PROJECT}"}}'
    )  # by its project too, as codebase-memory-mcp's answers name it
    changes = tool(master.bob, "detect_changes", {"project": FULL, "since": "HEAD~3", "config_path": "/etc/passwd"})
    assert (
        changes.json() == f'{indexed}detect_changes {{"project": "{PROJECT}", "since": "HEAD~3"}}'
    )  # no file of any path
    compared = tool(master.bob, "compare_graphs", {"base_project": FULL, "target_project": "SeeSawML"}).json()
    assert (
        compared == f'{indexed}{indexed}compare_graphs {{"base_project": "{PROJECT}", "target_project": "{PROJECT}"}}'
    )
    record = tool(master.bob, "manage_adr", {"project": FULL, "mode": "get"}).json()
    assert record == f'{indexed}manage_adr {{"mode": "get", "project": "{PROJECT}"}}'
    written = tool(master.bob, "manage_adr", {"project": FULL, "mode": "update", "content": "Ours"})
    assert written.status_code == 400
    assert written.json()["error"] == "The agents read a decision record; the users write it, in Lens."
    for name in ("index_repository", "delete_project", "ingest_traces", "list_projects", ""):
        refused = tool(master.bob, name, {"project": FULL, "repo_path": str(folder)})
        assert refused.status_code == 400 and refused.json()["error"] == f"No tool {name} of the code base."
    assert tool(master.bob, "search_graph", {"query": "fit"}).status_code == 404  # of no repository
    assert tool(master.bob, "search_graph", {"project": "Nope", "query": "fit"}).status_code == 404
    huge = tool(master.bob, "search_graph", {"project": FULL, "query": "huge"}).json()
    cut = f"[... cut at {codebase.ANSWER_CHARS} of 40000 characters: narrow it, or page]"
    assert huge == indexed + "x" * codebase.ANSWER_CHARS + "\n" + cut
    monkeypatch.setattr(codebase, "QUERY_SECONDS", 1.0)
    slow = tool(master.bob, "search_graph", {"project": FULL, "query": "slow"})
    assert slow.status_code == 400 and slow.json()["error"] == "codebase-memory-mcp's search_graph took more than 1 s."
    monkeypatch.setattr(codebase, "QUERY_SECONDS", 60.0)
    text = get(master, master.bob, "/api/code/read", repo=FULL, file="src/fit.py").json()
    head = f"{FULL}, main at aaaaaaaa, src/fit.py:\n"  # its branch and commit first
    assert text.startswith(f"{head}def fit():") and text.endswith(
        f"more characters: read on with offset {codebase.READ_CHARS}]"
    )
    whole = (folder / "src" / "fit.py").read_text()
    following = get(
        master, master.bob, "/api/code/read", repo=FULL, file="src/fit.py", offset=codebase.READ_CHARS
    ).json()
    assert following == head + whole[codebase.READ_CHARS : 2 * codebase.READ_CHARS] + (
        f"\n\n[{len(whole) - 2 * codebase.READ_CHARS} more characters: read on with offset {2 * codebase.READ_CHARS}]"
    )  # the next page
    assert (
        get(master, master.bob, "/api/code/read", repo=FULL).json() == f"{FULL}, main at aaaaaaaa, its root:\nsrc/"
    )  # no .git
    for path in ("../../outside.txt", ".git/config", "src/none.py"):  # outside it, its .git, none
        assert get(master, master.bob, "/api/code/read", repo=FULL, file=path).status_code == 400
    assert get(master, master.bob, "/api/code/read", repo="Nope", file="a").status_code == 404
    # Agents read it, and change nothing; nobody but a user does.
    agent = daemon.hubs[master.forum].board.token("admin")
    assert get(master, agent, "/api/code").status_code == 200
    assert tool(agent, "search_graph", {"project": FULL, "query": "x"}).status_code == 200
    refused = call(master, agent, "/api/code", {"url": "https://gitlab.cern.ch/a/b"})
    assert refused.status_code == 403 and "reads the code base; the users change it" in refused.json()["error"]
    assert call(master, agent, "/api/code/update", {"repo": FULL}).status_code == 403
    assert get(master, "not a token", "/api/code").status_code == 403
    # Refusals: the same repository again, an address that is none, a branch that is none.
    again = call(master, master.mine, "/api/code", {"url": "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML"})
    assert again.status_code == 400 and "is in the code base already" in again.json()["error"]
    fork = call(master, master.mine, "/api/code", {"url": "https://gitlab.cern.ch/other/SeeSawML"}).json()
    assert (fork["name"], fork["project"]) == ("other/SeeSawML", "other-SeeSawML")  # a fork: one of its own, beside it
    two = tool(master.bob, "search_graph", {"project": "SeeSawML", "query": "x"})
    assert two.status_code == 400 and two.json()["error"] == (
        "2 repositories are named SeeSawML: ijs-f9-ljubljana/SeeSawML, other/SeeSawML. Name one by its whole name."
    )
    part = tool(master.bob, "search_graph", {"project": "SawML", "query": "x"})  # a name is whole parts, not their ends
    assert part.status_code == 404 and part.json()["error"] == "No repository SawML in the code base."
    twin = call(master, master.mine, "/api/code", {"url": "https://gitlab.cern.ch/ijs-f9/ljubljana-SeeSawML"}).json()
    assert twin["project"] == f"{PROJECT}-2"  # its name with dashes for slashes is the other one's project already
    athena = call(master, master.mine, "/api/code", {"url": "https://gitlab.cern.ch/atlas/athena"}).json()
    assert repo_of(master, master.bob, FULL)["submodules"][0]["added"] and athena["name"] == "atlas/athena"
    assert call(master, master.bob, "/api/code", {"url": "/home/bob/secret"}).status_code == 400
    assert call(master, master.bob, "/api/code/update", {"repo": FULL, "branch": "-rf"}).status_code == 400
    # Any user switches its branch, through their own runner; one without a runner hears why.
    switched = call(master, master.bob, "/api/code/update", {"repo": FULL, "branch": "dev"}).json()
    assert switched["state"] == "updating"
    busy = call(master, master.mine, "/api/code/update", {"repo": FULL})
    assert busy.status_code == 400 and "is being updated now" in busy.json()["error"]
    job = next_job(runner)
    assert (job["action"], job["branch"], job["remote"]) == ("sync", "dev", remote)
    indexes = len(asked(cache))
    answer(daemon, runner, job, {**state, "branch": "dev", "commit": "b" * 40, "subject": "On dev"})
    wait_for(lambda: repo_of(master, master.bob, FULL)["branch"] == "dev")
    wait_for(lambda: repo_of(master, master.bob, FULL)["graph"].get("state") == "ready")
    assert asked(cache)[indexes:] == [["index_repository", {"repo_path": str(folder), "name": PROJECT}]]  # dev's
    assert call(master, master.mine, "/api/code/update", {"repo": FULL}).json()["state"] == "updating"
    wait_for(lambda: repo_of(master, master.bob, FULL)["state"] == "failed")
    assert "No runner of" in repo_of(master, master.bob, FULL)["error"]  # the master runs none here
    old = Runner("carol", "laptop", {}, None)  # of a version from before the code base
    daemon.pool.runners[old.token] = old
    carol = daemon.board.user_token("carol")
    call(master, carol, "/api/code/update", {"repo": FULL})
    wait_for(lambda: "version from before the code base" in repo_of(master, master.bob, FULL)["error"])
    assert old.jobs == []
    # An index that codebase-memory-mcp cannot make says why; it is made again on asking.
    (folder / "BROKEN").write_text("")
    assert call(master, master.bob, "/api/code/update", {"repo": FULL}).status_code == 200
    answer(daemon, runner, next_job(runner), state)
    wait_for(lambda: repo_of(master, master.bob, FULL)["graph"].get("state") == "failed")
    assert "Pipeline failed." in repo_of(master, master.bob, FULL)["graph"]["error"]
    unindexed = tool(master.bob, "search_graph", {"project": FULL, "query": "x"})
    assert unindexed.status_code == 400 and unindexed.json()["error"].startswith(f"{FULL} has no index yet: ")
    (folder / "BROKEN").unlink()
    assert call(master, master.bob, "/api/code/index", {"repo": FULL}).json()["graph"]["state"] == "indexing"
    wait_for(lambda: repo_of(master, master.bob, FULL)["graph"].get("state") == "ready")
    # A clone that fails says why, and stays to be tried again or removed.
    call(master, master.mine, "/api/code", {"url": "git@github.com:org/tool.git"})
    wait_for(lambda: repo_of(master, master.bob, "org/tool")["state"] == "failed")
    # The daemon starting again finds what ran then over, and indexes again what codebase-memory-mcp lost.
    daemon.code.repos["org/tool"].state = "cloning"
    daemon.code.repos[FULL].project = ""  # as of a repository added before projects
    kept = daemon.code.repos["other/SeeSawML"]
    kept.state, kept.graph = "ready", {"state": "ready", "nodes": 1, "edges": 0}  # indexed, and its index kept
    (cache / "other-SeeSawML.db").write_text("an index")
    daemon.code._save()
    (cache / f"{PROJECT}.db").unlink()  # its index lost, as of a disk wiped
    before = len(asked(cache))
    restarted = CodeBase(code, daemon.board, daemon.pool, memory)
    assert restarted.repos["org/tool"].state == "failed" and "restarted meanwhile" in restarted.repos["org/tool"].error
    daemon.code = restarted
    wait_for(lambda: repo_of(master, master.bob, FULL)["graph"].get("state") == "ready")
    again_indexed = [arguments["name"] for name, arguments in asked(cache)[before:] if name == "index_repository"]
    assert again_indexed == [PROJECT]  # it alone: the fork has its index yet, the others no clone
    # The terminal's `f9-ai code`, through the daemon.
    link = DaemonLink(master.config.daemon, [], master.config.state_dir, base=master.url)
    assert code_commands._act(SimpleNamespace(code_command="list"), link, master.bob) == 0
    printed = capsys.readouterr().out
    assert "SeeSawML" in printed and "index of 10 nodes and 3 edges; added by bob" in printed
    assert "tool" in printed and f"from git@github.com:org/tool.git, in {code / 'org' / 'tool'}" in printed
    assert code_commands._act(SimpleNamespace(code_command="search", repo=FULL, query="fit"), link, master.bob) == 0
    assert capsys.readouterr().out == f'{indexed}search_graph {{"project": "{PROJECT}", "query": "fit"}}\n'
    traced = json.dumps({"project": FULL, "function_name": "fit"})
    assert (
        code_commands._act(SimpleNamespace(code_command="tool", name="trace_path", arguments=traced), link, master.bob)
        == 0
    )
    assert capsys.readouterr().out == f'{indexed}trace_path {{"function_name": "fit", "project": "{PROJECT}"}}\n'
    with pytest.raises(ValueError, match="is no JSON object of arguments"):
        code_commands._act(SimpleNamespace(code_command="tool", name="trace_path", arguments="[1]"), link, master.bob)
    # Who added it, or a master, removes it, through their runner, with its index; nobody else.
    denied = call(master, carol, "/api/code/remove", {"repo": FULL})
    assert (
        denied.status_code == 403
        and "bob added ijs-f9-ljubljana/SeeSawML: they remove it, or a master does" in denied.json()["error"]
    )
    removed = {}

    def deliver():
        job = next_job(runner)
        removed.update(job)
        answer(daemon, runner, job, {})

    threading.Thread(target=deliver, daemon=True).start()
    assert call(master, master.bob, "/api/code/remove", {"repo": f" {FULL}/"}).json() == {"removed": FULL}  # as typed
    assert (removed["action"], removed["dir"]) == ("remove", str(folder))
    assert FULL not in daemon.code.repos and asked(cache)[-1] == ["delete_project", {"project": PROJECT}]
    assert not (cache / f"{PROJECT}.db").exists()
    reasons = [event["reason"] for event in daemon.board.events(limit=40) if event["kind"] == "code"][::-1]
    assert reasons[0] == f"bob added {FULL} to the code base, from {url}" and f"bob switched {FULL} to dev" in reasons
    assert f"{ME} added other/SeeSawML to the code base, from https://gitlab.cern.ch/other/SeeSawML" in reasons
    assert reasons[-1] == f"bob removed {FULL} from the code base"
    daemon.code.close()  # as the daemon stops: codebase-memory-mcp's daemon, with Lens
    assert calls(cache)[-1] == ["daemon", "stop"]


def test_a_branch_of_a_repository_is_an_entry_of_its_own_beside_it_with_its_own_clone_and_index(
    master,  # noqa: F811  the fixture
    tmp_path,
):
    daemon = master.daemon
    code = tmp_path / "code"
    code.mkdir()
    cache = tmp_path / "cbm"
    daemon.code = CodeBase(code, daemon.board, daemon.pool, Memory(str(fake_cbm(tmp_path)), cache, code, 9749))
    runner = Runner("bob", "pc9", {CODE: None}, None)
    daemon.pool.runners[runner.token] = runner
    url = "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML"
    state = {"commit": "a" * 40, "subject": "First", "committed": 1.0, "branches": ["dev", "feature/fit", "main"]}
    group = code / "ijs-f9-ljubljana"

    def cloned(name: str, branch: str, folder: Path) -> None:
        job = next_job(runner)
        assert (job["action"], job["dir"], job["branch"]) == ("clone", str(folder), branch)
        folder.mkdir(parents=True)
        (folder / "fit.py").write_text("x = 1\n")
        answer(daemon, runner, job, {**state, "branch": branch or "main"})
        wait_for(lambda: repo_of(master, master.bob, name)["graph"].get("state") == "ready")

    def tool(name: str, arguments: dict) -> httpx.Response:
        return call(master, master.bob, "/api/code/tool", {"tool": name, "arguments": arguments})

    call(master, master.bob, "/api/code", {"url": url})
    cloned("ijs-f9-ljubljana/SeeSawML", "", group / "SeeSawML")
    for same in ("", "main"):  # the repository again, of the branch it has: in already
        refused = call(master, master.bob, "/api/code", {"url": url, "branch": same})
        assert (
            refused.status_code == 400 and "add another branch of it as an entry of its own" in refused.json()["error"]
        )
    dev = call(master, master.bob, "/api/code", {"url": url, "branch": "dev"}).json()
    assert (dev["name"], dev["branch"], dev["project"]) == (
        "ijs-f9-ljubljana/SeeSawML@dev",
        "dev",
        "ijs-f9-ljubljana-SeeSawML-dev",
    )  # its project as codebase-memory-mcp names it, dashes for its slashes and its '@'
    cloned("ijs-f9-ljubljana/SeeSawML@dev", "dev", group / "SeeSawML@dev")
    indexed = {"repo_path": str(group / "SeeSawML@dev"), "name": "ijs-f9-ljubljana-SeeSawML-dev"}
    assert asked(cache)[-1] == ["index_repository", indexed]
    seesaw = repo_of(master, master.bob, "ijs-f9-ljubljana/SeeSawML")
    assert seesaw["branch"] == "main" and seesaw["folder"] == str(group / "SeeSawML")  # as it is, for everyone
    again = call(master, master.bob, "/api/code", {"url": url, "branch": "dev"})
    assert (
        again.status_code == 400
        and "ijs-f9-ljubljana/SeeSawML@dev is in the code base already" in again.json()["error"]
    )
    fit = call(master, master.bob, "/api/code", {"url": url, "branch": "feature/fit"}).json()
    assert (fit["name"], fit["project"]) == (
        "ijs-f9-ljubljana/SeeSawML@feature/fit",
        "ijs-f9-ljubljana-SeeSawML-feature-fit",
    )
    cloned("ijs-f9-ljubljana/SeeSawML@feature/fit", "feature/fit", group / "SeeSawML@feature~fit")  # no branch has '~'
    compared = tool("compare_graphs", {"base_project": "SeeSawML", "target_project": "SeeSawML@dev"}).json()
    assert compared == (
        "The index of ijs-f9-ljubljana/SeeSawML, which the graph tools read, is of main at aaaaaaaa.\n"
        "The index of ijs-f9-ljubljana/SeeSawML@dev, which the graph tools read, is of dev at aaaaaaaa.\n"
        'compare_graphs {"base_project": "ijs-f9-ljubljana-SeeSawML", "target_project": "ijs-f9-ljubljana-SeeSawML-dev"}'
    )  # what the branch changed, each index with its branch and commit
    changes = tool("detect_changes", {"project": "SeeSawML@dev", "base_branch": "main"}).json()
    assert changes == (
        "The index of ijs-f9-ljubljana/SeeSawML@dev, which the graph tools read, is of dev at aaaaaaaa.\n"
        'detect_changes {"base_branch": "origin/main", "project": "ijs-f9-ljubljana-SeeSawML-dev"}'
    )
    assert tool("detect_changes", {"project": "SeeSawML@dev", "base_branch": "origin/main"}).json() == changes
    for name in ("dev", "fit", "SeeSawML@fit", "feature/fit", "SeeSawML@feature"):  # whole parts, its branch whole
        assert tool("search_graph", {"project": name, "query": "x"}).status_code == 404, name
    assert tool("search_graph", {"project": "SeeSawML@feature/fit", "query": "x"}).status_code == 200
    kept = call(master, master.bob, "/api/code/update", {"repo": "SeeSawML@dev", "branch": "main"})
    assert kept.status_code == 400 and kept.json()["error"] == (
        "ijs-f9-ljubljana/SeeSawML@dev keeps its own branch: add ijs-f9-ljubljana/SeeSawML@main beside it."
    )
    assert call(master, master.bob, "/api/code/update", {"repo": "SeeSawML@dev"}).json()["state"] == "updating"
    job = next_job(runner)
    assert (job["action"], job["branch"], job["dir"]) == ("sync", "dev", str(group / "SeeSawML@dev"))  # its own branch
    answer(daemon, runner, job, {**state, "branch": "dev", "commit": "b" * 40})
    wait_for(lambda: repo_of(master, master.bob, "ijs-f9-ljubljana/SeeSawML@dev")["commit"] == "b" * 40)
    removed = {}

    def deliver():
        job = next_job(runner)
        removed.update(job)
        answer(daemon, runner, job, {})

    threading.Thread(target=deliver, daemon=True).start()
    gone = call(master, master.bob, "/api/code/remove", {"repo": "SeeSawML@dev"}).json()
    assert gone == {"removed": "ijs-f9-ljubljana/SeeSawML@dev"} and removed["dir"] == str(group / "SeeSawML@dev")
    wait_for(lambda: asked(cache)[-1] == ["delete_project", {"project": "ijs-f9-ljubljana-SeeSawML-dev"}])
    assert "ijs-f9-ljubljana/SeeSawML" in daemon.code.repos  # the repository stays, and its other branch


def test_the_daemon_runs_the_codebase_memory_mcp_of_its_config_beside_its_board_with_lens(swarm, tmp_path):  # noqa: F811
    daemon, config, _ = swarm
    code = tmp_path / "code"
    code.mkdir()
    settings = dataclasses.replace(config.swarm, code_dir=str(code), cbm=str(fake_cbm(tmp_path)), cbm_port=9751)
    again = Swarm(dataclasses.replace(config, swarm=settings), daemon.config_file)
    assert again.code is not None and again.code.memory is not None and again.lens is not None
    memory = again.code.memory
    assert (memory.cache, memory.root, memory.port, again.lens.port) == (again.directory / "cbm", code, 9751, 9751)
    assert calls(again.directory / "cbm")[1] == ["daemon", "start", "--port=9751"]
    again.code.close()
    bare = Swarm(dataclasses.replace(config, swarm=dataclasses.replace(settings, cbm="")), daemon.config_file)
    assert bare.code is not None and bare.code.memory is None and bare.lens is None  # no index, no Lens


def test_a_code_base_without_codebase_memory_mcp_says_so_and_one_that_does_not_run_says_why(tmp_path):
    board = SimpleNamespace(swarm_setting=lambda key: "", set_swarm_setting=lambda key, text: None)
    bare = CodeBase(tmp_path, board, None)  # the board alone
    bare.repos["a/b"] = Repo("a/b", "u", "r", "main", "bob", 1.0, state="ready", project="a-b")
    bare._index("a/b")
    assert bare.repos["a/b"].graph["error"] == "F9 AI has no codebase-memory-mcp: set swarm.cbm in its config."
    with pytest.raises(CodeError, match="a/b has no index yet: F9 AI has no codebase-memory-mcp"):
        bare.tool("search_graph", {"project": "a/b"})
    broken = CodeBase(tmp_path, board, None, Memory(str(tmp_path / "none"), tmp_path / "cbm", tmp_path, 1))
    broken.repos["a/b"] = Repo("a/b", "u", "r", "main", "bob", 1.0, state="ready", project="a-b")
    broken._index("a/b")
    assert broken.repos["a/b"].graph["state"] == "failed" and "none" in broken.repos["a/b"].graph["error"]
    broken.close()  # it says why, and the daemon stops all the same


def test_lens_passes_codebase_memory_s_pages_on_for_a_signed_in_user_and_refuses_what_the_code_base_does(
    master,  # noqa: F811  the fixture
):
    daemon = master.daemon
    seen: list[dict] = []

    class FakeLens(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode() if length else ""
            headers = {key: self.headers.get(key) for key in ("Host", "Origin", "Referer", "Cookie")}
            seen.append({"method": self.command, "path": self.path, **headers, "body": body})
            if self.path == "/stream":  # an answer of no known length, which ends as its connection does
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"part one, ")
                self.wfile.flush()
                self.wfile.write(b"part two")
                return
            data = json.dumps(seen[-1]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _answer

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002  the base class's signature
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLens)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    daemon.lens = Lens(port)
    host = f"lens.localhost:{urlsplit(master.url).port}"

    def lens(method: str, path: str, cookie: str = "", **sent: object) -> httpx.Response:
        headers = {"Host": host, **({"Cookie": cookie} if cookie else {}), **sent.pop("headers", {})}  # type: ignore[dict-item]
        return httpx.request(method, f"{master.url}{path}", headers=headers, timeout=30, **sent)  # type: ignore[arg-type]

    assert lens("GET", "/").status_code == 403 and seen == []  # nobody signed in
    assert lens("GET", "/?token=not-a-token").status_code == 403
    signed = lens("GET", f"/?project=ijs-f9-ljubljana-SeeSawML&workspace=architecture&token={master.bob}")
    assert (
        signed.status_code == 303
        and signed.headers["location"] == "/?project=ijs-f9-ljubljana-SeeSawML&workspace=architecture"
    )
    session = signed.headers["set-cookie"].split(";")[0]
    assert session.startswith("f9_lens=") and "HttpOnly; SameSite=Lax; Max-Age=43200" in signed.headers["set-cookie"]
    page = lens("GET", "/?project=x&workspace=architecture", session, headers={"Referer": f"http://{host}/"})
    assert page.status_code == 200 and page.json() == {
        "method": "GET", "path": "/?project=x&workspace=architecture", "Host": f"127.0.0.1:{port}", "Origin": None,
        "Referer": None, "Cookie": None, "body": "",
    }  # as from its own page, with nothing of the browser's  # fmt: skip
    search = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_graph", "arguments": {}}}
    rpc = lens("POST", "/rpc", session, json=search, headers={"Origin": f"http://{host}"})
    assert rpc.json()["Origin"] == f"http://127.0.0.1:{port}" and json.loads(rpc.json()["body"]) == search
    assert lens("GET", "/api/config", session).status_code == 200  # read, and the decision record written
    assert lens("POST", "/api/adr", session, json={"project": "x", "content": "Ours"}).status_code == 200
    for method, path, body in (
        ("POST", "/api/index", {"root_path": "/home", "project_name": "x"}),
        ("POST", "/api/config", {"revision": 1, "changes": {}}),
        ("GET", "/api/browse?path=/", None),
        ("POST", "/rpc", {**search, "params": {"name": "index_repository", "arguments": {}}}),
        ("POST", "/rpc", [search, {**search, "params": {"name": "delete_project", "arguments": {}}}]),
    ):  # what the Code base page does instead
        before = len(seen)
        refused = lens(method, path, session, **({"json": body} if body is not None else {}))
        assert refused.status_code == 403 and len(seen) == before, path
    assert lens("POST", "/rpc", session, content=b"not json").status_code == 403
    streamed = lens("GET", "/stream", session)
    assert streamed.status_code == 200 and streamed.text == "part one, part two"
    daemon.lens._sessions[session.split("=", 1)[1]] = ("bob", time.time() - 1)  # a session that ended
    assert lens("GET", "/", session).status_code == 403
    session = lens("GET", f"/?token={master.bob}").headers["set-cookie"].split(";")[0]
    assert lens("GET", "/", session.replace("f9_lens=", "other=")).status_code == 403  # a session of its cookie alone
    server.shutdown()
    server.server_close()
    down = lens("GET", "/", session)
    assert down.status_code == 503 and down.json()["error"].startswith("Lens does not answer: ")
    daemon.lens = None
    assert lens("GET", "/", session).status_code == 404  # a swarm without codebase-memory-mcp has no Lens


def test_the_agents_tools_list_read_and_ask_codebase_memory_mcp_through_the_daemon(tmp_path):
    asked_of = []
    repos = [{"name": "SeeSawML", "branch": "main", "commit": "a" * 40, "subject": "First", "url": "https://x/SeeSawML",
              "folder": "/ceph/code/SeeSawML", "state": "ready", "graph": {"state": "ready", "nodes": 3}},
             {"name": "tool", "branch": "", "commit": "", "subject": "", "url": "git@x:tool.git", "folder": "/ceph/code/tool",
              "state": "failed", "graph": {}}]  # fmt: skip

    def got(path, **params):
        asked_of.append(("GET", path, params))
        return {"repos": repos} if path == "/api/code" else "x" * 50

    def posted(path, data, timeout=30.0):
        asked_of.append(("POST", path, data))
        return "y" * 50

    tools = SourceTools()
    tools.client = SimpleNamespace(get=got, post=posted)
    tools.config = SimpleNamespace(max_output_chars=20)
    assert tools._code_list_projects() == (
        "SeeSawML (main at aaaaaaaa: First; 3 nodes) from https://x/SeeSawML, in /ceph/code/SeeSawML\n"
        "tool (default branch; index not made, failed) from git@x:tool.git, in /ceph/code/tool"
    )
    assert tools._code_read("SeeSawML", "src", 7) == "x" * 50  # whole: the call of a tool cuts it, as any other
    assert asked_of[-1] == ("GET", "/api/code/read", {"repo": "SeeSawML", "file": "src", "offset": 7, "branch": ""})
    for name, tool in TOOLS.items():  # each of codebase-memory-mcp's, through the daemon
        assert getattr(tools, f"_{name}")(project=" atlas/athena ", limit=3) == "y" * 50
        assert asked_of[-1] == (
            "POST",
            "/api/code/tool",
            {"tool": tool, "arguments": {"project": " atlas/athena ", "limit": 3}},
        )
    tools.client = SimpleNamespace(get=lambda path, **params: {"repos": []}, post=posted)
    assert (
        tools._code_list_projects()
        == "The code base has no repository yet: a user adds one on its page of the website."
    )
    assert repo_line(repos[0]).startswith("SeeSawML (main at aaaaaaaa")
    shared = ResourceTools(tmp_path, "none", None, SimpleNamespace(get=got, post=posted))
    assert shared.call("code_trace_path", json.dumps({"project": "x", "function_name": "fit"})) == "y" * 50
    assert set(CODE_TOOLS) == {"code_list_projects", "code_read", "code_grep", "code_branches", *TOOLS}
    assert set(CODE_TOOLS) <= set(SPECS) & set(SOURCE_SPECS)
    specs = tool_specs()
    for name, tool in TOOLS.items():  # as codebase-memory-mcp describes them, of a repository of the code base
        description, properties, required = specs[name]
        assert tool == "manage_adr" or description == SCHEMAS[tool]["description"]  # CODE_GUIDE tells the rest once
        assert required == SCHEMAS[tool]["inputSchema"].get("required", [])
        for key in ("project", "base_project", "target_project"):
            if key in SCHEMAS[tool]["inputSchema"]["properties"]:
                assert properties[key] == {"type": "string"}  # what a project is, CODE_GUIDE says
        assert not set(properties) & set(QUIET)  # what tunes an answer is not offered
    assert "config_path" not in specs["code_detect_changes"][1] and "since" in specs["code_detect_changes"][1]
    adr = specs["code_manage_adr"]
    assert adr[1]["mode"]["enum"] == ["outline", "get", "sections"] and not {"content", "section_updates"} & set(adr[1])
    assert "The users write it, in Lens." in adr[0] and "update" not in adr[0]
    agent = {"name": "worker-1", "level": "member", "score": 0.0, "factor": 1.0}
    spec = CrewAgent("worker-1", "worker", "m", None, "work", "read", 10, 1000, 30.0, "")
    told = preamble(agent, spec, [], "", code=True)
    assert "The swarm has a code base" in told and "code_list_projects" in told and "never change them." in told
    assert "The swarm has a code base" not in preamble(agent, spec, [], "")


def test_the_tools_schemas_are_those_of_the_codebase_memory_mcp_of_the_config(tmp_path):
    binary = yaml.safe_load((Path(__file__).parents[1] / "config.yaml").read_text())["swarm"]["cbm"]
    if not Path(binary).is_file():
        pytest.skip(f"no codebase-memory-mcp at {binary} here")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "CBM_CACHE_DIR": str(tmp_path / "cache"), "LANG": "C.UTF-8"}
    hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
    sent = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": hello},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    done = subprocess.run(
        [binary], input="".join(json.dumps(message) + "\n" for message in sent), env=env, capture_output=True,
        text=True, timeout=120,
    )  # fmt: skip
    if "uses a different cache directory" in done.stdout + done.stderr:
        pytest.skip("your own codebase-memory-mcp daemon runs here, of another cache")
    answers = [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
    listed = next(found["result"]["tools"] for found in answers if found.get("id") == 2)
    ours = {tool["name"]: tool for tool in listed if tool["name"] in TOOLS.values()}
    assert ours == SCHEMAS, "f9_ai/swarm/cbm_tools.json is not of this version: write its tools/list there"


def test_the_runner_says_whether_it_clones_and_does_the_code_bases_jobs(tmp_path, config_file):
    from f9_ai.config import load_config
    from f9_ai.swarm import runner as runner_module

    config = load_config(config_file(swarm={"code_dir": str(tmp_path / "code")}))
    assert runner_module.readiness(config)[CODE] is None
    bare = load_config(config_file())
    assert runner_module.readiness(bare)[CODE] == "the config has no swarm.code_dir"
    posted = []
    fake = SimpleNamespace(
        config=config, runner="tok", results={}, _lock=threading.Lock(),
        link=SimpleNamespace(call=lambda method, path, token, data: posted.append((path, data))),
    )  # fmt: skip
    runner_module.Runner.code(fake, {"id": "j1", "action": "remove", "dir": str(tmp_path / "elsewhere")})
    assert posted[0][0] == "/runner/result" and posted[0][1]["result"][0] == "fail"  # outside its code base
    (tmp_path / "code" / "proj").mkdir(parents=True)
    runner_module.Runner.code(fake, {"id": "j2", "action": "remove", "dir": str(tmp_path / "code" / "proj")})
    assert posted[1][1] == {"id": "j2", "result": ["done", 0, "{}"]} and not (tmp_path / "code" / "proj").exists()


def test_the_admin_reads_the_code_base_too_and_its_manual_says_so_when_the_swarm_has_one(config_file, tmp_path):
    from f9_ai.config import load_config
    from f9_ai.swarm import wake
    from f9_ai.swarm.admin import CODE_BASE, SPECS, AdminTools, manual_of

    asked_of = []

    def got(path, **params):
        asked_of.append((path, params))
        return {"repos": []} if path == "/api/code" else f"{path} {params}"

    def posted(path, data, timeout=30.0):
        return f"{path} {data}"

    tools = AdminTools(SimpleNamespace(get=got, post=posted))
    assert set(CODE_TOOLS) <= set(SPECS) and set(CODE_TOOLS) <= {
        schema["function"]["name"] for schema in tools.schemas()
    }
    assert (
        tools.call("code_list_projects", "{}")
        == "The code base has no repository yet: a user adds one on its page of the website."
    )
    assert tools.call("code_search_graph", json.dumps({"project": "SeeSawML", "query": "fit"})) == (
        "/api/code/tool {'tool': 'search_graph', 'arguments': {'project': 'SeeSawML', 'query': 'fit'}}"
    )
    assert tools.call("code_read", json.dumps({"project": "SeeSawML", "path": "src/fit.py"})) == (
        "/api/code/read {'repo': 'SeeSawML', 'file': 'src/fit.py', 'offset': 0, 'branch': ''}"
    )
    with_code = load_config(config_file(swarm={"code_dir": str(tmp_path / "code")}))
    assert CODE_BASE in manual_of(with_code) and CODE_BASE in wake.instructions(with_code)  # Claude's and the others'
    assert CODE_BASE not in manual_of(load_config(config_file()))
