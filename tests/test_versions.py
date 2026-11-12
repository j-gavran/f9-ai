"""The versions of the optimized prompts at work: a new subforum takes the active one when its owner asks, keeps it
while it runs, and every task and post says it; and how each version does in live work.
"""

from pathlib import Path

import pytest
import yaml
from test_daemon import ME, join, repository, runner, swarm  # noqa: F401  the fixtures

from f9_swarm.config import load_config
from f9_swarm.swarm.admin import MANUAL, manual_of
from f9_swarm.swarm.board import Board

FRONT = Path(__file__).resolve().parents[1] / "f9_swarm" / "web" / "front.html"
VERSION = {
    "roles/worker.md": "You fix one thing, and run its test before and after.\n",
    "admin.md": "You are the Admin, as the board taught.\n",
    "specialists/root-expert.md": "Knows ROOT, as the board taught.\n",
}


def test_a_subforum_that_asks_for_optimized_prompts_runs_with_the_active_version_and_keeps_it(
    swarm,  # noqa: F811
    runner,  # noqa: F811
    tmp_path,
):
    daemon, config, _ = swarm
    daemon.library.add("root-expert", "worker", "", "Knows ROOT.")
    assert daemon.options(ME)["prompts"] == "config"  # none active: the box is off
    daemon.library.add_version(VERSION, ME)
    daemon.library.activate("v1")
    assert daemon.options(ME)["prompts"] == "v1"
    taught = join(daemon, config, runner.token, repository(tmp_path / "a"), prompts=True)
    plain = join(daemon, config, runner.token, repository(tmp_path / "b"), goal="Speed up the loader")
    board = daemon.board.scope(taught)
    assert board.get("prompts") == "v1" and daemon.board.scope(plain).get("prompts") == "config"
    kept = yaml.safe_load((daemon.forums / taught / "prompts.yaml").read_text())
    assert kept == {"version": "v1", "files": VERSION} and not (daemon.forums / plain / "prompts.yaml").exists()
    hub = daemon.hubs[taught]
    assert hub.config.roles["worker"].prompt == VERSION["roles/worker.md"].strip()
    assert manual_of(hub.config).startswith("You are the Admin, as the board taught.")
    assert hub.crew.role_spec("root-expert") == ("worker", "Knows ROOT, as the board taught.")
    other = daemon.hubs[plain]
    assert other.config.roles["worker"].prompt == config.roles["worker"].prompt and manual_of(other.config).startswith(
        MANUAL
    )
    assert other.crew.role_spec("root-expert") == ("worker", "Knows ROOT.")
    task = board.add_task("admin", "Fix the NaN")
    assert board.get_task(task)["version"] == "v1"  # every task and post says it
    assert board.get_post(board.post("admin", "guidance", "Look at the loss"))["version"] == "v1"
    assert any(row["version"] == "v1" for row in daemon.optimizer.overview()["results"])  # how it does, on the page
    # A version the masters make active later reaches the new subforums alone: one that runs keeps its own.
    daemon.library.activate("config")
    again = join(daemon, config, runner.token, repository(tmp_path / "c"), goal="Find the leak", prompts=True)
    assert (
        daemon.board.scope(again).get("prompts") == "config" and not (daemon.forums / again / "prompts.yaml").exists()
    )
    assert daemon.config_of(daemon.forums / taught).prompts.version == "v1"


def test_a_prompts_file_stands_for_the_prompts_of_the_config_it_names(config_file, tmp_path):
    path = config_file(
        roles={"worker": {"prompt": "You work."}}, crew={"models": ["claude"]},
        specialists={"tester": {"description": "Tests things.", "like": "worker"}},
    )  # fmt: skip
    prompts = tmp_path / "prompts.yaml"
    taught = {"roles/worker.md": "You work well.\n", "specialists/tester.md": "Tests well.\n"}
    prompts.write_text(yaml.safe_dump({"version": "v3", "files": taught}))
    found = load_config(path, {"prompts": prompts})
    assert (found.prompts.version, found.roles["worker"].prompt) == ("v3", "You work well.")
    assert found.specialists["tester"].prompt == "Tests well."
    assert load_config(path).roles["worker"].prompt == "You work." and load_config(path).prompts.version == "config"
    prompts.write_text(yaml.safe_dump({"files": {}}))
    with pytest.raises(ValueError, match="names its version"):
        load_config(path, {"prompts": prompts})


def test_each_version_is_measured_on_live_work_by_its_own_tasks(tmp_path):
    board = Board(tmp_path / "board.db")

    def task(forum, version, status, usd, attempts=1, accepted=True, challenged=False, audit="", person=""):
        scoped = board.scope(forum)
        scoped.set("prompts", version)
        number = scoped.add_task("admin", f"Task of {version}")
        scoped.update_task(number, status=status, usd=usd, attempts=attempts)
        if accepted:
            post = scoped.post("worker-1", "conclusion", "Done", task=number)
            scoped.update_post(post, verdict="accepted")
            if challenged:
                scoped.post("inspector-1", "review", "No test", reply_to=post, review="challenge")
            if audit:
                found = scoped.add_audit(post, number, "sampled")
                board.update_audit(found, status="done", verdict=audit, person=person)

    task("a", "config", "done", 1.0)  # accepted at the first attempt
    task("a", "config", "failed", 3.0, accepted=False)  # all of it wasted
    task("a", "v1", "done", 2.0, attempts=2, audit="wrong")  # a retry, and a false accept
    task("b", "v1", "done", 1.0, challenged=True, audit="correct", person="partly")  # a person's word counts
    task("bench-x", "v1", "failed", 9.0, accepted=False)  # the benchmark's: not live work
    found = {row["version"]: row for row in board.version_results()}
    assert set(found) == {"config", "v1"}
    config, version = found["config"], found["v1"]
    assert (config["tasks"], config["decided"], config["accepted"], config["first_pass"]) == (2, 2, 1, 1)
    assert (config["first_pass_rate"], config["waste_share"], config["usd_per_accepted"]) == (0.5, 0.75, 4.0)
    assert config["false_accept_rate"] is None  # none audited
    assert (version["first_pass"], version["audited"], version["false_accepts"]) == (0, 2, 2)
    assert (version["first_pass_rate"], version["waste_share"], version["false_accept_rate"]) == (0.0, 0.0, 1.0)
    assert version["usd_per_accepted"] == 1.5
    board.close()


def test_the_new_subforum_form_offers_the_optimized_prompts_and_the_page_shows_each_version():
    page = FRONT.read_text()
    form = page[
        page.index("async function viewNew(") : page.index("// The GPU pcs, as the runners' last probe saw them")
    ]
    assert 'name="prompts"' in form and 'prompts: field("prompts").checked' in form
    assert 'options.prompts === "config" ? " disabled" : ""' in form  # none active: nothing to tick
    assert "${resultsCard(data.results || [])}" in page and "function resultsCard(" in page
