import pytest

from f9_swarm.config import load_config
from f9_swarm.swarm import executor as executor_module
from f9_swarm.swarm import lifecycle
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.hub import Hub, NotFound, route
from f9_swarm.swarm.powers import Actor, Forbidden

ROLES = {
    "worker": {"mode": "read", "task_tokens": 1000, "task_minutes": 10},
    "reviewer": {"kinds": ["review"], "mode": "read"},
    "dispatcher": {"kinds": ["dispatch"], "rank": "staff"},
    "moderator": {"kinds": ["moderate"], "rank": "staff", "mode": "none"},
    "deputy": {"kinds": ["decide"], "rank": "staff", "mode": "read"},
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
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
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
    assert not (hub.config.state_dir / "records.json").exists()  # nothing lasts beyond the session


def test_building_on_a_finding_counts_once_per_agent(hub):
    finding = hub.post(Actor("worker-1", "member"), {"type": "finding", "title": "log(0) in the loss"})
    for _ in range(2):
        hub.post(Actor("worker-2", "member"), {"type": "finding", "title": "So clamp p", "refs": [finding]})
    hub.post(Actor("worker-1", "member"), {"type": "finding", "title": "Mine again", "refs": [finding]})
    assert score(hub, "worker-1") == 1


def test_scores_inform_and_change_nothing_for_the_agents(hub):
    noise = hub.post(Actor("worker-1", "member"), {"type": "finding", "title": "Still running"})
    hub.moderate_post(Actor("moderator-1", "staff"), noise, "reject", "A progress note")
    hub.mute(Actor("moderator-1", "staff"), "worker-1", 5, "Loops")
    assert score(hub, "worker-1") == -3
    hub.board.reward("accept", "admin", "worker-2", "Good work.", 12.0)
    for name in ("worker-1", "worker-2"):
        assert hub.crew.budget(name) == {"tokens": 1000, "minutes": 10.0}  # the role's, whatever the score
    hub.board.set_status("worker-1", "active", until=None)
    assert hub.crew.pick("worker", None, set(), "work") == ("worker-1", "m")  # in the order of the crew, not by score
    found = hub.post(Actor("worker-2", "member"), {"type": "finding", "title": "log(0) at epoch 3"})
    hub.vote(Actor("worker-1", "member"), found, "up")
    assert score(hub, "worker-2") == 13  # a vote is a whole point
    assert hub.crew.hire("admin", "worker", "m") == ["worker-3"]
    assert score(hub, "worker-3") == 0  # every agent starts from nothing


def test_a_score_that_falls_low_goes_to_the_moderator_who_takes_it_on(hub):
    for number in range(2):
        hub.reputation.apply("reject", "admin", "worker-1", f"Wrong {number}")  # -6
    assert hub.board.actor("worker-1")["status"] == "active"  # no probation, no mute
    shown = hub.post(Actor("worker-1", "member"), {"type": "finding", "title": "Shown"})
    assert hub.board.get_post(shown)["state"] == "visible"
    assert hub.board.inbox() == []  # nothing for the Admin by itself
    [task] = [task for task in hub.board.tasks() if task["kind"] == "moderate"]
    assert (task["title"], task["role"]) == ("Look into worker-1: its score fell to -6", "moderator")
    assert task["detail"].startswith(
        "Agent worker-1's score fell to -6. Its latest points:\n- reject (-3) by admin: Wrong 1"
    )
    assert "the leaderboard tool shows every agent's score" in task["detail"]
    assert task["detail"].endswith("such as retiring the agent, message admin with what you saw and what you propose.")
    hub.reputation.apply("loop", "hub", "worker-1", "Again")  # -7: the same step
    hub.reputation.apply("reject", "admin", "worker-1", "Wrong 2")  # -10: the next step, but one task at a time
    assert len([task for task in hub.board.tasks() if task["kind"] == "moderate"]) == 1
    hub.crew.cancel(task["id"], "hub", "Handled.")
    hub.crew.hire("admin", "deputy", "m")
    hub.reputation.apply("loop", "hub", "worker-1", "Again")  # -11: still the step of -10, flagged already
    assert len([task for task in hub.board.tasks() if task["kind"] == "moderate"]) == 1
    hub.board.reward("accept", "admin", "worker-1", "Better.", 12.0)  # +1: above the line again
    hub.reputation.watch("worker-1")
    hub.reputation.apply("reject", "admin", "worker-1", "Wrong 3")  # -2
    hub.reputation.apply("reject", "admin", "worker-1", "Wrong 4")  # -5: flagged again
    flagged = [task for task in hub.board.tasks() if task["kind"] == "moderate" and task["status"] == "open"]
    assert [task["title"] for task in flagged] == ["Look into worker-1: its score fell to -5"]
    assert flagged[0]["detail"].endswith(
        "message deputy-1, the deputy, with what you saw and what you propose; it takes the case to the Admin when "
        "it needs the Admin."
    )


def test_a_deputy_that_moderates_takes_its_cases_to_the_admin_and_never_its_own(config_file, tmp_path, monkeypatch):
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    roles = {name: role for name, role in ROLES.items() if name != "moderator"}
    roles["deputy"] = {"kinds": ["decide", "moderate"], "rank": "staff", "mode": "read"}
    path = config_file(roles=roles, swarm={"dir": str(tmp_path / "swarms")})
    config = load_config(path)
    hub = Hub(config, lifecycle.create(config.swarm, "Find the NaN", tmp_path, 5.0, 10.0), path)
    try:
        hub.board.set("status", "running")
        hub.set_goal(ADMIN, "Find the NaN")
        hub.crew.hire("admin", "worker", "m")
        hub.crew.hire("admin", "deputy", "small")
        hub.crew.flag_score("worker-1", -6.0)
        [task] = [task for task in hub.board.tasks() if task["kind"] == "moderate"]
        assert task["role"] == "deputy"
        assert task["detail"].endswith(
            "such as retiring the agent, message admin with what you saw and what you propose."
        )
        hub.crew.flag_score("deputy-1", -6.0)  # the only deputy: nobody looks into it, as in a crew without one
        assert len([task for task in hub.board.tasks() if task["kind"] == "moderate"]) == 1
        hub.crew.hire("admin", "deputy", "small")
        hub.crew.flag_score("deputy-1", -6.0)
        [own] = [task for task in hub.board.tasks() if task["title"].startswith("Look into deputy-1:")]
        assert hub.crew.excluded(own) == {"deputy-1"}  # deputy-2 takes it
    finally:
        hub.board.close()


def test_the_admin_overturns_a_penalty_and_agents_appeal_no_more(hub):
    hub.reputation.apply("reject", "admin", "worker-1", "Wrong")
    [event] = [event for event in hub.board.events("worker-1") if event["kind"] == "reject"]
    with pytest.raises(Forbidden):
        route(hub, Actor("moderator-1", "staff"), "POST", "/api/overturn", {}, {"event": event["id"]})
    route(hub, ADMIN, "POST", "/api/overturn", {}, {"event": event["id"], "reason": "The run shows it"})
    assert score(hub, "worker-1") == 0  # its points back
    with pytest.raises(BoardError, match="was overturned already"):
        route(hub, ADMIN, "POST", "/api/overturn", {}, {"event": event["id"], "reason": "Again"})
    with pytest.raises(NotFound, match="No POST /api/appeal"):
        route(hub, Actor("worker-1", "member"), "POST", "/api/appeal", {}, {"event": event["id"], "reason": "x"})


def test_a_dead_task_counts_as_a_failure_once_it_fails_for_good(hub):
    task = hub.add_task(ADMIN, {"title": "Crashes", "role": "worker"})
    for _ in range(2):
        hub.crew.schedule()
        agent = hub.board.get_task(task)["assignee"]
        hub.crew.executor._processes[f"t{task}"].code = 1
        hub.crew.check()
    assert hub.board.get_task(task)["status"] == "failed"
    assert score(hub, agent) == -1
