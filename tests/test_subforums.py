import subprocess
from types import SimpleNamespace

import pytest
from test_long_runs import CREW, ROLES, FakeProcess

from f9_swarm.config import load_config
from f9_swarm.swarm import crew as crew_module
from f9_swarm.swarm import lifecycle
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.hub import Hub
from f9_swarm.swarm.powers import Actor

ADMIN = Actor("admin", "admin")
RUNNING = ("open", "assigned", "working")
LEAD = Actor("lead-1", "lead")


@pytest.fixture
def forum(config_file, tmp_path, monkeypatch):
    """Return a hub with two workers and a lead, and subforum "loss" open, its lead's planning task working."""
    fake = SimpleNamespace(Popen=FakeProcess, TimeoutExpired=subprocess.TimeoutExpired, DEVNULL=subprocess.DEVNULL)
    monkeypatch.setattr(crew_module, "subprocess", fake)
    roles = {**ROLES, "lead": {"kind": "lead", "rank": "lead"}}
    path = config_file(roles=roles, crew=CREW, swarm={"dir": str(tmp_path / "swarms")})
    config = load_config(path)
    hub = Hub(config, lifecycle.create(config.swarm, "Find the NaN", tmp_path, 5.0, 10.0), path)
    hub.board.set("status", "running")
    hub.crew.hire("admin", "worker", "m", count=2)
    hub.crew.hire("admin", "lead", "claude")
    hub.open_subforum(ADMIN, "loss", "Find which term of the loss underflows")
    hub.crew.schedule()
    yield hub
    hub.board.close()


def lead_tasks(hub):
    return [task for task in hub.board.tasks() if task["kind"] == "lead"]


def rollups(hub):
    """Return the roll-up tasks in progress."""
    return [task for task in hub.board.tasks() if task["kind"] == "rollup" and task["status"] in RUNNING]


def finish_planning(hub):
    """Have the lead report its planning task."""
    planning = next(task for task in lead_tasks(hub) if task["status"] in ("assigned", "working", "open"))
    hub.crew.schedule()
    hub.crew.report(LEAD, {"task": planning["id"], "outcome": "done", "body": "Planned."}, hub.post)


def conclude(hub, title):
    """Have a worker do a new task of the subforum and conclude it; return the conclusion."""
    task = hub.add_task(ADMIN, {"title": title, "role": "worker", "subforum": "loss"})
    hub.crew.schedule()
    worker = Actor(hub.board.get_task(task)["assignee"], "member")
    done = {"task": task, "outcome": "done", "title": title, "body": "Checked."}
    return hub.crew.report(worker, done, hub.post)["post"]


def roll_up(hub, verdict, reason):
    """Have the lead roll the team's work up, and the Admin decide it; return the roll-up."""
    hub.crew.check_subforums()
    [rollup] = rollups(hub)
    hub.crew.schedule()
    data = {"task": rollup["id"], "outcome": "done", "title": "The focal term underflows", "body": "See refs."}
    post = hub.crew.report(LEAD, data, hub.post)["post"]
    hub.decide(ADMIN, {"posts": [post], "verdict": verdict, "reason": reason})
    return rollup


def test_the_admin_files_tasks_under_an_open_subforum(forum):
    task = forum.add_task(ADMIN, {"title": "Bisect the loss terms", "role": "worker", "subforum": "loss"})
    assert forum.board.get_task(task)["subforum"] == "loss"
    with pytest.raises(BoardError, match="There is no subforum data"):
        forum.add_task(ADMIN, {"title": "Check the loader", "subforum": "data"})


def test_a_subforum_whose_lead_plans_nothing_is_planned_again_then_comes_to_the_admin(forum):
    finish_planning(forum)  # it created no task
    forum.crew.check_subforums()
    again = lead_tasks(forum)[-1]
    assert (again["title"], again["assignee"], again["subforum"]) == ("Plan subforum loss", "lead-1", "loss")
    assert "no work in progress, and nothing new to roll up" in again["detail"]
    forum.crew.check_subforums()
    assert len(lead_tasks(forum)) == 2  # one plan at a time
    finish_planning(forum)
    forum.crew.check_subforums()
    [item] = [item for item in forum.board.inbox("admin") if item["kind"] == "subforum"]
    assert "Subforum loss has no work and nothing to roll up" in item["subject"]
    forum.crew.check_subforums()
    assert len([item for item in forum.board.inbox("admin") if item["kind"] == "subforum"]) == 1


def test_a_rejected_roll_up_opens_the_subforum_for_new_work_only(forum):
    finish_planning(forum)
    first = conclude(forum, "The focal term underflows")
    roll_up(forum, "rejected", "No run shows it")
    assert forum.crew.subforums()["loss"]["state"] == "open"
    replan = lead_tasks(forum)[-1]
    assert "rejected your roll-up" in replan["detail"] and "No run shows it" in replan["detail"]
    finish_planning(forum)
    forum.crew.check_subforums()
    assert rollups(forum) == []  # nothing new to roll up
    second = conclude(forum, "A 10-epoch run shows log(0)")  # new work: a new roll-up, of both
    forum.crew.check_subforums()
    [rollup] = rollups(forum)
    assert f"#{first} " in rollup["detail"] and f"#{second} " in rollup["detail"]


def test_a_failed_roll_up_opens_the_subforum_and_its_lead_plans_again(forum):
    finish_planning(forum)
    conclude(forum, "The focal term underflows")
    forum.crew.check_subforums()
    rollup = next(task for task in forum.board.tasks() if task["kind"] == "rollup")
    forum.crew.cancel(rollup["id"], "admin", "The lead is off the goal")
    forum.crew.check_subforums()
    assert forum.crew.subforums()["loss"]["state"] == "open"
    assert f"Your roll-up, task #{rollup['id']}, cancelled." in lead_tasks(forum)[-1]["detail"]
    finish_planning(forum)
    forum.crew.check_subforums()
    assert rollups(forum) == []  # nothing new since the cancelled one
