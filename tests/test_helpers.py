import json
import subprocess
import time
from types import SimpleNamespace

import pytest
from conftest import BASE

from f9_swarm.config import load_config
from f9_swarm.swarm import crew as crew_module
from f9_swarm.swarm import lifecycle
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.cases import JOBS
from f9_swarm.swarm.hub import Hub
from f9_swarm.swarm.powers import Actor, Forbidden
from f9_swarm.swarm.records import config_key

MODELS = {**BASE["models"], "sonnet": {"backend": "claude", "family": "c", "id": "claude-sonnet"}}
ROLES = {"worker": {"mode": "read"}, "reviewer": {"kind": "review", "mode": "read"}}
CREW = {"helper": {"models": ["claude", "sonnet"]}, "models": ["local", "claude"]}
ROSTER = {"worker": "m", "reviewer": "small"}
ADMIN = Actor("admin", "admin")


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


def fake_processes(monkeypatch):
    """Start the tasks' processes as fakes, in the crew only: the helpers' calls run the fake `claude`."""
    fake = SimpleNamespace(Popen=FakeProcess, TimeoutExpired=subprocess.TimeoutExpired, DEVNULL=subprocess.DEVNULL)
    monkeypatch.setattr(crew_module, "subprocess", fake)


def make_hub(
    config_file,
    tmp_path,
    command,
    roles=ROLES,
    crew=CREW,
    roster=ROSTER,
    claude_only=False,
    audits=0,
    reputation=None,
    **swarm,
):
    """Return a hub, not serving, with one agent of each role of `roster` hired on its model."""
    path = config_file(
        models=MODELS,
        roles=roles,
        crew=crew,
        claude={"command": str(command), "run_usd": 0.5},
        swarm={"dir": str(tmp_path / "swarms"), "helper_per_hour": 2, "helper_wait_minutes": 30, **swarm},
        reputation={"audits_per_hour": audits, **(reputation or {})},
    )
    config = load_config(path)
    directory = lifecycle.create(config.swarm, "Find the NaN", tmp_path, 1.0, 10.0, claude_only=claude_only)
    hub = Hub(config, directory, path)
    hub.board.set("status", "running")
    hub.set_goal(ADMIN, "Find the NaN")
    for role, model in roster.items():
        hub.crew.hire("admin", role, model)
    return hub


@pytest.fixture
def hub(config_file, tmp_path, fake_claude, monkeypatch):
    """Return a hub, not serving, with helpers on the fake `claude`, a worker and a reviewer."""
    fake_processes(monkeypatch)
    hub = make_hub(config_file, tmp_path, fake_claude[0])
    yield hub
    hub.helpers.join(10)
    hub.board.close()


def challenged(hub, verdict="challenge"):
    """Have the worker conclude and the reviewer `verdict` it, and return the conclusion.

    A challenged conclusion first goes back to be fixed: the worker defends it, and the challenge goes on up.
    """
    task = hub.add_task(ADMIN, {"title": "Find where the loss becomes NaN", "role": "worker"})
    hub.crew.schedule()
    report = {"task": task, "outcome": "done", "title": "Clamp p", "body": "log(0) at epoch 3."}
    conclusion = hub.crew.report(Actor("worker-1", "member"), report, hub.post)["post"]
    review = hub.crew.schedule()[0]
    data = {"task": review, "outcome": verdict, "title": "No test shows it", "body": "The run is not attached."}
    hub.crew.report(Actor("reviewer-1", "member"), data, hub.post)
    if verdict == "challenge":
        fix = hub.crew.schedule()[0]
        defence = {"task": fix, "outcome": "holds", "title": "The run holds", "body": "Epoch 3 is finite now."}
        hub.crew.report(Actor("worker-1", "member"), defence, hub.post)
    return conclusion


def answer(monkeypatch, *cases):
    monkeypatch.setenv("FAKE_CLAUDE_OUTPUT", json.dumps({"cases": [dict(case) for case in cases]}))


def test_a_challenge_gets_a_second_opinion_before_it_reaches_the_admin(hub, fake_claude, monkeypatch):
    conclusion = challenged(hub)
    assert hub.board.inbox("admin") == []
    item = hub.board.inbox("helper")[0]
    assert (item["kind"], item["stakes"], item["post"]) == ("contested", 3, conclusion)
    answer(monkeypatch, {"case": item["id"], "verdict": "holds", "reason": "The clamp removes log(0), see #2."})
    hub.helpers.tick()
    hub.helpers.join(10)
    arguments = json.loads(fake_claude[1].read_text())
    assert arguments[arguments.index("--model") + 1] == "claude-test"
    assert arguments[arguments.index("--system-prompt") + 1] == JOBS["dispute"].rules
    assert arguments[arguments.index("--tools") + 1] == ""
    assert arguments[-1].startswith(f"Case {item['id']} (contested): worker-1 defends #{conclusion}")
    assert "The reviews:\n  #" in arguments[-1] and "challenge by reviewer-1: No test shows it" in arguments[-1]
    opinion = hub.board.thread(conclusion)[-1]
    assert (opinion["author"], opinion["review"], opinion["title"]) == (
        "helper",
        "endorse",
        f"Second opinion: #{conclusion} holds",
    )
    assert hub.board.actor("helper")["rank"] == "helper"
    assert hub.board.inbox("helper") == []
    passed = hub.board.inbox("admin")
    assert [(entry["kind"], entry["stakes"], entry["post"]) for entry in passed] == [("conclusion", 2, conclusion)]
    assert passed[0]["subject"] == f"helper: #{conclusion} holds: The clamp removes log(0), see #2."
    tiers = {row["tier"]: row for row in hub.board.spend()["by_tier"]}
    assert (tiers["helper"]["usd"], tiers["helper"]["input_tokens"]) == (0.0004, 1302)


def test_what_the_helpers_cannot_judge_goes_to_the_admin_at_once(hub, monkeypatch):
    conclusion = challenged(hub, "flag")
    item = hub.board.inbox("helper")[0]
    assert (item["kind"], item["stakes"]) == ("flagged", 2)
    answer(monkeypatch, {"case": item["id"], "verdict": "unsure", "reason": "The run's log is not on the board."})
    hub.helpers.tick()
    hub.helpers.join(10)
    passed = hub.board.inbox("admin")[0]
    assert (passed["kind"], passed["stakes"], passed["post"]) == ("contested", 3, conclusion)
    assert hub.board.thread(conclusion)[-1]["review"] == "flag"


def test_the_helpers_keep_to_their_quota_and_pass_up_what_waits_too_long(hub, monkeypatch):
    conclusions = [challenged(hub) for _ in range(3)]
    items = hub.board.inbox("helper")
    answer(monkeypatch, *({"case": item["id"], "verdict": "fails", "reason": "No run backs it."} for item in items))
    hub.helpers.tick()
    hub.helpers.join(10)
    assert len(hub.board.inbox("helper")) == 1  # two an hour
    hub.helpers.tick()
    assert not hub.helpers.busy
    with hub.board._write() as db:
        db.execute("UPDATE inbox SET created = ? WHERE tier = 'helper'", (time.time() - 31 * 60,))
    hub.helpers.tick()
    assert hub.board.inbox("helper") == []
    kinds = [(item["kind"], item["subject"].split(":")[0]) for item in hub.board.inbox("admin")]
    assert ("contested", f"worker-1 defends #{conclusions[2]} after its challenge") in kinds  # passed up as it was
    assert sum(1 for kind, _ in kinds if kind == "conclusion") == 2


def test_a_failed_call_is_tried_again_later(hub, monkeypatch):
    challenged(hub)
    monkeypatch.setenv("FAKE_CLAUDE_END", "crash")
    hub.helpers.tick()
    hub.helpers.join(10)
    assert "not logged in" in hub.board.events("helper")[0]["reason"]
    assert float(hub.board.get("helper_retry")) > time.time()
    hub.helpers.tick()
    assert not hub.helpers.busy and len(hub.board.inbox("helper")) == 1


def test_without_helpers_a_challenge_goes_to_the_admin(config_file, tmp_path, fake_claude, monkeypatch):
    fake_processes(monkeypatch)
    hub = make_hub(config_file, tmp_path, fake_claude[0], crew={"models": ["local", "claude"]})
    conclusion = challenged(hub)
    assert [(item["kind"], item["post"]) for item in hub.board.inbox("admin")] == [("contested", conclusion)]
    hub.board.close()


def test_on_claude_alone_the_crew_runs_on_claude_and_reviews_its_own_family(
    config_file, tmp_path, fake_claude, monkeypatch
):
    fake_processes(monkeypatch)
    roster = {"worker": "claude", "reviewer": "claude"}
    hub = make_hub(config_file, tmp_path, fake_claude[0], roster=roster, claude_only=True)
    assert (hub.lease, hub.hosts) == (None, [])  # no GPU, so no lease and nothing to probe
    with pytest.raises(BoardError, match=r"may not run on m, only on claude\."):
        hub.crew.hire("admin", "worker", "m")
    task = hub.add_task(ADMIN, {"title": "Find it", "role": "worker"})
    hub.crew.schedule()
    assert hub.board.get_task(task)["model"] == "claude"
    report = {"task": task, "outcome": "done", "title": "Clamp p", "body": "Checked."}
    hub.crew.report(Actor("worker-1", "member"), report, hub.post)
    review = hub.crew.schedule()[0]
    assert hub.board.get_task(review)["model"] == "claude"  # the only family there is
    assert hub.state()["claude_only"] is True
    hub.board.close()


def test_the_narrow_phase_runs_few_workers(hub):
    hub.crew.hire("admin", "worker", "claude", count=2)
    tasks = [hub.add_task(ADMIN, {"title": f"Task {number}", "role": "worker"}) for number in range(3)]
    with pytest.raises(Forbidden, match="may not reallocate"):
        hub.set_phase(Actor("worker-1", "member"), "narrow", "Fewer")
    hub.set_phase(ADMIN, "narrow", "Converging on the clamp")
    hub.crew.schedule()
    assert [hub.board.get_task(task)["status"] for task in tasks] == ["working", "open", "open"]
    assert hub.board.events("swarm")[0]["reason"] == "narrow: Converging on the clamp"
    hub.set_phase(ADMIN, "wide", "Exploring again")
    hub.crew.schedule()
    assert [hub.board.get_task(task)["status"] for task in tasks] == ["working"] * 3


def test_a_stalled_swarm_asks_the_admin_to_stop_or_continue(hub):
    hub.check_progress()
    assert hub.board.inbox("admin") == []
    hub.board.set("created", str(time.time() - 3 * 3600))
    hub.check_progress()
    hub.check_progress()  # once per stall
    items = hub.board.inbox("admin")
    assert [item["kind"] for item in items] == ["progress"]
    assert items[0]["subject"].startswith("No conclusion accepted for 2 hours")
    hub.board.log("accept", "admin", "worker-1", "Verified")
    hub.board.set("stall_notified", "0")
    hub.check_progress()
    assert len(hub.board.inbox("admin")) == 1  # progress was made


def test_audits_check_local_decisions_and_a_wrong_one_costs_its_decider(
    config_file, tmp_path, fake_claude, monkeypatch
):
    fake_processes(monkeypatch)
    hub = make_hub(config_file, tmp_path, fake_claude[0], audits=10)
    conclusion = challenged(hub, "endorse")
    review = hub.board.thread(conclusion)[-1]
    answer(monkeypatch, {"case": 1, "verdict": "disagree", "reason": "The run is not attached, see #2."})
    hub.helpers.tick()
    hub.helpers.join(10)
    assert "Case 1 (a review): reviewer-1 endorses conclusion" in json.loads(fake_claude[1].read_text())[-1]
    assert hub.board.actor("reviewer-1")["score"] == -2
    kinds = [(item["kind"], item["post"]) for item in hub.board.inbox("admin")]
    assert ("audit", review["id"]) in kinds
    spec = hub.crew.spec_of("reviewer-1")
    assert hub.records.agreement(config_key(spec, "small"), "review") == (0, 1)
    hub.helpers.tick()
    hub.helpers.join(10)
    assert [event["kind"] for event in hub.board.events("reviewer-1")].count("audit") == 1  # audited once
    hub.board.close()


def test_an_appeal_is_heard_by_a_helper_then_by_the_admin(hub, monkeypatch):
    hub.reputation.apply("reject", "admin", "worker-1", "No evidence")
    penalty = hub.board.events("worker-1")[0]["id"]
    task = hub.add_task(ADMIN, {"title": "Find it", "role": "worker", "to": "worker-1"})
    hub.crew.schedule()
    digest = hub.crew.digest(Actor("worker-1", "member"), task)
    assert "Your standing: reduced, score -3, rank " in digest and f"[event {penalty}] reject by admin (-3)" in digest
    item = hub.appeal(Actor("worker-1", "member"), penalty, "The Admin missed the run in #2")
    assert hub.board.inbox_item(item)["tier"] == "helper"
    with pytest.raises(BoardError, match="appealed already"):
        hub.appeal(Actor("worker-1", "member"), penalty, "Again")
    answer(monkeypatch, {"case": item, "verdict": "upheld", "reason": "No run is on the board."})
    hub.helpers.tick()
    hub.helpers.join(10)
    assert hub.board.events("worker-1")[0]["kind"] == "upheld"
    second = hub.appeal(Actor("worker-1", "member"), penalty, "The helper missed it too")
    assert hub.board.inbox_item(second)["tier"] == "admin"
    hub.reputation.overturn("admin", penalty, "The run is in #2 after all")
    assert hub.board.actor("worker-1")["score"] == 0
    with pytest.raises(BoardError, match="overturned already"):
        hub.reputation.overturn("admin", penalty, "Twice")
    with pytest.raises(BoardError, match="no penalty of worker-2"):
        hub.appeal(Actor("worker-2", "member"), penalty, "Not mine")


def test_an_agent_whose_score_fell_low_is_reviewed_then_retired(hub, monkeypatch):
    for _ in range(4):
        hub.reputation.apply("reject", "admin", "worker-1", "Wrong again")
    item = hub.board.inbox("helper")[0]
    assert (item["kind"], item["agent"]) == ("retire", "worker-1")
    answer(monkeypatch, {"case": item["id"], "verdict": "retire", "reason": "Four wrong claims in a row."})
    hub.helpers.tick()
    hub.helpers.join(10)
    arguments = json.loads((tmp_path_of(hub) / "arguments.json").read_text())
    assert arguments[arguments.index("--model") + 1] == "claude-sonnet"  # a penalty is high stakes
    assert [(entry["kind"], entry["agent"]) for entry in hub.board.inbox("admin")] == [("retire", "worker-1")]
    hub.retire(ADMIN, "worker-1", "Four wrong claims in a row")
    assert hub.board.actor("worker-1")["status"] == "retired"
    assert [actor["name"] for actor in hub.crew.agents()] == ["reviewer-1"]  # nobody replaces it unless hired
    assert hub.board.inbox("admin") == []
    with pytest.raises(Forbidden, match="is retired"):
        hub.post(Actor("worker-1", "member"), {"type": "finding", "title": "Still here"})
    with pytest.raises(BoardError, match="retired already"):
        hub.retire(ADMIN, "worker-1", "Again")
    fresh = hub.crew.hire("admin", "worker", "m")[0]
    assert (fresh, hub.board.actor(fresh)["score"]) == ("worker-2", 0)
    hub.promote(ADMIN, fresh, "A clean start", "staff", "claude", "high")
    found = hub.board.actor(fresh)
    assert (found["rank"], found["model"], found["effort"]) == ("staff", "claude", "high")
    with pytest.raises(BoardError, match="may not run on sonnet, only on m, small, claude"):
        hub.promote(ADMIN, fresh, "Stronger still", None, "sonnet")  # the helpers' model, not the crew's
    with pytest.raises(Forbidden, match="may not promote"):
        hub.promote(Actor("reviewer-1", "member"), fresh, "Me too", "lead", None)


def tmp_path_of(hub):
    return hub.directory.parents[1]


def test_a_local_configuration_earns_the_second_opinions_by_shadowing_the_helpers(
    config_file, tmp_path, fake_claude, monkeypatch
):
    fake_processes(monkeypatch)
    roles = {**ROLES, "inspector": {"rank": "staff", "kind": "review", "mode": "read"}}
    roster = {"worker": "m", "reviewer": "claude", "inspector": "small"}
    settings = {"move_down_after": 2, "move_down_at": 0.1, "shadow_role": "inspector"}
    hub = make_hub(config_file, tmp_path, fake_claude[0], roles, roster=roster, reputation=settings)
    inspector = Actor("inspector-1", "staff")

    def opinion(conclusion, verdict):
        hub.crew.schedule()
        task = next(entry for entry in hub.board.tasks("working") if entry["kind"] == "opinion")
        assert (task["post"], task["assignee"]) == (conclusion, "inspector-1")
        data = {"task": task["id"], "outcome": verdict, "title": "My view", "body": "Checked."}
        return hub.crew.report(inspector, data, hub.post)["post"]

    for _ in range(2):
        conclusion = challenged(hub)
        shadow = opinion(conclusion, "endorse")
        assert hub.board.get_post(shadow)["state"] == "hidden"  # a shadow is not published
        item = hub.board.inbox("helper")[0]
        answer(monkeypatch, {"case": item["id"], "verdict": "holds", "reason": "It holds."})
        hub.helpers.tick()
        hub.helpers.join(10)
    key = hub.crew.ladder.key(hub.board.get_post(shadow))
    assert hub.records.agreement(key, "second_opinion") == (2, 2)
    assert hub.records.holder("second_opinion") == key
    assert "move down" in next(item for item in hub.board.inbox("admin") if item["kind"] == "ladder")["subject"]
    conclusion = challenged(hub)
    assert hub.board.inbox("helper") == []  # the local holder gives the second opinion now
    published = opinion(conclusion, "endorse")
    assert hub.board.get_post(published)["state"] == "visible"
    passed = [item for item in hub.board.inbox("admin") if item["post"] == conclusion]
    assert [(item["kind"], item["subject"].split(":")[0]) for item in passed] == [("conclusion", "inspector-1")]
    hub.decide(ADMIN, {"posts": [conclusion], "verdict": "rejected", "reason": "The run shows NaN still"})
    assert hub.records.holder("second_opinion") == "helper"  # a serious miss moves it back up at once
    hub.board.close()
