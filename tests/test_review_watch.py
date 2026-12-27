"""What an agent of a review tells the daemon as it works, and what it leaves behind: nothing, whatever its end."""

import dataclasses
import json
import os
import signal
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import BASE
from test_daemon import ME, FakeProcess, wait_for
from test_no_board import GLM, upstream  # noqa: F401  the fixture

from f9_ai import log
from f9_ai.agents.runs import Run
from f9_ai.agents.sandbox import SANDBOX_VARIABLE
from f9_ai.config import load_config
from f9_ai.log import logger
from f9_ai.review import packages
from f9_ai.review.watch import DRAFT_CHARS, WatchedStore
from f9_ai.swarm import copies
from f9_ai.swarm import runner as runner_module
from f9_ai.swarm import subagent as subagent_module
from f9_ai.swarm.client import HubError
from f9_ai.swarm.runner import Runner
from f9_ai.swarm.subagents import KEEP_VARIABLE, LIMITS_VARIABLE, REVIEW_VARIABLE, TASK_VARIABLE, WOKEN_VARIABLE


@pytest.fixture(autouse=True)
def nobody_listens(monkeypatch):
    """Leave no store of a test listening to the log and the model of the next."""
    monkeypatch.setattr("f9_ai.review.watch.listeners", [])
    kept = list(logger.filters)
    yield
    logger.filters[:] = kept


class Hub:
    """The daemon, which may be away."""

    def __init__(self) -> None:
        self.told: list[dict[str, Any]] = []
        self.away = False

    def post(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        if self.away:
            raise HubError("The daemon does not answer.")
        assert path == "/api/subagents/events"
        self.told.append(json.loads(json.dumps(data)))
        return {}


def test_the_daemon_hears_each_step_once_and_what_the_model_writes_now(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO", logger="f9_ai")  # as the process of an agent logs
    listening: list[Any] = []
    monkeypatch.setattr("f9_ai.review.watch.listeners", listening)
    monkeypatch.setattr(log, "listeners", listening)
    monkeypatch.setattr("f9_ai.review.watch.TELL_SECONDS", 3600.0)  # the test tells
    hub = Hub()
    store = WatchedStore(tmp_path / "runs", hub)
    store.watch()
    logger.info("Waiting for m to load on pc16")
    store.tell()
    assert hub.told[-1]["events"] == [] and hub.told[-1]["now"]["line"] == "Waiting for m to load on pc16"
    store.tell()
    assert len(hub.told) == 1  # nothing is new
    run = Run.new("Review it.", "read", tmp_path, "You are an agent.")
    store.save(run)
    store.tell()
    assert hub.told[-1]["from"] == 0 and [(event["kind"], event["text"]) for event in hub.told[-1]["events"]] == [
        ("user", "Review it."),
        ("harness", "Waiting for m to load on pc16"),  # what F9 AI does is a step, after the task
    ]
    log.stream("Let me ")
    log.stream("look.")
    store.tell()
    assert hub.told[-1]["now"]["draft"] == "Let me look." and hub.told[-1]["events"] == []
    log.stream("z" * 5000)
    store.tell()
    assert hub.told[-1]["now"]["draft"] == "z" * DRAFT_CHARS  # its end
    run.messages.append({"role": "assistant", "content": "", "reasoning_content": "Let me look."})
    store.save(run)
    hub.away = True
    store.tell()  # lost, and no failure of the agent's
    hub.away = False
    store.tell()
    assert hub.told[-1]["from"] == 2 and hub.told[-1]["events"][0]["reasoning"] == "Let me look."
    assert hub.told[-1]["now"]["draft"] == ""  # it is a step now
    run.messages[-1]["content"] = "It is right."  # the same turn, a block later
    run.messages.append({"role": "user", "content": "Report."})
    store.save(run)
    store.tell()
    assert hub.told[-1]["from"] == 2 and [event["text"] for event in hub.told[-1]["events"]] == [
        "It is right.",
        "Report.",
    ]
    logger.info("turn 1: 5s, ctx 2.0k, -> bash")  # steps already
    logger.info("  -> bash(ls)")
    logger.debug("Nothing for a reader")
    logger.info("Context full, 236k of 262k tokens: asking for handoff notes")
    store.tell()  # at once, before the run is saved again
    assert hub.told[-1]["from"] == 4 and hub.told[-1]["events"] == [
        {"kind": "harness", "text": "Context full, 236k of 262k tokens: asking for handoff notes"}
    ]
    assert hub.told[-1]["now"]["compactions"] == 0
    run.messages[-1]["content"] = "Report now."  # a step before that line
    run.compactions = 1
    store.save(run)
    store.tell()
    assert hub.told[-1]["now"]["compactions"] == 1
    assert hub.told[-1]["from"] == 3 and [event["kind"] for event in hub.told[-1]["events"]] == ["user", "harness"]

    before = Run(**json.loads(json.dumps(dataclasses.asdict(run))))  # it goes on after its report, in another process
    before.messages.append({"role": "user", "content": "One more question."})
    woken = WatchedStore(tmp_path / "runs", hub)
    woken.watch()
    logger.info("Starting m on pc17")
    woken.go_on(before)
    woken.save(before)
    woken.tell()
    assert hub.told[-1]["from"] == 5 and [event["text"] for event in hub.told[-1]["events"]] == [
        "One more question.",
        "Starting m on pc17",
    ]
    assert hub.told[-1]["now"]["compactions"] == 0  # those of before were told
    store.forget()
    assert not list((tmp_path / "runs").glob("*.json"))


@pytest.fixture
def agent(config_file, tmp_path, monkeypatch, upstream):  # noqa: F811  the fixture
    """Return an agent of a review on a copy, whose process the test runs, with the daemon it reports to."""
    monkeypatch.setenv("CERN_API_KEY", "cern-key")
    cern = {"url": f"{upstream.root}/v1", "private_dir": str(tmp_path / "private"), "proxy": ""}
    path = config_file(models={**BASE["models"], "glm": GLM}, cern=cern)
    upstream.plain = True  # the gateway answers in a line
    sent: list[tuple[str, dict[str, Any]]] = []
    client = SimpleNamespace(
        post=lambda where, data: sent.append((where, data)) or {}, get=lambda where, **params: {"tools": {}}
    )
    monkeypatch.setattr(subagent_module, "HubClient", lambda port, token, base: client)
    at_exit: list[Any] = []
    monkeypatch.setattr(subagent_module.atexit, "register", at_exit.append)
    handlers: dict[int, Any] = {}
    monkeypatch.setattr(subagent_module.signal, "signal", handlers.__setitem__)
    for name in packages.VARIABLES:
        monkeypatch.setenv(name, "of-the-user")  # so that the test's end puts them back
    settings = {
        "F9_AI_CONFIG": str(path),
        "F9_AI_TOKEN": "t",
        "F9_AI_API": "http://127.0.0.1:1",
        "TMPDIR": str(tmp_path),
    }
    for name, value in {**settings, "F9_AI_SUBAGENT_TASK": "Review it.", REVIEW_VARIABLE: "1"}.items():
        monkeypatch.setenv(name, value)
    copy = tmp_path / "copies" / ME / "0123456789ab"
    (copy / "repo").mkdir(parents=True)
    monkeypatch.setenv(SANDBOX_VARIABLE, str(copy))
    subprocess.run(["git", "init", "-q", str(copy / "repo")], check=True)
    monkeypatch.setattr(subagent_module, "write_changes", lambda copy: None)
    return SimpleNamespace(
        sent=sent,
        at_exit=at_exit,
        handlers=handlers,
        copy=copy,
        runs=load_config(path).state_dir / "runs",
        asked=upstream.seen,
    )


def test_an_agent_of_a_review_tells_its_steps_before_its_report_and_keeps_no_record(agent):
    assert subagent_module.main(["a1", "glm", "full", str(agent.copy), "-", "."]) == 0
    places = [where for where, _ in agent.sent]
    assert places[-2:] == ["/api/subagents/events", "/api/subagents/report"]
    events = [event for where, data in agent.sent if where.endswith("events") for event in data["events"]]
    assert events[0]["kind"] == "user" and events[0]["text"].startswith("Review it.") and events[-1]["text"] == "Hi"
    cache = packages.ROOT / packages.week()
    assert os.environ["UV_CACHE_DIR"] == str(cache / "uv") and os.environ["XDG_CACHE_HOME"] == str(cache)
    mine = packages.ROOT / agent.copy.name
    assert os.environ["UV_PROJECT_ENVIRONMENT"] == str(mine / "venv") and os.environ["UV_COMPILE_BYTECODE"] == "1"
    assert mine.is_dir() and packages.ROOT.stat().st_mode & 0o777 == 0o700
    assert len(list(agent.runs.glob("*.json"))) == 1
    for forget in agent.at_exit:
        forget()
    assert not list(agent.runs.glob("*.json"))


def test_an_agent_goes_on_from_its_transcript_after_its_report(agent, tmp_path, monkeypatch):
    def run() -> list[dict[str, Any]]:
        """Return what an agent tells of its steps, from its start to its end."""
        agent.sent.clear()
        assert subagent_module.main(["a1", "glm", "full", str(agent.copy), "-", "."]) == 0
        for forget in agent.at_exit:
            forget()
        assert not list(agent.runs.glob("*.json"))
        return [data for where, data in agent.sent if where.endswith("events") and data["events"]]

    run()
    kept = agent.copy / "transcript.json"
    assert not kept.exists()  # nobody asks it to go on
    monkeypatch.setenv(KEEP_VARIABLE, "1")
    outside = tmp_path / "of-the-user"
    outside.write_text("mine")
    kept.symlink_to(outside)  # by the code it ran
    first = run()
    assert first[0]["from"] == 0 and outside.read_text() == "mine" and not kept.is_symlink()
    said = json.loads(kept.read_text())
    assert [message["role"] for message in said["messages"]] == ["system", "user", "assistant"]
    kept.write_text(json.dumps({**said, "id": "../../x", "workdir": "/", "mode": "none", "compactions": 7}))  # also so
    monkeypatch.setenv(WOKEN_VARIABLE, "1")
    monkeypatch.setenv(TASK_VARIABLE, "Also for a < 0?")
    second = run()
    asked = agent.asked[-1][1]["messages"]
    assert [message["role"] for message in asked] == ["system", "user", "assistant", "user"]
    assert asked[1]["content"].startswith("Review it.") and asked[3]["content"].startswith("Also for a < 0?")
    assert second[0]["from"] == 2 and second[0]["events"][0]["text"].startswith("Also for a < 0?")
    now = json.loads(kept.read_text())
    assert now["turns"] == 2 * said["turns"] and now["mode"] == "full" and now["workdir"] == said["workdir"]
    assert now["id"] not in (said["id"], "../../x") and len(now["messages"]) == 5
    monkeypatch.setenv(TASK_VARIABLE, "And now?")
    given: list[tuple[int, float]] = []
    monkeypatch.setattr(
        subagent_module,
        "Agent",
        lambda run, chat, tools, store, limits, *_: given.append(
            (limits.max_compactions, limits.compact_at * chat.n_ctx)
        ),
    )
    kept.unlink()
    assert subagent_module.main(["a1", "glm", "full", str(agent.copy), "-", "."]) == 2  # with no transcript, it says so
    assert "transcript.json" in agent.sent[-1][1]["final"]
    kept.write_text(json.dumps({**said, "compactions": 7}))
    subagent_module.main(["a1", "glm", "full", str(agent.copy), "-", "."])
    config = load_config(Path(os.environ["F9_AI_CONFIG"]))
    window = config.models["glm"].context
    own = config.agent.compact_at * window
    for tokens in (int(own) - 100, window):  # below where it compacts by itself, and above it
        monkeypatch.setenv(LIMITS_VARIABLE, json.dumps({"compact_tokens": tokens}))
        subagent_module.main(["a1", "glm", "full", str(agent.copy), "-", "."])
    assert [count for count, _ in given] == [7 + config.agent.max_compactions] * 3
    assert [tokens for _, tokens in given] == pytest.approx([own, int(own) - 100, own])


def test_the_sandbox_of_an_agent_has_its_environment_and_the_cache(agent, monkeypatch):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    monkeypatch.setenv("OMP_NUM_THREADS", "4")
    given: list[dict[str, Any]] = []

    def work(config: Any, client: Any, name: str, mode: str, folder: Path, *others: Any) -> Any:
        made = subagent_module.sources_config(config, folder, folder, 60)
        given.append(json.loads(made.read_text())["mcpServers"]["f9-ai"]["env"])
        raise RuntimeError("That is all.")

    monkeypatch.setattr(subagent_module, "work", work)
    subagent_module.main(["a1", "glm", "full", str(agent.copy), "-", "."])
    mine, cache = packages.ROOT / agent.copy.name, packages.ROOT / packages.week()
    assert os.environ[SANDBOX_VARIABLE] == f"{agent.copy}:{mine}:{cache}"
    assert os.environ["UV_CACHE_DIR"] == str(cache / "uv")
    # the bash of a Claude session is our MCP server's, which must hear of them
    assert {name: given[0][name] for name in packages.VARIABLES} == {
        name: os.environ[name] for name in packages.VARIABLES
    }
    assert given[0]["CUDA_VISIBLE_DEVICES"] == "" and given[0]["OMP_NUM_THREADS"] == "4"
    assert given[0][SANDBOX_VARIABLE] == os.environ[SANDBOX_VARIABLE]


def test_one_that_is_stopped_keeps_no_record_either(agent, monkeypatch):
    def work(*args: Any) -> Any:
        args[-1].save(Run.new("Review it.", "read", agent.copy, "You are an agent."))
        agent.handlers[signal.SIGTERM](signal.SIGTERM, None)  # as the runner stops it

    monkeypatch.setattr(subagent_module, "work", work)
    with pytest.raises(SystemExit):
        subagent_module.main(["a1", "glm", "read", str(agent.copy), "-", "."])
    assert os.environ["UV_CACHE_DIR"] == "of-the-user"  # it reads alone
    assert len(list(agent.runs.glob("*.json"))) == 1
    for forget in agent.at_exit:
        forget()
    assert not list(agent.runs.glob("*.json"))


def test_an_agent_that_a_user_hired_keeps_its_record_and_the_users_caches(agent, monkeypatch):
    monkeypatch.delenv(REVIEW_VARIABLE)
    assert subagent_module.main(["a1", "glm", "full", str(agent.copy), "-", "."]) == 0
    assert [where for where, _ in agent.sent] == ["/api/subagents/report"]
    assert not agent.at_exit and not agent.handlers and len(list(agent.runs.glob("*.json"))) == 1
    assert os.environ["UV_CACHE_DIR"] == "of-the-user"


def test_the_runner_deletes_the_copy_of_a_review_and_ends_what_still_runs_in_it(config_file, tmp_path, monkeypatch):
    shared = tmp_path / "copies"
    config = load_config(config_file(daemon={"subagents": str(shared)}))
    monkeypatch.setattr("f9_ai.swarm.executor.popen", FakeProcess)
    runner = Runner(config, None, "")
    monkeypatch.setattr(Runner, "api", "http://127.0.0.1:1")

    def start(key: str, name: str, env: dict[str, str]) -> Path:
        copy = shared / ME / name
        (copy / "repo" / "cache").mkdir(parents=True)
        (copy / "repo" / "cache" / "a.py").write_text("x = 1\n")
        (copy / "repo" / "cache").chmod(0o500)  # nothing in it can be deleted
        runner.start({"key": key, "forum": f"~{ME}", "owner": ME, "module": "m", "args": [], "env": env,
                      "log": str(tmp_path / "log"), "sandbox": str(copy)})  # fmt: skip
        return copy

    for name in ("0123456789ab", "0123456789ad", "aaaaaaaaaaaa", packages.week(), "2020-W01", "2020-W01-sandbox"):
        (packages.ROOT / name / "uv").mkdir(parents=True)

    def local() -> set[str]:
        return {folder.name for folder in packages.ROOT.iterdir()}

    reviewed = start("~x/a1", "0123456789ab", {REVIEW_VARIABLE: "1"})
    going = start("~x/a3", "0123456789ad", {REVIEW_VARIABLE: "1"})
    hired = start("~x/a2", "0123456789ac", {})
    outside = tmp_path / "work"
    outside.mkdir()
    left = subprocess.Popen(["sleep", "60"], cwd=reviewed / "repo", start_new_session=True)
    other = subprocess.Popen(["sleep", "60"], cwd=outside, start_new_session=True)
    try:
        for key in ("~x/a1", "~x/a2"):
            runner.executor._processes[key].code = 0
        runner.collect()
        wait_for(lambda: not reviewed.exists())
        assert left.wait(timeout=10) == -signal.SIGKILL and other.poll() is None
        time.sleep(0.2)
        assert (hired / "repo" / "cache" / "a.py").exists()  # its user takes its changes from there
        assert not runner.scratch_of("~x/a1").exists() and list(runner.copies.values()) == [going]
        # its environment is gone, and that of one that a runner of before left, but not the caches another may use
        assert local() == {"0123456789ad", packages.week(), "2020-W01", "2020-W01-sandbox"}
        runner.executor._processes["~x/a3"].code = 0
        runner.collect()
        wait_for(lambda: not going.exists())
        assert local() == {packages.week()}
    finally:
        (hired / "repo" / "cache").chmod(0o700)
        for process in (left, other):
            process.kill()
            process.wait()


def test_the_copy_of_an_agent_that_may_go_on_stays_until_the_review_ends(config_file, tmp_path, monkeypatch):
    shared = tmp_path / "copies"
    monkeypatch.setattr("f9_ai.swarm.executor.popen", FakeProcess)
    runner = Runner(load_config(config_file(daemon={"subagents": str(shared)})), None, "")
    monkeypatch.setattr(Runner, "api", "http://127.0.0.1:1")

    def start(key: str, name: str) -> Path:
        copy = shared / ME / name
        (copy / "repo").mkdir(parents=True, exist_ok=True)
        (packages.ROOT / name).mkdir(parents=True, exist_ok=True)
        runner.start({"key": key, "forum": f"~{ME}", "owner": ME, "module": "m", "args": [], "sandbox": str(copy),
                      "env": {REVIEW_VARIABLE: "1", KEEP_VARIABLE: "1"}, "log": str(tmp_path / "log")})  # fmt: skip
        return copy

    def end(key: str) -> None:
        runner.executor._processes[key].code = 0
        runner.collect()

    first, second = start("~x/a1", "0123456789ab"), start("~x/a2", "0123456789ad")
    left = subprocess.Popen(["sleep", "60"], cwd=first / "repo", start_new_session=True)
    end("~x/a1")
    end("~x/a2")
    assert left.wait(timeout=10) == -signal.SIGKILL and not runner.scratch_of("~x/a1").exists()
    runner.clean()
    assert first.exists() and (packages.ROOT / first.name).exists()  # for it to go on
    start("~x/a1", first.name)
    end("~x/a1")
    runner.handle({"kind": "drop", "copies": [first.name, "aaaaaaaaaaaa"]})
    wait_for(lambda: not first.exists() and not (packages.ROOT / first.name).exists())
    assert second.exists() and (packages.ROOT / second.name).exists()
    copies.discard(second)  # by the daemon, which this runner did not hear
    runner.clean()
    assert not runner.copies and not runner.lasting and not (packages.ROOT / second.name).exists()


def test_a_runner_cleans_up_as_it_starts_and_every_hour_what_one_that_was_killed_left(config_file, monkeypatch):
    runner = Runner(load_config(config_file()), None, "")
    monkeypatch.setattr(runner, "renew", lambda: None)
    left = [packages.ROOT / name for name in ("0123456789ab", "2020-W01", packages.week())]
    for folder in left:
        (folder / "venv").mkdir(parents=True)
    runner.report()
    wait_for(lambda: [folder.exists() for folder in left] == [False, False, True])
    left[0].mkdir()
    runner.report()
    time.sleep(0.2)
    assert left[0].exists()  # within the hour
    runner._renewed = time.time() - runner_module.RENEW_SECONDS - 1
    runner.report()
    wait_for(lambda: not left[0].exists())


def test_a_runner_deletes_nothing_but_a_copy_of_the_agents_user(config_file, tmp_path, monkeypatch):
    config = load_config(config_file(daemon={"subagents": str(tmp_path / "copies")}))
    monkeypatch.setattr("f9_ai.swarm.executor.popen", FakeProcess)
    runner = Runner(config, None, "")
    monkeypatch.setattr(Runner, "api", "http://127.0.0.1:1")
    (tmp_path / "mine" / "0123456789ab" / "repo").mkdir(parents=True)
    job = {"key": "~x/a1", "forum": "~x", "owner": ME, "module": "m", "args": [], "env": {REVIEW_VARIABLE: "1"},
           "log": str(tmp_path / "log"), "sandbox": str(tmp_path / "mine" / "0123456789ab")}  # fmt: skip
    runner.start(job)
    assert not runner.copies


def test_a_link_out_of_a_folder_is_deleted_and_what_it_points_to_stays(tmp_path):
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "a.txt").write_text("mine")
    kept.chmod(0o500)
    folder = tmp_path / "folder"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "out").symlink_to(kept)
    (folder / "sub").chmod(0o500)
    assert copies.discard(folder) and not folder.exists()
    assert (kept / "a.txt").read_text() == "mine" and kept.stat().st_mode & 0o777 == 0o500
    assert copies.discard(folder)  # gone already
    kept.chmod(0o700)
    assert runner_module.SCRATCH.startswith(str(tmp_path.parents[1]))  # a test's, never your runner's
