import json
import subprocess
from types import SimpleNamespace

import pytest

from f9_swarm.config import load_config
from f9_swarm.swarm import crew as crew_module
from f9_swarm.swarm import lifecycle
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.hub import Hub, _route
from f9_swarm.swarm.powers import Actor, Forbidden
from f9_swarm.swarm.records import Records, config_key

ROLES = {
    "worker": {"mode": "read", "task_tokens": 1000, "task_minutes": 10},
    "reviewer": {"kind": "review", "mode": "read"},
    "dispatcher": {"kind": "dispatch", "rank": "staff"},
    "moderator": {"kind": "moderate", "rank": "staff", "mode": "none"},
}
ADMIN = Actor("admin", "admin")


class FakeProcess:
    """Stand-in for the process of a task."""

    def __init__(self, command, **kwargs):
        self.code = None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    def kill(self):
        self.code = -9

    def wait(self, timeout=None):
        return self.code


@pytest.fixture
def hub(config_file, tmp_path, monkeypatch):
    """Return a hub, not serving, with two workers, a reviewer, a dispatcher and a moderator."""
    fake = SimpleNamespace(Popen=FakeProcess, TimeoutExpired=subprocess.TimeoutExpired, DEVNULL=subprocess.DEVNULL)
    monkeypatch.setattr(crew_module, "subprocess", fake)
    path = config_file(roles=ROLES, swarm={"dir": str(tmp_path / "swarms")})
    config = load_config(path)
    directory = lifecycle.create(config.swarm, "Find the NaN", tmp_path, 5.0, 10.0)
    hub = Hub(config, directory, path)
    hub.board.set("status", "running")
    hub.set_goal(ADMIN, "Find the NaN")
    # The dispatcher on Claude takes no slot from the reviewer.
    for role, model, count in (
        ("worker", "m", 2),
        ("reviewer", "small", 1),
        ("dispatcher", "claude", 1),
        ("moderator", "small", 1),
    ):
        hub.crew.hire("admin", role, model, count=count)
    yield hub
    hub.board.close()


def score(hub, name):
    return hub.board.actor(name)["score"]


def concluded(hub, by="dispatcher-1"):
    """Have worker-1 do a task created by `by`, conclude it, and the reviewer endorse it; return the conclusion."""
    task = hub.add_task(Actor(by, "staff"), {"title": "Find where the loss becomes NaN", "role": "worker"})
    hub.crew.schedule()
    worker = hub.board.get_task(task)["assignee"]
    data = {"task": task, "outcome": "done", "title": "Clamp p", "body": "log(0) at epoch 3."}
    conclusion = hub.crew.report(Actor(worker, "member"), data, hub.post)["post"]
    hub.crew.schedule()
    review = next(entry["id"] for entry in hub.board.tasks("working") if entry["post"] == conclusion)
    endorsement = {"task": review, "outcome": "endorse", "title": "It holds", "body": "Reran it."}
    hub.crew.report(Actor("reviewer-1", "member"), endorsement, hub.post)
    return conclusion, worker


def test_outcomes_move_the_scores_of_the_author_its_reviewer_and_its_dispatcher(hub):
    conclusion, worker = concluded(hub)
    assert score(hub, worker) == 1  # the task is done
    hub.decide(ADMIN, {"posts": [conclusion], "verdict": "accepted", "reason": "Verified"})
    assert (score(hub, worker), score(hub, "reviewer-1"), score(hub, "dispatcher-1")) == (4, 1, 1)
    rejected, other = concluded(hub)
    assert other != worker  # the agent never busy goes first
    hub.decide(ADMIN, {"posts": [rejected], "verdict": "rejected", "reason": "No run backs it"})
    assert score(hub, other) == -2
    assert (score(hub, "reviewer-1"), score(hub, "dispatcher-1")) == (-1, 0)  # an endorsement of a wrong claim costs
    kinds = [event["kind"] for event in hub.board.events("reviewer-1")]
    assert kinds[:2] == ["review_wrong", "review_right"]
    record = hub.records.config(config_key(hub.crew.spec_of(worker), "m"))
    assert (record["tasks"], record["done"], record["accepted"], record["rejected"]) == (2, 2, 1, 1)


def test_building_on_a_finding_counts_once_per_agent(hub):
    finding = hub.post(Actor("worker-1", "member"), {"type": "finding", "title": "log(0) in the loss"})
    for _ in range(2):
        hub.post(Actor("worker-2", "member"), {"type": "finding", "title": "So clamp p", "refs": [finding]})
    hub.post(Actor("worker-1", "member"), {"type": "finding", "title": "Mine again", "refs": [finding]})
    assert score(hub, "worker-1") == 1


def test_noise_and_mutes_cost_and_the_levels_set_budgets_and_order(hub):
    noise = hub.post(Actor("worker-1", "member"), {"type": "finding", "title": "Still running"})
    hub.moderate_post(Actor("moderator-1", "staff"), noise, "reject", "A progress note")
    hub.mute(Actor("moderator-1", "staff"), "worker-1", 5, "Loops")
    assert score(hub, "worker-1") == -3
    standing = hub.reputation.standing("worker-1")
    assert (standing["level"], standing["factor"]) == ("reduced", 0.5)
    assert hub.crew.budget("worker-1") == {"tokens": 500, "minutes": 5.0}
    hub.board.reward("record", "hub", "worker-2", "Starts high.", 6.0)
    assert hub.crew.budget("worker-2") == {"tokens": 1500, "minutes": 15.0}
    hub.board.set_status("worker-1", "active", until=None)
    hub.board.reward("record", "hub", "worker-1", "Back.", 3.0)
    assert hub.crew.pick("worker", None, set()) == ("worker-2", "m")  # the trusted one first


def test_the_thresholds_put_an_agent_on_probation_mute_it_and_ask_whether_to_retire_it(hub):
    for number in range(2):
        hub.reputation.apply("reject", "admin", "worker-1", f"Wrong {number}")
    assert hub.board.actor("worker-1")["status"] == "probation"  # -6
    held = hub.post(Actor("worker-1", "member"), {"type": "finding", "title": "Held"})
    assert hub.board.get_post(held)["state"] == "pending"
    hub.reputation.apply("mute", "moderator-1", "worker-1", "Loops")
    assert hub.board.actor("worker-1")["status"] == "muted"  # -8
    hub.reputation.apply("reject", "admin", "worker-1", "Wrong again")
    items = hub.board.inbox()
    assert [(item["tier"], item["kind"], item["agent"]) for item in items] == [("admin", "retire", "worker-1")]
    hub.reputation.apply("loop", "hub", "worker-1", "Again")
    assert len(hub.board.inbox()) == 1  # one review at a time
    hub.board.set_status("worker-1", "probation")
    hub.board.reward("record", "hub", "worker-1", "Appeal granted.", 20.0)
    hub.reputation.enforce("worker-1")
    assert hub.board.actor("worker-1")["status"] == "active"


def test_an_agent_appeals_a_penalty_once_to_the_admin_who_may_overturn_it(hub):
    hub.reputation.apply("reject", "admin", "worker-1", "Wrong")
    [event] = [event for event in hub.board.events("worker-1") if event["kind"] == "reject"]
    worker = Actor("worker-1", "member")
    with pytest.raises(BoardError, match="is no penalty of worker-2"):
        hub.appeal(Actor("worker-2", "member"), event["id"], "Not mine")
    item = hub.appeal(worker, event["id"], "The run shows it")
    [found] = hub.board.inbox("admin")
    assert (found["id"], found["kind"], found["agent"], found["event"]) == (item, "appeal", "worker-1", event["id"])
    with pytest.raises(BoardError, match="appealed already"):
        hub.appeal(worker, event["id"], "Again")
    with pytest.raises(Forbidden):
        _route(hub, Actor("moderator-1", "staff"), "POST", "/api/overturn", {}, {"event": event["id"]})
    _route(hub, ADMIN, "POST", "/api/overturn", {}, {"event": event["id"], "reason": "The run shows it"})
    assert score(hub, "worker-1") == 0  # its points back


def test_records_last_across_sessions_and_give_a_starting_score(hub, tmp_path):
    spec = hub.crew.spec_of("worker-1")
    key = config_key(spec, "m")
    for _ in range(5):
        hub.records.count(key, "accepted")
    again = Records(hub.records.path)
    assert again.config(key)["accepted"] == 5 and again.start_score(key) == 2.0
    hub.reputation.records = again
    assert hub.crew.hire("admin", "worker", "m") == ["worker-3"]
    assert score(hub, "worker-3") == 2.0  # its configuration earned it
    assert json.loads(hub.records.path.read_text())["configs"][key]["accepted"] == 5


def test_a_dead_task_counts_as_a_failure_once_it_fails_for_good(hub):
    task = hub.add_task(ADMIN, {"title": "Crashes", "role": "worker"})
    for _ in range(2):
        hub.crew.schedule()
        agent = hub.board.get_task(task)["assignee"]
        hub.crew._processes[task].code = 1
        hub.crew.check()
    assert hub.board.get_task(task)["status"] == "failed"
    assert score(hub, agent) == -1
