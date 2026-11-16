import json

import pytest
from test_crew import ROLES, STAFF, make_swarm
from test_teamwork import ADMIN, Direct

from f9_swarm.swarm import member
from f9_swarm.swarm.admin import AdminTools
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.powers import Actor, Forbidden


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub with three workers on Claude, a reviewer on another family, and a dispatcher."""
    roster = {"worker": ("claude", 3), "reviewer": ("small", 1), "dispatcher": ("m", 1)}
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, roster)
    yield hub
    hub.board.close()


def at_work(hub, title, built_on=True):
    """Return a new work task, started, and the agent working on it; with a task that waits for it if `built_on`,
    which makes its findings worth a check.
    """
    task = hub.add_task(ADMIN, {"title": title, "role": "worker"})
    if built_on:
        hub.add_task(ADMIN, {"title": f"Build on: {title}", "role": "worker", "after": [task]})
    hub.crew.schedule()
    return task, Actor(hub.board.get_task(task)["assignee"], "member")


def checks(hub):
    return [task for task in hub.board.tasks() if task["kind"] == "check"]


def test_a_new_finding_of_the_work_gets_one_check_by_another_agent(team):
    task, agent = at_work(team, "Find where the loss becomes NaN")
    finding = team.post(agent, {"type": "finding", "title": "The focal term takes log(0)", "task": task})
    [check] = checks(team)
    assert (check["post"], check["priority"], check["role"]) == (finding, 3, "worker")  # after the work in hand
    assert check["title"] == f"Check #{finding}: The focal term takes log(0)"
    team.post(agent, {"type": "finding", "title": "Only in float16", "reply_to": finding, "task": task})
    team.post(agent, {"type": "question", "title": "Which epoch fails first?", "task": task})
    team.post(Actor("worker-3", "member"), {"type": "finding", "title": "The loader is slow"})  # of no task
    assert len(checks(team)) == 1  # a reply, a question or a post of no task needs none
    for number in range(3):
        team.post(agent, {"type": "finding", "title": f"The loss is NaN on run {number}", "task": task})
    assert len(checks(team)) == 3  # at most one waiting per agent that does work
    team.crew.report(agent, {"task": task, "outcome": "failed", "title": "No luck", "body": "x"}, team.post)
    team.crew.schedule()  # its author is idle too, and takes none
    started = [found for found in checks(team) if found["status"] == "working"]
    assert len(started) == 2 and all(found["assignee"] != agent.name for found in started)


def test_a_finding_gets_its_check_once_work_builds_on_it(team):
    task, agent = at_work(team, "Find where the loss becomes NaN", built_on=False)
    finding = team.post(agent, {"type": "finding", "title": "The focal term takes log(0)", "task": task})
    team.crew.check_findings()
    assert checks(team) == []  # nothing builds on it: the review of its task's conclusion is enough
    team.add_task(ADMIN, {"title": "Clamp the loss", "role": "worker", "after": [task]})
    team.crew.check_findings()
    assert checks(team) == []  # the hub looks every half minute
    team.crew._findings_checked = 0.0
    team.tick()  # the hub's round looks
    [check] = checks(team)
    assert check["post"] == finding
    team.crew._findings_checked = 0.0
    team.crew.check_findings()
    assert len(checks(team)) == 1  # one per finding
    other, worker = at_work(team, "Find where the scale overflows", built_on=False)
    team.post(worker, {"type": "finding", "title": "The scale overflows in float16", "task": other})
    team.crew.report(worker, {"task": other, "outcome": "done", "title": "Scale at 2^10", "body": "x"}, team.post)
    team.add_task(ADMIN, {"title": "Use the scale", "role": "worker", "after": [other]})
    team.crew._findings_checked = 0.0
    team.crew.check_findings()
    assert [found["post"] for found in checks(team)] == [finding]  # its task concluded: its review checks it


def test_a_check_that_waits_ends_when_the_findings_task_concludes(team):
    task, agent = at_work(team, "Find where the loss becomes NaN")
    busy = next(name for name in ("worker-1", "worker-2", "worker-3") if name != agent.name)
    team.add_task(ADMIN, {"title": f"Busy {busy}", "role": "worker", "to": busy})
    team.crew.schedule()  # one worker is left free
    first = team.post(agent, {"type": "finding", "title": "The focal term takes log(0)", "task": task})
    team.crew.schedule()  # the free worker checks it
    second = team.post(agent, {"type": "finding", "title": "The scale overflows in float16", "task": task})
    working = {found["post"]: found for found in checks(team)}
    assert (working[first]["status"], working[second]["status"]) == ("working", "open")
    done = {"task": task, "outcome": "done", "title": "Clamping p fixes the NaN", "body": "Line 12."}
    team.crew.report(agent, done, team.post)
    after = {found["post"]: found["status"] for found in checks(team)}
    assert after == {first: "working", second: "cancelled"}  # the review checks what waited; one under way goes on


def test_a_check_answers_in_the_findings_thread_and_a_contest_asks_its_author(team):
    task, agent = at_work(team, "Find where the loss becomes NaN")
    finding = team.post(agent, {"type": "finding", "title": "The focal term takes log(0)", "task": task})
    [check] = checks(team)
    team.crew.schedule()
    checker = Actor(team.board.get_task(check["id"])["assignee"], "member")
    text = member.task_text(Direct(team, ADMIN), team.board.get_task(check["id"]))
    assert text.startswith(f"Task t{check['id']}: check finding #{finding} of {agent.name}: does it hold?")
    assert "before you read what others answered in its thread" in text
    data = {"task": check["id"], "outcome": "contest", "title": "p is clamped already", "body": "loss.py line 12."}
    reply = team.board.get_post(team.crew.report(checker, data, team.post)["post"])
    assert (reply["parent"], reply["type"], reply["title"]) == (finding, "finding", "Contested: p is clamped already")
    assert reply["body"] == f"@{agent.name}, your evidence against this? loss.py line 12."
    heard = team.crew.heartbeat(agent, {"task": task, "turns": 1})["messages"]
    assert any(line.startswith(f"[{checker.name} mentions you in #{reply['id']}]") for line in heard)


def test_a_check_ends_when_its_finding_has_an_answer_and_a_run_without_verdict_posts_nothing(team):
    task, agent = at_work(team, "Find where the loss becomes NaN")
    for name in ("worker-2", "worker-3"):
        team.add_task(ADMIN, {"title": f"Busy {name}", "role": "worker", "to": name})
    team.crew.schedule()  # every worker at work: the check waits
    finding = team.post(agent, {"type": "finding", "title": "The focal term takes log(0)", "task": task})
    [check] = checks(team)
    team.post(Actor("worker-2", "member"), {"type": "finding", "title": "Same in float32", "reply_to": finding})
    team.crew.schedule()
    assert team.board.get_task(check["id"])["status"] == "cancelled"  # answered already
    other = team.post(agent, {"type": "finding", "title": "The scheduler resets the scale", "task": task})
    [second] = [found for found in checks(team) if found["post"] == other]
    busy = next(found for found in team.board.tasks("working") if found["assignee"] == "worker-2")
    team.crew.report(
        Actor("worker-2", "member"),
        {"task": busy["id"], "outcome": "failed", "title": "No luck", "body": "x"},
        team.post,
    )
    team.crew.schedule()
    checker = Actor(team.board.get_task(second["id"])["assignee"], "member")
    assert checker.name == "worker-2"
    with pytest.raises(BoardError, match="A check task reports confirm, contest, add, none, not done"):
        team.crew.report(checker, {"task": second["id"], "outcome": "done"}, team.post)
    before = len(team.board.thread(other))
    made = {"task": second["id"], "outcome": "none", "title": "Stopped", "body": "x", "fallback": True}
    assert team.crew.report(checker, made, team.post)["post"] is None
    assert len(team.board.thread(other)) == before


def test_a_task_starts_from_the_posts_closest_to_it_in_full(team):
    worker = Actor("worker-2", "member")
    long = "The focal term takes log(0) when p underflows to zero in float16. " * 12
    for title in (
        "The focal loss underflows",
        "The focal loss NaN appears at epoch 3",
        "The focal loss is fine in float32",
    ):
        team.post(worker, {"type": "finding", "title": title, "body": long})
    team.post(worker, {"type": "finding", "title": "The focal loss gradient is clipped", "body": "At 1.0."})
    task, agent = at_work(team, "Fix the focal loss NaN")
    digest = team.crew.digest(agent, task)
    related = digest.split(
        "Related posts on the board, the closest with their text; build on them instead of repeating work:\n"
    )[1]
    lines = related.split("\n\n")[0].splitlines()
    assert len(lines) == 4
    assert all("(by worker-2): " in line for line in lines[:3])  # the closest three with their text, cut short
    assert sum(line.endswith("...") for line in lines[:3]) == 2
    assert lines[3].endswith("(by worker-2)")  # past them, a title


def points(hub, name, kind):
    return [event["reason"] for event in hub.board.events(name) if event["kind"] == kind]


def test_help_earns_credit_when_the_asker_builds_on_it_or_a_check_held(team):
    asker, helper = Actor("worker-1", "member"), Actor("worker-2", "member")
    question = team.post(asker, {"type": "question", "title": "Which epoch fails first?"})
    answer = team.post(helper, {"type": "finding", "title": "Epoch 3 fails first", "reply_to": question})
    other = team.post(helper, {"type": "finding", "title": "The loader is slow"})
    team.post(Actor("worker-3", "member"), {"type": "finding", "title": "So clamp at epoch 3", "refs": [answer]})
    assert points(team, "worker-2", "helped") == []  # another than the asker built on it
    team.post(asker, {"type": "finding", "title": "Clamping p fixes epoch 3", "refs": [answer, other]})
    team.post(asker, {"type": "finding", "title": "And epoch 4 is fine", "refs": [answer]})
    assert points(team, "worker-2", "helped") == [
        f"worker-1 built on #{answer}, an answer in the thread of its #{question}, in #{answer + 3}."
    ]  # once, and not for a post of its own thread
    task, agent = at_work(team, "Find where the loss becomes NaN")
    finding = team.post(agent, {"type": "finding", "title": "The focal term takes log(0)", "task": task})
    second = team.post(agent, {"type": "finding", "title": "The scale overflows in float16", "task": task})
    team.crew.report(agent, {"task": task, "outcome": "failed", "title": "No luck", "body": "x"}, team.post)
    team.crew.schedule()
    verdicts = {finding: "confirm", second: "contest"}
    checkers = {}
    for check in checks(team):
        checker = Actor(team.board.get_task(check["id"])["assignee"], "member")
        checkers[check["post"]] = checker.name
        data = {"task": check["id"], "outcome": verdicts[check["post"]], "title": "Seen in loss.py", "body": "Line 12."}
        team.crew.report(checker, data, team.post)
    conclusion = team.post(asker, {"type": "conclusion", "title": "Clamp p at 1e-7", "refs": [finding, second]})
    team.decide(ADMIN, {"posts": [conclusion], "verdict": "accepted", "reason": "It holds."})
    held = [reason for reason in points(team, checkers[finding], "helped") if reason.startswith("Its check #")]
    assert len(held) == 1 and held[0].endswith(f"of #{finding}, which accepted #{conclusion} built on, held.")
    assert not any(f"of #{second}," in reason for reason in points(team, checkers[second], "helped"))  # contested


def test_a_subforum_may_go_without_checks_of_findings(team):
    task, agent = at_work(team, "Find where the loss becomes NaN")
    team.post(agent, {"type": "finding", "title": "The focal term takes log(0)", "task": task})
    [waiting] = checks(team)
    with pytest.raises(BoardError, match="Every decision needs a reason"):
        team.set_finding_checks(ADMIN, False, " ")
    with pytest.raises(Forbidden):
        team.set_finding_checks(agent, False, "I need no check")
    with pytest.raises(BoardError, match="Say on, true or false"):
        Direct(team, ADMIN).post("/api/finding-checks", {"on": "off", "reason": "A talk"})
    tools = AdminTools(Direct(team, ADMIN))
    answer = tools.call("finding_checks", json.dumps({"on": False, "reason": "A talk: the reviews suffice"}))
    assert answer == "Checks of findings are off."
    assert team.board.get_task(waiting["id"])["status"] == "cancelled"  # the check that waited ends
    assert team.state()["finding_checks"] is False
    team.post(agent, {"type": "finding", "title": "The scale overflows in float16", "task": task})
    assert [found["id"] for found in checks(team)] == [waiting["id"]]  # and no new one comes
    reasons = [event["reason"] for event in team.board.events()]
    assert "Checks of findings off: A talk: the reviews suffice" in reasons
    assert Direct(team, ADMIN).post("/api/finding-checks", {"on": True, "reason": "Code again"})["finding_checks"]
    team.post(agent, {"type": "finding", "title": "The loader drops the last batch", "task": task})
    assert len(checks(team)) == 2
