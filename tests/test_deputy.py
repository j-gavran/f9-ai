from pathlib import Path

import pytest
from test_checks import endorse, tasks_of
from test_crew import ROLES, make_swarm
from test_integration import ADMIN, change, make_team
from test_shared_work import git, work
from test_teamwork import Direct

from f9_swarm.config import load_config
from f9_swarm.swarm import member
from f9_swarm.swarm.admin import briefing
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.powers import Actor

DEPUTY = {"deputy": {"kinds": ["decide"], "rank": "staff", "mode": "read"}}


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub with workers that change files in a git repository, a reviewer and a deputy on Claude."""
    hub = make_team(config_file, tmp_path, monkeypatch, DEPUTY, {"deputy": ("claude", 1)})
    yield hub
    hub.board.close()


def reviewed(hub, monkeypatch):
    """Have a worker make x two, the hub check it and its reviewer endorse it; return the conclusion."""
    _, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    assert hub.checker.step()
    [review] = tasks_of(hub, "review", conclusion)
    endorse(hub, review["id"])
    return conclusion


def decide(hub, task, outcome, title="Holds", body="calc.py sets x = 2.\n\n- Checked with `git show`."):
    """Report `outcome` on decide task `task` as its deputy, and return the answer."""
    hub.crew.schedule()
    deputy = hub.board.get_task(task)["assignee"]
    data = {"task": task, "outcome": outcome, "title": title, "body": body}
    return hub.crew.report(Actor(deputy, "staff"), data, hub.post, hub.settle)


def test_the_deputy_accepts_a_routine_conclusion_for_the_admin(team, monkeypatch):
    hub = team
    conclusion = reviewed(hub, monkeypatch)
    assert [item for item in hub.board.inbox("admin") if item["post"] == conclusion] == []  # not the Admin's
    [task] = tasks_of(hub, "decide", conclusion)
    assert task["role"] == "deputy"
    text = member.task_text(Direct(hub, ADMIN), task)
    assert text.startswith(f"Task t{task['id']}: decide conclusion #{conclusion} for the Admin.")
    assert "The hub's check of its work: it merges cleanly onto the integration branch" in text
    assert "[review endorse] Holds -- by reviewer-1" in text
    answer = decide(hub, task["id"], "accept")
    assert hub.board.get_post(conclusion)["verdict"] == "accepted"
    decision = hub.board.get_post(answer["post"])
    assert (decision["type"], decision["author"]) == ("decision", "deputy-1")
    assert decision["body"] == "calc.py sets x = 2.\n\n- Checked with `git show`."
    assert hub.board.get_task(task["id"])["status"] == "done"
    scored = [event["reason"] for event in hub.board.events("reviewer-1") if event["kind"] == "review_right"]
    assert scored == [f"Its review #{decision['parent'] + 1} endorses #{conclusion}, which deputy-1 accepted."]
    integration = hub.board.get("integration")
    assert git(hub.board.get("workdir"), "show", f"{integration}:calc.py") == "x = 2\ny = 1\n"  # merged, as ever
    text = briefing(hub.crew)
    assert "\n# Accepted for you by the deputy since your last wake: check a few of them\n" in text
    line = f"- #{decision['id']} by deputy-1, on #{conclusion}: Accepted: Make x two\n"
    assert f"{line}    calc.py sets x = 2.\n\n    - Checked with `git show`.\n" in text  # its reason, line by line


def test_a_conclusion_whose_check_is_behind_comes_back_to_the_deputy_after_its_next_check(team, monkeypatch):
    hub = team
    conclusion = reviewed(hub, monkeypatch)
    [task] = tasks_of(hub, "decide", conclusion)
    # The integration branch moves on before the deputy decides: the check of the work is old.
    _, other = change(hub, monkeypatch, "Add z", "z.py", "z = 1\n")
    hub.decide(ADMIN, {"posts": [other], "verdict": "accepted", "reason": "Checked."})
    with pytest.raises(BoardError, match=f"#{conclusion} is not yours to accept yet: its check is older"):
        decide(hub, task["id"], "accept")
    with pytest.raises(BoardError, match="reports accept, pass, not reject"):
        decide(hub, task["id"], "reject")  # the deputy never rejects
    answer = decide(hub, task["id"], "pass", "Waits for its check", "z.py was merged since.")
    note = hub.board.get_post(answer["post"])
    assert (note["type"], note["title"]) == ("action", f"#{conclusion} waits for its check")  # no flag on it
    assert [item for item in hub.board.inbox("admin") if item["post"] == conclusion] == []  # nor an item
    while hub.checker.step():
        pass  # the hub checks it again, against the integration branch with z.py
    [again] = [found for found in tasks_of(hub, "decide", conclusion) if found["id"] != task["id"]]
    decide(hub, again["id"], "accept")
    assert hub.board.get_post(conclusion)["verdict"] == "accepted"


def test_an_endorsed_conclusion_whose_check_is_behind_waits_for_it_rather_than_go_to_the_admin(team, monkeypatch):
    hub = team
    _, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    assert hub.checker.step()  # its work merges: on to its review
    [review] = tasks_of(hub, "review", conclusion)
    _, other = change(hub, monkeypatch, "Add z", "z.py", "z = 1\n")
    hub.decide(ADMIN, {"posts": [other], "verdict": "accepted", "reason": "Checked."})  # its check is behind now
    endorse(hub, review["id"])
    assert tasks_of(hub, "decide", conclusion) == []
    assert [item for item in hub.board.inbox("admin") if item["post"] == conclusion] == []
    while hub.checker.step():
        pass
    assert len(tasks_of(hub, "decide", conclusion)) == 1  # current again: the deputy's
    # Work that the integration branch broke since comes to the Admin instead.
    _, broken = change(hub, monkeypatch, "Make y two", "calc.py", "x = 1\ny = 2\n")
    while hub.checker.step():
        pass
    [review] = tasks_of(hub, "review", broken)
    _, rival = change(hub, monkeypatch, "Make y three", "calc.py", "x = 1\ny = 3\n")
    while hub.checker.step():
        pass
    hub.decide(ADMIN, {"posts": [rival], "verdict": "accepted", "reason": "Checked."})
    endorse(hub, review["id"])
    while hub.checker.step():
        pass
    [item] = [item for item in hub.board.inbox("admin") if item["post"] == broken]
    assert "its work is not ready: it conflicts" in item["subject"]


def test_an_endorsement_of_another_agent_of_the_same_family_is_enough(config_file, tmp_path, monkeypatch):
    # The only reviewer runs on the model family of the work: another agent, so its endorsement counts.
    roster = {"deputy": ("claude", 1), "reviewer": ("m", 1)}
    hub = make_team(config_file, tmp_path, monkeypatch, DEPUTY, roster)
    _, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    assert hub.checker.step()
    assert hub.crew.not_routine(conclusion) == "no reviewer endorsed it"  # not reviewed yet
    [review] = tasks_of(hub, "review", conclusion)
    endorse(hub, review["id"])
    assert hub.crew.not_routine(conclusion) == ""
    assert len(tasks_of(hub, "decide", conclusion)) == 1
    hub.board.close()


def test_a_deputy_that_ends_without_deciding_passes(config_file, tmp_path, monkeypatch):
    hub = make_team(config_file, tmp_path, monkeypatch, DEPUTY, {"deputy": ("small", 1)})
    conclusion = reviewed(hub, monkeypatch)
    [task] = tasks_of(hub, "decide", conclusion)
    work(hub, monkeypatch, task["id"])  # its model replies without the report tool
    [item] = [item for item in hub.board.inbox("admin") if item["post"] == conclusion]
    assert item["subject"].startswith(f"deputy-1 passes #{conclusion} to you: No decision: ")
    flag = next(post for post in hub.board.thread(hub.board.get_post(conclusion)["thread"]) if post["review"] == "flag")
    said = "\n".join(f"    {line}" if line.strip() else "" for line in flag["body"].strip().splitlines())
    text = briefing(hub.crew)
    assert f"\nReview #{flag['id']}, flag by deputy-1 on small: {flag['title']}\n" in text
    assert flag["body"].strip() and f"\n#{flag['id']} by deputy-1:\n{said}\n" in text  # why, for the Admin
    assert hub.board.get_post(conclusion)["verdict"] == ""
    run = hub.board.get_task(task["id"])
    assert run["status"] == "done"
    hub.board.close()


def test_the_claude_models_review_each_other():
    config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
    families = [
        config.models[name].family
        for name in ("claude-haiku-5.5", "claude-sonnet-5.5", "claude-opus-5.5", "claude-fable-5.1")
    ]
    assert len(set(families)) == 4  # so a reviewer on Sonnet takes the work of Haiku
    fable = config.models["claude-fable-5.2"]
    assert (fable.id, fable.family, fable.input_usd, fable.output_usd) == (
        "claude-fable-5-2",
        "claude-fable",
        8.0,
        40.0,
    )


def test_a_decision_of_the_admin_cancels_the_deputys_task(team, monkeypatch):
    hub = team
    conclusion = reviewed(hub, monkeypatch)
    [task] = tasks_of(hub, "decide", conclusion)
    hub.decide(ADMIN, {"posts": [conclusion], "verdict": "accepted", "reason": "Checked it myself."})
    assert hub.board.get_task(task["id"])["status"] == "cancelled"
    # The deputy's own acceptance leaves its task to its report.
    _, other = change(hub, monkeypatch, "Add z", "z.py", "z = 1\n")
    assert hub.checker.step()
    [review] = tasks_of(hub, "review", other)
    endorse(hub, review["id"])
    [mine] = tasks_of(hub, "decide", other)
    decide(hub, mine["id"], "accept")
    assert hub.board.get_task(mine["id"])["status"] == "done"
    assert not any(f"Task t{mine['id']} is over" in event["reason"] for event in hub.board.events())


@pytest.mark.parametrize("deputy", [{"deputy": {"kinds": ["decide"], "rank": "staff", "mode": "read"}}, {}])
def test_the_crew_item_asks_for_the_whole_crew_at_once_with_a_deputy(config_file, tmp_path, monkeypatch, deputy):
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **deputy}, {})
    [item] = [item for item in hub.board.inbox("admin") if item["kind"] == "crew"]
    assert item["subject"].startswith("The swarm has no crew yet: hire the whole crew the goal needs now, in this wake")
    assert (
        "waves" not in item["subject"]
        and "Hiring is free: an agent uses its model only while it works" in item["subject"]
    )
    named = "a deputy, which accepts the routine conclusions for you, and a scribe" in item["subject"]
    assert named == bool(deputy)  # only when the config has the role
    assert "subforum" not in item["subject"]  # a config without a lead role has none to suggest
