"""The code base: the git repositories the users add, which their runners clone and update on the shared folder, the
graphs graphify draws of them, and the agents' tools that read them through the daemon.
"""

import json
import os
import stat
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_daemon import ME, wait_for
from test_master import call, master, swarm  # noqa: F401  the fixtures

from f9_swarm.cli import code as code_commands
from f9_swarm.swarm import codebase
from f9_swarm.swarm.codebase import (
    CODE,
    NO_PUSH,
    CodeBase,
    Repo,
    branch_of,
    dump,
    load,
    remote_of,
    resolve_url,
    run_job,
)
from f9_swarm.swarm.link import DaemonLink
from f9_swarm.swarm.member import preamble
from f9_swarm.swarm.pool import Runner
from f9_swarm.swarm.resources import SOURCE_SPECS
from f9_swarm.swarm.roles import CrewAgent
from f9_swarm.swarm.tools import SPECS, SourceTools, repo_line

GITLAB = "ssh://git@gitlab.cern.ch:7999/ijs-f9-ljubljana/{}.git"
FAKE_GRAPHIFY = """#!{python}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
assert not any(key.endswith("_API_KEY") for key in os.environ), "graphify sees no key"
if args[:1] == ["update"]:
    if Path("BROKEN").exists():
        sys.exit("graphify broke on this one")
    out = Path(os.environ["GRAPHIFY_OUT"])
    assert os.environ["HOME"].startswith(str(out)) and args == ["update", ".", "--force"]
    assert os.environ["GRAPHIFY_MAX_WORKERS"] == "4" and os.nice(0) >= 19, "few processes, at the lowest priority"
    assert os.environ["GRAPHIFY_MAX_GRAPH_BYTES"] == str(1 << 30), "a graph of up to 1 GiB, drawn anew"
    nodes = [{"id": "a", "label": "Fit", "community": 1, "community_name": "fit"},
             {"id": "b", "label": "run", "community": 1, "community_name": "fit"},
             {"id": "d", "label": "plot", "community": 2, "community_name": "fit"},
             {"id": "c", "label": "fit.py", "community": 0, "community_name": "files"}]  # a tie, by id
    links = [{"source": "a", "target": "b"}, {"source": "c", "target": "a"}]
    (out / ".graph.html.stale").touch()  # as graphify marks its page until it has drawn it anew
    (out / "graph.json").write_text(json.dumps({"nodes": nodes, "links": links}))
    if not Path("NOPAGE").exists():  # a graph too big for a page: the one before stays, marked
        (out / "graph.html").write_text("<html>the graph of " + os.path.basename(os.getcwd()) + "</html>")
        (out / ".graph.html.stale").unlink()
else:
    sys.exit("searches go to graphify-mcp, which keeps the graph loaded")
"""
FAKE_MCP = """#!{python}
import json, os, sys, time
assert not any(key.endswith("_API_KEY") for key in os.environ), "graphify sees no key"
assert os.nice(0) >= 10, "a search below the daemon"
assert os.environ["GRAPHIFY_MAX_GRAPH_BYTES"] == str(1 << 30), "a graph of up to 1 GiB, loaded"
graph = sys.argv[sys.argv.index("--graph") + 1]
out = os.environ["GRAPHIFY_OUT"]
with open(os.path.join(out, "starts"), "a") as starts:
    starts.write(str(os.getpid()) + "\\n")
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue  # the client's notification that it is ready
    if message["method"] == "initialize":
        assert message["params"]["protocolVersion"] == "2025-06-18"
        if os.path.exists(os.path.join(out, "SLOW")):
            time.sleep(1.5)  # a big graph, which takes a while to load
        result = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "graphify", "version": "0"}}
    else:
        name, arguments = message["params"]["name"], message["params"]["arguments"]
        label = arguments.get("label", "")
        print(json.dumps({"jsonrpc": "2.0", "method": "notifications/message", "params": {"data": "a log line"}}), flush=True)
        if label == "Slow":
            time.sleep(3)  # longer than a search may take
        if label == "Many":
            result = {"content": [{"type": "text", "text": "Ambiguous: 'Many' matches 2 nodes in different files."}]}
        elif label == "Broken":
            result = {"content": [{"type": "text", "text": "No node Broken."}], "isError": True}
        elif name == "get_node":
            result = {"content": [{"type": "text", "text": "Node: " + label}]}
        elif name == "graph_stats":
            result = {"content": [{"type": "text", "text": "Nodes: 4\\nEdges: 2"}]}
        elif name == "god_nodes":
            result = {"content": [{"type": "text", "text": "God nodes (most connected):\\n  1. Fit - 2 edges"}]}
        else:
            text = name + " " + json.dumps(arguments, sort_keys=True) + " by " + str(os.getpid())
            result = {"content": [{"type": "text", "text": text + " of " + os.path.basename(os.path.dirname(graph))}]}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


def fake_graphify(tmp_path: Path) -> Path:
    """Return a graphify that draws a small graph, with beside it a graphify-mcp that answers with what it was asked,
    and which of its processes did.
    """
    for name, text in (("graphify", FAKE_GRAPHIFY), ("graphify-mcp", FAKE_MCP)):
        (tmp_path / name).write_text(text.replace("{python}", sys.executable))
        (tmp_path / name).chmod(0o755)
    return tmp_path / "graphify"


def server_of(found, token, repo):
    """Return which process of graphify-mcp answers the searches of `repo` now, as a search says."""
    said = get(found, token, "/api/code/search", repo=repo, q="which").json()
    return int(said.split(" by ")[1].split()[0])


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
    assert remote_of(GITLAB.format("f9-swarm")) == (GITLAB.format("f9-swarm"), "ijs-f9-ljubljana/f9-swarm")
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
    for elsewhere in (tmp_path / "elsewhere", code / ".." / "elsewhere", code / "grp" / ".." / ".." / "x", code):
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


def test_a_user_adds_a_repository_that_their_runner_clones_and_graphify_draws_and_agents_read(
    master,  # noqa: F811  the fixture
    tmp_path,
    monkeypatch,
    capsys,
):
    daemon = master.daemon
    FULL = "ijs-f9-ljubljana/SeeSawML"  # its name: its path on its host
    code = tmp_path / "code"
    code.mkdir()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a key graphify never sees")
    daemon.code = CodeBase(code, daemon.board, daemon.pool, str(fake_graphify(tmp_path)))
    runner = Runner("bob", "pc9", {}, 0.0, {CODE: None}, None)
    daemon.pool.runners[runner.token] = runner
    url = "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML/-/tree/main"
    added = call(master, master.bob, "/api/code", {"url": url}).json()
    remote = GITLAB.format("SeeSawML")
    assert (added["name"], added["remote"], added["state"], added["added_by"]) == (FULL, remote, "cloning", "bob")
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
    assert {key: repo["graph"][key] for key in ("nodes", "edges", "communities", "page")} == {
        "nodes": 4,
        "edges": 2,
        "communities": 3,
        "page": True,
    }
    assert repo["submodules"] == [
        {**submodules[0], "name": "atlas/athena", "added": False},
        {**submodules[1], "name": "", "added": False},
    ]  # each a repository of its own, to add; one the code base clones nothing of
    assert (
        repo["folder"] == str(folder) and (code / ".graphs" / "ijs-f9-ljubljana" / "SeeSawML" / "graph.json").is_file()
    )
    page = get(master, master.bob, "/api/code/graph.html", repo=FULL)
    assert (
        page.status_code == 200
        and page.text == "<html>the graph of SeeSawML</html>"
        and "text/html" in page.headers["content-type"]
    )
    said = get(master, master.bob, "/api/code/search", repo="SeeSawML", q="how is the fit run").json()  # its short name
    asked = {"depth": 2, "question": "how is the fit run", "token_budget": 2000}
    assert said.startswith(f"query_graph {json.dumps(asked, sort_keys=True)} by ") and said.endswith(" of SeeSawML")
    first = server_of(master, master.bob, FULL)
    assert server_of(master, master.bob, FULL) == first  # the graph stays loaded, in one process
    explained = get(master, master.bob, "/api/code/explain", repo=FULL, symbol="Fit").json()
    assert (
        explained.startswith("Node: Fit\n\nget_neighbors ") and '"label": "Fit"' in explained
    )  # and what it connects to
    assert get(master, master.bob, "/api/code/explain", repo=FULL, symbol="Many").json().startswith("Ambiguous: 'Many'")
    broken = get(master, master.bob, "/api/code/explain", repo=FULL, symbol="Broken")
    assert broken.status_code == 400 and broken.json()["error"] == "No node Broken."
    overview = get(master, master.bob, "/api/code/search", repo=FULL, q=" ").json()  # no question: what it is made of
    assert overview.startswith("Nodes: 4\nEdges: 2\n\nGod nodes (most connected):\n  1. Fit - 2 edges\n\n")
    assert "The largest communities, by id: 1 fit (2), 0 files (1), 2 fit (1)." in overview  # the largest first
    path = get(master, master.bob, "/api/code/path", repo=FULL, source="Fit", target="run").json()
    assert path.startswith('shortest_path {"source": "Fit", "target": "run"} by ')
    assert get(master, master.bob, "/api/code/path", repo=FULL, source="Fit", target=" ").status_code == 400
    by_id = get(master, master.bob, "/api/code/community", repo=FULL, community="1").json()
    assert by_id.startswith('get_community {"community_id": 1, "token_budget": 2000} by ')
    by_name = get(master, master.bob, "/api/code/community", repo=FULL, community="Files").json()
    assert by_name.startswith('get_community {"community_id": 0, "token_budget": 2000} by ')  # by its name
    several = get(master, master.bob, "/api/code/community", repo=FULL, community="fit").json()
    assert several == f"Several communities of {FULL} are named fit: 1 (2 nodes), 2 (1 nodes). Ask for one by its id."
    unknown = get(master, master.bob, "/api/code/community", repo=FULL, community="nope")
    assert unknown.status_code == 400 and unknown.json()["error"].endswith("the largest are 1 fit, 0 files, 2 fit.")
    server = daemon.code._servers[FULL]
    server.used -= codebase.IDLE_SECONDS - 60  # searched 9 minutes ago
    assert daemon.code.reap() == [] and server_of(master, master.bob, FULL) == first  # a search: 10 more
    server.used -= 120  # 2 minutes after that search, 11 after the one before
    assert daemon.code.reap() == [] and daemon.code._servers[FULL] is server
    server.used -= codebase.IDLE_SECONDS + 1  # idle for 10 minutes: the daemon's rounds stop it
    wait_for(lambda: FULL not in daemon.code._servers)
    assert server.process.poll() is not None and server_of(master, master.bob, FULL) != first  # loaded again
    daemon.code._servers[FULL].process.kill()  # one that stopped: the next search starts another
    daemon.code._servers[FULL].process.wait()
    graphs = code / ".graphs" / "ijs-f9-ljubljana" / "SeeSawML"
    (graphs / "SLOW").touch()  # a big graph: it loads for longer than a search may take, and several search at once
    monkeypatch.setattr(codebase, "QUERY_SECONDS", 0.5)
    started = len((graphs / "starts").read_text().split())
    with ThreadPoolExecutor(4) as searches:
        answered = list(searches.map(lambda _: server_of(master, master.bob, FULL), range(4)))
    assert len(set(answered)) == 1 and len((graphs / "starts").read_text().split()) == started + 1  # one start
    slow = get(master, master.bob, "/api/code/explain", repo=FULL, symbol="Slow")  # a search that takes too long
    assert slow.status_code == 400 and slow.json()["error"] == "graphify's server stopped without an answer."
    assert FULL not in daemon.code._servers  # stopped: the next search starts another
    monkeypatch.setattr(codebase, "QUERY_SECONDS", 60.0)
    (graphs / "SLOW").unlink()
    text = get(master, master.bob, "/api/code/read", repo=FULL, file="src/fit.py").json()
    assert text.startswith("def fit():") and text.endswith(
        f"more characters: read on with offset {codebase.READ_CHARS}]"
    )
    whole = (folder / "src" / "fit.py").read_text()
    following = get(
        master, master.bob, "/api/code/read", repo=FULL, file="src/fit.py", offset=codebase.READ_CHARS
    ).json()
    assert following == whole[codebase.READ_CHARS : 2 * codebase.READ_CHARS] + (
        f"\n\n[{len(whole) - 2 * codebase.READ_CHARS} more characters: read on with offset {2 * codebase.READ_CHARS}]"
    )  # the next page
    assert get(master, master.bob, "/api/code/read", repo=FULL).json() == f"{FULL}, its root:\nsrc/"  # no .git
    for path in (
        "../../.graphs/ijs-f9-ljubljana/SeeSawML/graph.json",
        ".git/config",
        "src/none.py",
    ):  # outside it, its .git, none
        assert get(master, master.bob, "/api/code/read", repo=FULL, file=path).status_code == 400
    assert get(master, master.bob, "/api/code/read", repo="Nope", file="a").status_code == 404
    # Agents read it, and change nothing; nobody but a user does.
    agent = daemon.hubs[master.forum].board.token("admin")
    assert (
        get(master, agent, "/api/code").status_code == 200
        and get(master, agent, "/api/code/search", repo=FULL, q="x").status_code == 200
    )
    refused = call(master, agent, "/api/code", {"url": "https://gitlab.cern.ch/a/b"})
    assert refused.status_code == 403 and "reads the code base; the users change it" in refused.json()["error"]
    assert call(master, agent, "/api/code/update", {"repo": FULL}).status_code == 403
    assert get(master, "not a token", "/api/code").status_code == 403
    # Refusals: the same repository again, an address that is none, a branch that is none.
    again = call(master, master.mine, "/api/code", {"url": "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML"})
    assert again.status_code == 400 and "is in the code base already" in again.json()["error"]
    fork = call(master, master.mine, "/api/code", {"url": "https://gitlab.cern.ch/other/SeeSawML"}).json()
    assert fork["name"] == "other/SeeSawML"  # a fork: a repository of its own, beside it
    two = get(master, master.bob, "/api/code/search", repo="SeeSawML", q="x")
    assert two.status_code == 400 and two.json()["error"] == (
        "2 repositories are named SeeSawML: ijs-f9-ljubljana/SeeSawML, other/SeeSawML. Name one by its whole name."
    )
    part = get(master, master.bob, "/api/code/search", repo="SawML", q="x")  # a name is whole parts, never their ends
    assert part.status_code == 404 and part.json()["error"] == "No repository SawML in the code base."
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
    answer(daemon, runner, job, {**state, "branch": "dev", "commit": "b" * 40, "subject": "On dev"})
    wait_for(lambda: repo_of(master, master.bob, FULL)["branch"] == "dev")
    wait_for(lambda: repo_of(master, master.bob, FULL)["graph"].get("state") == "ready")
    assert FULL not in daemon.code._servers  # its server held the graph of main: the next search loads dev's
    assert call(master, master.mine, "/api/code/update", {"repo": FULL}).json()["state"] == "updating"
    wait_for(lambda: repo_of(master, master.bob, FULL)["state"] == "failed")
    assert "No runner of" in repo_of(master, master.bob, FULL)["error"]  # the master runs none here
    old = Runner("carol", "laptop", {}, 0.0, {}, None)  # of a version from before the code base
    daemon.pool.runners[old.token] = old
    carol = daemon.board.user_token("carol")
    call(master, carol, "/api/code/update", {"repo": FULL})
    wait_for(lambda: "version from before the code base" in repo_of(master, master.bob, FULL)["error"])
    assert old.jobs == []
    # A graph that graphify cannot draw says why; it is drawn again on asking.
    (folder / "BROKEN").write_text("")
    assert call(master, master.bob, "/api/code/update", {"repo": FULL}).status_code == 200
    answer(daemon, runner, next_job(runner), state)
    wait_for(lambda: repo_of(master, master.bob, FULL)["graph"].get("state") == "failed")
    assert "graphify broke on this one" in repo_of(master, master.bob, FULL)["graph"]["error"]
    assert get(master, master.bob, "/api/code/search", repo=FULL, q="x").status_code == 400  # no graph now
    (folder / "BROKEN").unlink()
    assert call(master, master.bob, "/api/code/index", {"repo": FULL}).json()["graph"]["state"] == "indexing"
    wait_for(lambda: repo_of(master, master.bob, FULL)["graph"].get("state") == "ready")
    for big in (True, False):  # a graph too big for graphify's page: it says so, and the page drawn before is old
        if big:
            (folder / "NOPAGE").touch()
        else:
            (folder / "NOPAGE").unlink()
        call(master, master.bob, "/api/code/index", {"repo": FULL})
        wait_for(lambda: repo_of(master, master.bob, FULL)["graph"].get("state") == "ready")
        assert repo_of(master, master.bob, FULL)["graph"]["page"] is not big
    # A clone that fails says why, and stays to be tried again or removed.
    call(master, master.mine, "/api/code", {"url": "git@github.com:org/tool.git"})
    wait_for(lambda: repo_of(master, master.bob, "org/tool")["state"] == "failed")
    # The daemon starting again finds what ran then over.
    daemon.code.repos["org/tool"].state = "cloning"
    daemon.code._save()
    restarted = CodeBase(code, daemon.board, daemon.pool, str(fake_graphify(tmp_path)))
    assert restarted.repos["org/tool"].state == "failed" and "restarted meanwhile" in restarted.repos["org/tool"].error
    daemon.code = restarted
    # The terminal's `f9-swarm code`, through the daemon.
    link = DaemonLink(master.config.daemon, [], master.config.state_dir, base=master.url)
    args = SimpleNamespace(code_command="list")
    assert code_commands._act(args, link, master.bob) == 0
    printed = capsys.readouterr().out
    assert "SeeSawML" in printed and "graph of 4 nodes, 2 edges, 3 communities; added by bob" in printed
    assert "tool" in printed and f"from git@github.com:org/tool.git, in {code / 'org' / 'tool'}" in printed
    assert code_commands._act(SimpleNamespace(code_command="search", repo=FULL, query="fit"), link, master.bob) == 0
    assert capsys.readouterr().out.startswith('query_graph {"depth": 2, "question": "fit", "token_budget": 2000} by ')
    asked = SimpleNamespace(code_command="path", repo=FULL, source="Fit", target="Loader")
    assert code_commands._act(asked, link, master.bob) == 0
    assert capsys.readouterr().out.startswith('shortest_path {"source": "Fit", "target": "Loader"} by ')
    asked = SimpleNamespace(code_command="community", repo=FULL, community="1")
    assert code_commands._act(asked, link, master.bob) == 0
    assert capsys.readouterr().out.startswith('get_community {"community_id": 1, "token_budget": 2000} by ')
    # Who added it, or a master, removes it, through their runner; nobody else.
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

    server_of(master, master.bob, FULL)
    loaded = daemon.code._servers[FULL]
    threading.Thread(target=deliver, daemon=True).start()
    assert call(master, master.bob, "/api/code/remove", {"repo": f" {FULL}/"}).json() == {"removed": FULL}  # as typed
    assert (removed["action"], removed["dir"]) == ("remove", str(folder))
    assert FULL not in daemon.code.repos and not (code / ".graphs" / "ijs-f9-ljubljana" / "SeeSawML").exists()
    assert loaded.process.poll() is not None and FULL not in daemon.code._servers  # its server, too
    reasons = [event["reason"] for event in daemon.board.events(limit=40) if event["kind"] == "code"][::-1]
    assert reasons[0] == f"bob added {FULL} to the code base, from {url}" and f"bob switched {FULL} to dev" in reasons
    assert f"{ME} added other/SeeSawML to the code base, from https://gitlab.cern.ch/other/SeeSawML" in reasons
    assert reasons[-1] == f"bob removed {FULL} from the code base"


def test_the_agents_tools_list_search_explain_and_read_the_code_base_through_the_daemon():
    asked = []
    repos = [{"name": "SeeSawML", "branch": "main", "commit": "a" * 40, "subject": "First", "url": "https://x/SeeSawML",
              "folder": "/ceph/code/SeeSawML", "state": "ready", "graph": {"state": "ready", "nodes": 3}},
             {"name": "tool", "branch": "", "commit": "", "subject": "", "url": "git@x:tool.git", "folder": "/ceph/code/tool",
              "state": "failed", "graph": {}}]  # fmt: skip

    def got(path, **params):
        asked.append((path, params))
        return {"repos": repos} if path == "/api/code" else "x" * 50 if path.endswith("/read") else f"{path} {params}"

    tools = SourceTools()
    tools.client = SimpleNamespace(get=got)
    tools.config = SimpleNamespace(max_output_chars=20)
    assert tools._code_search() == (
        "SeeSawML (main at aaaaaaaa: First; 3 nodes) from https://x/SeeSawML, in /ceph/code/SeeSawML\n"
        "tool (default branch; graph not drawn, failed) from git@x:tool.git, in /ceph/code/tool"
    )
    assert tools._code_search("atlas/athena", "fit") == "/api/code/search {'repo': 'atlas/athena', 'q': 'fit'}"
    assert tools._code_search("SeeSawML") == "/api/code/search {'repo': 'SeeSawML', 'q': ''}"  # its overview
    assert tools._code_path("SeeSawML", "Fit", "run") == (
        "/api/code/path {'repo': 'SeeSawML', 'source': 'Fit', 'target': 'run'}"
    )
    assert tools._code_community("SeeSawML", "3") == "/api/code/community {'repo': 'SeeSawML', 'community': '3'}"
    explained = tools._code_explain(" atlas/athena ", "Fit")  # as given: the daemon takes the name as it is typed
    assert explained == "/api/code/explain {'repo': ' atlas/athena ', 'symbol': 'Fit'}"
    assert "chars omitted" in tools._code_read("SeeSawML", "src", 7)  # cut to max_output_chars
    assert asked[-1] == ("/api/code/read", {"repo": "SeeSawML", "file": "src", "offset": 7})
    tools.client = SimpleNamespace(get=lambda path, **params: {"repos": []})
    assert tools._code_search() == "The code base has no repository yet: a user adds one on its page of the website."
    assert repo_line(repos[0]).startswith("SeeSawML (main at aaaaaaaa")
    named = {"code_search", "code_explain", "code_path", "code_community", "code_read"}
    assert named <= set(SPECS) & set(SOURCE_SPECS)  # agents, subagents, MCP
    agent = {"name": "worker-1", "level": "member", "score": 0.0, "factor": 1.0}
    spec = CrewAgent("worker-1", "worker", "m", None, "work", "read", 10, 1000, 30.0, "")
    told = preamble(agent, spec, [], "", code=True)
    assert "The swarm has a code base" in told and "They are shared copies: never change them." in told
    assert "The swarm has a code base" not in preamble(agent, spec, [], "")


def test_the_runner_says_whether_it_clones_and_does_the_code_bases_jobs(tmp_path, config_file):
    from f9_swarm.config import load_config
    from f9_swarm.swarm import runner as runner_module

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
    from f9_swarm.config import load_config
    from f9_swarm.swarm import wake
    from f9_swarm.swarm.admin import CODE_BASE, SPECS, AdminTools, manual_of

    asked = []

    def got(path, **params):
        asked.append((path, params))
        return {"repos": []} if path == "/api/code" else f"{path} {params}"

    tools = AdminTools(SimpleNamespace(get=got))
    assert {"code_search", "code_explain", "code_path", "code_community", "code_read"} <= set(SPECS)  # by SPECS
    assert {schema["function"]["name"] for schema in tools.schemas()} >= {"code_search", "code_explain", "code_read"}
    assert (
        tools.call("code_search", "{}")
        == "The code base has no repository yet: a user adds one on its page of the website."
    )
    assert (
        tools.call("code_search", json.dumps({"repo": "SeeSawML", "query": "fit"}))
        == "/api/code/search {'repo': 'SeeSawML', 'q': 'fit'}"
    )
    assert (
        tools.call("code_search", json.dumps({"repo": "SeeSawML"})) == "/api/code/search {'repo': 'SeeSawML', 'q': ''}"
    )
    assert tools.call("code_path", json.dumps({"repo": "SeeSawML", "source": "A", "target": "B"})) == (
        "/api/code/path {'repo': 'SeeSawML', 'source': 'A', 'target': 'B'}"
    )
    assert tools.call("code_community", json.dumps({"repo": "atlas/athena", "community": "torch"})) == (
        "/api/code/community {'repo': 'atlas/athena', 'community': 'torch'}"
    )
    assert tools.call("code_explain", json.dumps({"repo": "SeeSawML", "symbol": "Fit"})) == (
        "/api/code/explain {'repo': 'SeeSawML', 'symbol': 'Fit'}"
    )
    assert tools.call("code_read", json.dumps({"repo": "SeeSawML", "path": "src/fit.py"})) == (
        "/api/code/read {'repo': 'SeeSawML', 'file': 'src/fit.py', 'offset': 0}"
    )
    with_code = load_config(config_file(swarm={"code_dir": str(tmp_path / "code")}))
    assert CODE_BASE in manual_of(with_code) and CODE_BASE in wake.instructions(with_code)  # Claude's and the others'
    assert CODE_BASE not in manual_of(load_config(config_file()))
