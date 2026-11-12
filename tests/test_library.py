import json
import stat
import struct
import subprocess

import pytest
from test_admin import CREW, MODELS, ROLES
from test_daemon import join, repository, runner, swarm  # noqa: F401  the fixtures
from test_teamwork import ADMIN, Direct

from f9_swarm.agents.runs import Run
from f9_swarm.config import load_config
from f9_swarm.swarm import lifecycle
from f9_swarm.swarm.admin import AdminTools, origin_of
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.hub import Hub, route
from f9_swarm.swarm.library import RoleLibrary
from f9_swarm.swarm.member import Changes
from f9_swarm.swarm.powers import Actor


def vec(*values):
    """Return a vector as the library keeps it."""
    return struct.pack(f"{len(values)}f", *values)


def test_the_library_keeps_a_role_once_by_its_name_and_finds_it_by_words(tmp_path):
    library = RoleLibrary(tmp_path / "library.db")
    assert library.add(
        "tnanalysis-expert", "worker", "Knows TNAnalysis, the C++ histogramming of the analysis.",
        "You know TNAnalysis.", ["qwen3.8-27b"], "specialists",
    )  # fmt: skip
    assert not library.add("tnanalysis-expert", "worker", "Another", "Another prompt")  # a name is one role
    assert library.get("tnanalysis-expert")["models"] == ["qwen3.8-27b"]
    library.add("ml-engineer", "worker", "", "Trains and debugs the networks. Knows PyTorch.", forum="talk", user="ann")
    made = library.get("ml-engineer")
    assert (made["description"], made["source"], made["forum"], made["user"]) == (
        "Trains and debugs the networks", "admin", "talk", "ann",
    )  # fmt: skip  # a role an Admin made is described by its prompt's first sentence
    library.hired("tnanalysis-expert", 3)
    assert [role["name"] for role in library.roles()] == ["tnanalysis-expert", "ml-engineer"]  # the most hired first
    assert [role["name"] for role in library.search("histogramming")] == ["tnanalysis-expert"]
    assert [role["name"] for role in library.search("")] == ["tnanalysis-expert", "ml-engineer"]
    assert stat.S_IMODE((tmp_path / "library.db").stat().st_mode) == 0o600
    with pytest.raises(ValueError, match="comes from one of"):
        library.add("x", "worker", "d", "p", source="elsewhere")


def test_the_library_finds_roles_by_meaning_once_embedded_and_anew_for_another_model(tmp_path):
    library = RoleLibrary(tmp_path / "library.db")
    if not library.vectors:
        pytest.skip("needs sqlite-vec")
    library.add("alpha", "worker", "First", "First prompt")
    library.add("beta", "worker", "Second", "Second prompt")
    pending = library.unembedded(10)
    assert [text.split(",")[0] for _, text in pending] == ["alpha", "beta"]
    library.store_vectors([(pending[0][0], vec(1, 0)), (pending[1][0], vec(0, 1))], "embedder")
    assert library.unembedded(10) == []
    assert [role["name"] for role in library.search("nothing like it", vec(0.1, 1.0))] == ["beta", "alpha"]
    library.keep_vectors_of("another-embedder")
    assert len(library.unembedded(10)) == 2  # every role is embedded anew


@pytest.fixture
def two(config_file, tmp_path):
    """Return the hubs of two subforums, not serving, that share one role library, with the library."""
    path = config_file(models=MODELS, roles=ROLES, crew=CREW, swarm={"dir": str(tmp_path / "swarms")})
    config = load_config(path)
    library = RoleLibrary(tmp_path / "library.db")
    hubs = []
    for number, goal in enumerate(("Find the NaN", "Speed up the loader")):
        directory = lifecycle.create(config.swarm, goal, tmp_path / f"user-{number}", 1.0, 10.0)
        hub = Hub(config, directory, path, library=library)
        hub.board.set("status", "running")
        hub.board.set("owner", f"user-{number}")
        hubs.append(hub)
    yield hubs, library
    for hub in hubs:
        hub.board.close()
    library.close()


def test_a_role_an_admin_makes_is_kept_in_the_library_and_hired_as_it_is_in_another_subforum(two):
    (first, second), library = two
    prompt = "Knows ROOT and its histograms. Writes C++ that the analysis builds."
    first.crew.hire("admin", "root-expert", "m", like="worker", prompt=prompt)
    kept = library.get("root-expert")
    assert (kept["like"], kept["prompt"], kept["source"], kept["user"], kept["hires"]) == (
        "worker", prompt, "admin", "user-0", 1,
    )  # fmt: skip
    assert kept["forum"] == first.board.forum
    assert "1 role of the role library" in second.crew.describe()  # the Admin learns of it
    with pytest.raises(BoardError, match="in the role library already"):
        second.crew.hire("admin", "root-expert", "m", like="worker", prompt="Something else")
    [hired] = second.crew.hire("admin", "root-expert", "m")
    agent = second.board.actor(hired)
    assert (agent["spec"], agent["prompt"]) == ("worker", prompt) and library.get("root-expert")["hires"] == 2
    assert [role["name"] for role in Direct(second, ADMIN).get("/api/roles", q="histograms")] == ["root-expert"]
    said = AdminTools(Direct(second, ADMIN)).call("roles", json.dumps({"query": "ROOT C++"}))
    assert "- root-expert (like worker; made by an Admin; hired 2 times): Knows ROOT" in said  # of a swarm of its own
    assert "Hire one by its name, as it is" in said


def test_a_swarm_without_the_daemon_has_no_library_and_says_so(two, config_file, tmp_path):
    (first, _), _ = two
    alone = Hub(first.config, first.directory, first.config_file)
    with pytest.raises(BoardError, match="no role library"):
        alone.crew.library_search("anything")


def test_a_result_keeps_its_evidence_as_its_agent_said_it_and_as_its_process_measured_it(two):
    (hub, _), _ = two
    [name] = hub.crew.hire("admin", "worker", "m")
    worker = Actor(name, "member")
    task = hub.board.add_task("admin", "Fix the NaN", assignee=name)
    hub.board.update_task(task, status="working")
    report = {
        "task": task, "outcome": "done", "title": "Clamped the softmax", "body": "The NaN is gone.",
        "test": "pytest tests/test_loss.py::test_nan: failed before, passed after", "unverified": "  the GPU run ",
    }  # fmt: skip
    post = route(hub, worker, "POST", "/api/report", {}, report)["post"]
    assert hub.board.get_post(post)["evidence"] == {
        "test": "pytest tests/test_loss.py::test_nan: failed before, passed after", "unverified": "the GPU run",
    }  # fmt: skip
    measured = {
        "task": task, "files": ["loss.py", "tests/test_loss.py"],
        "commands": [{"command": "pytest -q", "exit": 0, "output": "3 passed"}, {"command": " ", "exit": 1}],
    }  # fmt: skip
    assert route(hub, Actor("someone-else", "member"), "POST", "/api/evidence", {}, measured) == {"post": None}
    assert "files" not in hub.board.get_post(post)["evidence"]  # an agent adds evidence to its own result alone
    assert route(hub, worker, "POST", "/api/evidence", {}, measured) == {"post": post}
    evidence = hub.board.get_post(post)["evidence"]
    assert evidence["files"] == ["loss.py", "tests/test_loss.py"] and evidence["test"].startswith("pytest")
    assert evidence["commands"] == [{"command": "pytest -q", "exit": 0, "output": "3 passed"}]  # none without a command
    assert route(hub, worker, "POST", "/api/evidence", {}, {**measured, "files": ["other.py"]}) == {"post": None}
    assert hub.board.get_post(post)["evidence"]["files"] == ["loss.py", "tests/test_loss.py"]  # measured once


def test_a_run_tells_the_commands_its_agent_ran_with_their_exit_codes_of_any_agent():
    run = Run.new("Fix it", "full", "/tmp", "You fix things.")
    run.earlier = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "1", "function": {"name": "bash", "arguments": json.dumps({"command": "make"})}}]},
        {"role": "tool", "tool_call_id": "1", "content": "[exit code 2]\nerror: no rule"},
    ]  # fmt: skip
    run.messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "2", "function": {"name": "Bash", "arguments": json.dumps({"command": "pytest -q"})}},
            {"id": "3", "function": {"name": "read_file", "arguments": json.dumps({"path": "a.py"})}}]},
        {"role": "tool", "tool_call_id": "2", "content": "3 passed"},
    ]  # fmt: skip
    assert run.commands() == [
        {"command": "make", "exit": 2, "output": "[exit code 2]\nerror: no rule"},
        {"command": "pytest -q", "exit": None, "output": "3 passed"},
    ]
    assert run.commands(limit=1) == [{"command": "pytest -q", "exit": None, "output": "3 passed"}]


def test_the_changes_of_a_task_tell_the_files_its_branch_changed(tmp_path):
    checkout = repository(tmp_path / "repo")
    workdir = tmp_path / "worktree"
    git = ["git", "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "worktree", "add", "-q", "-b", "task-1", str(workdir)], check=True)
    (workdir / "loss.py").write_text("x = 2\n")
    subprocess.run(["git", "-C", str(workdir), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(workdir), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Fix"],
        check=True,
    )
    changes = Changes(checkout, tmp_path / "swarm", {"id": 1}, "worker-1", workdir, "task-1")
    assert changes.files() == ["loss.py"]
    assert Changes(checkout, tmp_path / "swarm", {"id": 1}, "worker-1", workdir, None).files() == []  # no work kept


def test_every_task_and_post_tells_the_version_of_the_prompts_its_subforum_runs_with(two):
    (hub, _), _ = two
    task = hub.board.add_task("admin", "Fix the NaN")
    post = hub.board.post("admin", "guidance", "Look at the loss")
    assert hub.board.get_task(task)["version"] == "config" and hub.board.get_post(post)["version"] == "config"
    hub.board.set("prompts", "v2")
    assert hub.board.get_task(hub.board.add_task("admin", "And the loader"))["version"] == "v2"
    assert hub.board.get_post(hub.board.post("admin", "guidance", "Profile it"))["version"] == "v2"


def test_the_daemon_keeps_the_roles_admins_made_in_the_library_and_embeds_them(swarm, runner, tmp_path, monkeypatch):  # noqa: F811
    daemon, config, _ = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "a"))
    board = daemon.board.scope(forum)
    board.add_actor("root-expert-1", "member", role="root-expert", spec="worker", prompt="Knows ROOT.")
    assert daemon.seed_library() == 1 and daemon.seed_library() == 0  # once
    kept = daemon.library.get("root-expert")
    assert (kept["forum"], kept["source"], kept["user"]) == (forum, "admin", board.get("owner"))
    assert daemon.hubs[forum].crew.library is daemon.library  # its Admin finds it
    if not daemon.library.vectors:
        return
    monkeypatch.setattr(daemon.pool, "embed", lambda texts, query=False: [vec(1, 0) for _ in texts])
    daemon.embed_round("qwen3-embedding-0.6b")
    assert daemon.library.unembedded(10) == []
    assert "roles" in daemon.master.overview() and daemon.master.overview()["roles"][0]["name"] == "root-expert"


def test_a_role_of_the_library_says_where_it_comes_from():
    assert origin_of({"source": "admin", "forum": "talk"}) == "made by the Admin of talk"
    assert origin_of({"source": "admin", "forum": ""}) == "made by an Admin"
    assert origin_of({"source": "specialists", "forum": ""}) == "a specialist of the swarm"
    assert origin_of({"source": "specialists", "forum": "talk"}) == "a specialist of talk"
