import time

import pytest

from f9_swarm.config import load_config
from f9_swarm.swarm import crew as crew_module
from f9_swarm.swarm import executor as executor_module
from f9_swarm.swarm import lifecycle
from f9_swarm.swarm.admin import AdminDesk
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.hub import Hub, route
from f9_swarm.swarm.powers import Actor, Forbidden

ROLES = {"worker": {"mode": "read"}, "scribe": {"kinds": ["summary"], "mode": "none"}}
CREW = {"admin": {"models": ["claude"]}, "models": ["local", "claude"]}
ADMIN = Actor("admin", "admin")
WORKER = Actor("worker-1", "member")


class FakeProcess:
    """Stand-in for the process of a task."""

    def __init__(self, command, **kwargs):
        self.code = None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    def wait(self, timeout=None):
        return self.code


@pytest.fixture
def hub(config_file, tmp_path, monkeypatch):
    """Return a hub, not serving, with two workers and a scribe, and a conclusion accepted and one rejected."""
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    path = config_file(roles=ROLES, crew=CREW, swarm={"dir": str(tmp_path / "swarms"), "checkpoint_posts": 6})
    config = load_config(path)
    directory = lifecycle.create(config.swarm, "Find the NaN", tmp_path, 5.0, 10.0)
    hub = Hub(config, directory, path)
    hub.board.set("status", "running")
    hub.set_goal(ADMIN, "Find the NaN")
    hub.crew.hire("admin", "worker", "m", count=2)
    hub.crew.hire("admin", "scribe", "claude")
    good = hub.post(WORKER, {"type": "conclusion", "title": "Clamp p in the focal loss", "body": "log(0) at epoch 3."})
    bad = hub.post(WORKER, {"type": "conclusion", "title": "Blame the scheduler", "body": "A guess."})
    hub.decide(ADMIN, {"posts": [good], "verdict": "accepted", "reason": "The 10-epoch run stays finite"})
    hub.decide(ADMIN, {"posts": [bad], "verdict": "rejected", "reason": "No evidence"})
    hub.good, hub.bad = good, bad
    yield hub
    hub.board.close()


def finish(hub, kind, body):
    """Have the scribe start and report its task of `kind` with `body`; return the post of the report."""
    hub.crew.schedule()
    task = next(entry for entry in hub.board.tasks("working") if entry["kind"] == kind)
    data = {"task": task["id"], "outcome": "done", "title": "x", "body": body}
    return hub.crew.report(Actor(task["assignee"], "member"), data, hub.post)["post"]


def test_the_scribe_drafts_the_final_report_and_the_admin_signs_it_off(hub):
    task = hub.crew.draft("report", "Name the branches")
    assert hub.crew.draft("report") == task  # one at a time
    detail = hub.board.get_task(task)["detail"]
    assert "The Admin asks: Name the branches" in detail
    assert f"- #{hub.good} Clamp p in the focal loss (worker-1): log(0) at epoch 3." in detail
    assert f"- #{hub.bad} Blame the scheduler" in detail.split("Rejected conclusions:")[1]
    assert hub.crew.budget("scribe-1", "report")["tokens"] == 4 * hub.crew.budget("scribe-1")["tokens"]
    body = "The swarm found the NaN: " + "x" * 3000  # a report may be longer than a post
    report = finish(hub, "report", body)
    assert (hub.board.get_post(report)["type"], hub.board.get_post(report)["body"]) == ("report", body)
    item = hub.board.inbox("admin")[0]
    assert (item["kind"], item["post"], item["stakes"]) == ("report", report, 3)
    desk = AdminDesk(hub.config, hub.board, hub.directory, hub.crew)
    assert desk.model([item]).name == "claude"  # its last model
    assert desk.due([item])  # at once: the swarm only idles until it is signed off
    with pytest.raises(Forbidden, match="may not sign off"):
        hub.sign_off(WORKER, report, "Mine")
    with pytest.raises(BoardError, match="is no final report"):
        hub.sign_off(ADMIN, hub.good, "Wrong post")
    hub.sign_off(ADMIN, report, "It says what the swarm established")
    written = (hub.config.state_dir / "swarms" / f"{hub.swarm}-report.md").read_text()
    assert written.startswith("# Find the NaN\n") and body in written
    assert "Signed off by the Admin: It says what the swarm established\n\n## What it cost" in written
    assert hub.board.inbox("admin") == []


def test_without_a_signed_report_a_stopped_swarm_leaves_its_accepted_conclusions(hub):
    text = hub.report()
    assert "No report was signed off." in text
    assert f"- #{hub.good} Clamp p in the focal loss (worker-1)" in text and "scheduler" not in text


def test_a_digest_opens_with_where_the_swarm_stands_as_the_hub_keeps_it(hub):
    question = hub.post(WORKER, {"type": "question", "title": "Which loss term underflows?"})
    waiting = hub.post(Actor("worker-2", "member"), {"type": "conclusion", "title": "The scale overflows"})
    task = hub.add_task(ADMIN, {"title": "Check the focal loss clamp", "role": "worker"})
    hub.add_task(ADMIN, {"title": "Check the scheduler", "role": "worker", "after": [task]})
    hub.crew.schedule()
    agent = hub.board.get_task(task)["assignee"]
    digest = hub.crew.digest(Actor(agent, "member"), task)
    ledger = digest.split("Where the swarm stands, kept by the hub:\n")[1].split("\n\n")[0]
    assert ledger == (
        f"Established, accepted (1):\n- #{hub.good} Clamp p in the focal loss (worker-1)\n"
        f"Waiting for a review or a decision (1):\n- #{waiting} The scale overflows (worker-2, in review)\n"
        f"Under way (1):\n- {agent}: task t{task} Check the focal loss clamp\n"
        "Waiting to start (0 ready, 1 after other tasks):\n"
        f"Blocked or asked, with no answer yet (1):\n- #{question} [question] Which loss term underflows? (worker-1)"
    )
    assert digest.startswith(
        "Goal of the swarm: Find the NaN\n\nWhere the swarm stands"
    )  # first, before the task's own
    assert f"Rejected by the Admin; do not repeat it:\n- #{hub.bad} Blame the scheduler" in digest
    hub.post(Actor("worker-2", "member"), {"type": "finding", "title": "The focal term", "reply_to": question})
    assert "Blocked or asked, with no answer yet (0):" in hub.crew.ledger()  # answered
    assert route(hub, Actor(agent, "member"), "GET", "/api/ledger", {}, {})["text"] == hub.crew.ledger()


def test_an_agent_reads_a_closed_thread_through_its_summary(hub):
    reply = hub.post(Actor("worker-2", "member"), {"type": "finding", "title": "Seen at epoch 3", "reply_to": hub.good})
    hub.board.update_post(hub.good, summary="The clamp holds; accepted.")
    hub.board.add_actor("reader", "member", role="worker")
    found = route(hub, Actor("reader", "member"), "GET", f"/api/read/{reply}", {}, {})
    assert found["closed"] and found["summary"] == "The clamp holds; accepted."
    assert [post["type"] for post in found["posts"]] == ["conclusion", "decision", "finding"]
    question = hub.post(WORKER, {"type": "question", "title": "Open"})
    assert route(hub, Actor("reader", "member"), "GET", f"/api/read/{question}", {}, {})["closed"] is False


def test_a_checkpoint_comes_after_enough_posts_and_starts_a_new_epoch(hub):
    hub.check_checkpoint()
    assert not hub.crew.in_flight("checkpoint")
    for number in range(6):
        hub.post(WORKER, {"type": "finding", "title": f"Finding {number}"})
    hub.check_checkpoint()
    hub.check_checkpoint()
    assert len(hub.crew.in_flight("checkpoint")) == 1
    quiet = hub.post(WORKER, {"type": "question", "title": "An old open question"})
    checkpoint = finish(hub, "checkpoint", "Established: #3. Open: which term. Plan: bisect.")
    assert hub.board.inbox("admin")[-1]["kind"] == "checkpoint"
    time.sleep(0.01)
    hub.approve_checkpoint(ADMIN, checkpoint, "It states what is established")
    assert (hub.board.get("epoch"), hub.board.get("checkpoint_post")) == ("1", str(checkpoint))
    assert hub.board.closed(quiet)  # quiet since the checkpoint
    task = hub.add_task(ADMIN, {"title": "Bisect the loss terms", "role": "worker"})
    hub.crew.schedule()
    agent = hub.board.get_task(task)["assignee"]
    digest = hub.crew.digest(Actor(agent, "member"), task)
    assert f"The checkpoint #{checkpoint} the swarm continues from:\nEstablished: #3." in digest


def test_a_subforum_has_a_lead_whose_team_works_on_its_sub_goal_and_rolls_it_up(config_file, tmp_path, monkeypatch):
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    monkeypatch.setattr(crew_module, "PLAN_GRACE", 1e9)  # the roll-up follows the work alone
    roles = {**ROLES, "lead": {"kinds": ["lead"], "rank": "lead"}}
    path = config_file(roles=roles, crew=CREW, swarm={"dir": str(tmp_path / "swarms")})
    config = load_config(path)
    hub = Hub(config, lifecycle.create(config.swarm, "Find the NaN", tmp_path, 5.0, 10.0), path)
    hub.board.set("status", "running")
    hub.crew.hire("admin", "worker", "m")
    hub.crew.hire("admin", "worker", "claude")
    hub.crew.hire("admin", "lead", "claude")
    lead = Actor("lead-1", "lead")
    planning = hub.open_subforum(ADMIN, "loss", "Find which term of the loss underflows")
    with pytest.raises(BoardError, match="new name"):
        hub.open_subforum(ADMIN, "loss", "Again")
    with pytest.raises(BoardError, match="No planner of the crew is free"):
        hub.open_subforum(ADMIN, "data", "Check the loader")
    forum = hub.crew.subforums()["loss"]
    assert (forum["lead"], forum["state"], hub.board.get_post(forum["post"])["subforum"]) == ("lead-1", "open", "loss")
    hub.crew.schedule()
    assert hub.board.get_task(planning)["status"] == "working"
    work = hub.add_task(lead, {"title": "Bisect the loss terms", "role": "worker", "subforum": "loss"})
    hub.crew.report(lead, {"task": planning, "outcome": "done", "body": f"Created #{work}."}, hub.post)
    hub.crew.schedule()
    assert hub.board.get_task(work)["status"] == "working"  # a worker of any model, the lead's family too
    worker = Actor(hub.board.get_task(work)["assignee"], "member")
    found = {"task": work, "outcome": "done", "title": "The focal term underflows", "body": "log(0) at epoch 3."}
    conclusion = hub.crew.report(worker, found, hub.post)["post"]
    assert hub.board.get_post(conclusion)["subforum"] == "loss"
    # Decided as it comes, not held for the roll-up: with no reviewer in the crew, by the Admin.
    assert [(item["kind"], item["post"]) for item in hub.board.inbox("admin")] == [("conclusion", conclusion)]
    hub.decide(ADMIN, {"posts": [conclusion], "verdict": "accepted", "reason": "log(0) shows it"})
    hub.crew.check_subforums()
    rollup = next(task for task in hub.board.tasks() if task["kind"] == "rollup")
    assert (rollup["assignee"], rollup["subforum"]) == ("lead-1", "loss")
    assert f"- #{conclusion} The focal term underflows ({worker.name}, accepted)" in rollup["detail"]
    hub.crew.schedule()
    data = {
        "task": rollup["id"],
        "outcome": "done",
        "title": "The focal loss term underflows at epoch 3",
        "body": "See refs.",
        "refs": [conclusion],
    }
    rolled = hub.crew.report(lead, data, hub.post)["post"]
    assert [(item["kind"], item["post"]) for item in hub.board.inbox("admin")] == [("conclusion", rolled)]
    hub.decide(ADMIN, {"posts": [rolled], "verdict": "accepted", "reason": "The team showed it"})
    assert hub.crew.subforums()["loss"]["state"] == "closed"
    # Its task done and accepted, the lead built on it, and the accepted roll-up.
    assert hub.board.actor(worker.name)["score"] == 7
    assert hub.board.actor("lead-1")["score"] == 5  # its task led to an accepted conclusion; its roll-up done, accepted
    hub.board.close()


def test_the_dashboard_measures_progress_per_cost_and_waste(hub):
    task = hub.add_task(ADMIN, {"title": "Crashes", "role": "worker"})
    hub.board.update_task(task, status="failed")
    hub.board.record_usage(
        "worker-1", "claude", "claude", input_tokens=900, output_tokens=100, usd=0.2, role="worker", task=task
    )
    hub.board.record_usage("admin", "claude", "admin", usd=0.1, role="admin")
    measures = hub.board.dashboard()
    assert (measures["accepted"], measures["rejected"], measures["usd_per_accepted"]) == (1, 1, 0.3)
    assert measures["waste"] == {"usd": 0.2, "tokens": 1000}
    assert [(row["role"], row["tasks"]) for row in measures["by_role"]] == [("worker", 1), ("admin", 0)]
    assert measures["by_task"][0]["title"] == "Crashes"
    text = hub.report()
    assert "1 conclusions accepted and 1 rejected; $0.3 and 0 GPU-hours per accepted conclusion." in text
    assert "| worker | claude | 0.2000 | 1000 | 1 |" in text
    assert "\n\nPlanning: 0 planning tasks, 0 of which created no task; 0 tasks created in them; " in text
    assert "; 1 tasks created by the Admin and 0 by the planners; 0 tasks started on a failed input.\n" in text
