import json
import re
import stat
import time
from pathlib import Path

import pytest
from conftest import BASE
from test_long_runs import FakeProcess
from test_teamwork import Direct

from f9_ai.agents.model import Reply, ToolCall
from f9_ai.cli import main as cli
from f9_ai.config import load_config, parse_crew
from f9_ai.swarm import admin as admin_module
from f9_ai.swarm import executor as executor_module
from f9_ai.swarm import forums, lifecycle
from f9_ai.swarm import wake as wake_module
from f9_ai.swarm.admin import SPECS, WAKE, WAKE_RETRY, WAKE_RETRY_MAX, AdminTools, briefing, order_file, write_private
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.hub import Hub
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.quota import EXTRA_VARIABLE, LIMIT_EXIT, told
from f9_ai.swarm.roles import DeskModels, desk_text

MODELS = {**BASE["models"], "big": {"backend": "claude", "family": "c", "id": "claude-big", "effort": "high"}}
ROLES = {
    "worker": {"mode": "read"},
    "clerk": {"rank": "staff", "kinds": ["brief"], "mode": "none", "task_minutes": 5},
}
CREW = {"admin": {"models": ["claude", "big"]}, "models": ["local", "claude"]}
ADMIN = Actor("admin", "admin")
WORKER = Actor("worker-1", "member")


@pytest.fixture
def hub(config_file, tmp_path, fake_claude):
    """Return a hub, not serving, whose Admin wakes headless on the fake `claude`, with a worker; the tests of the
    scribe's summary hire a Clerk, which sums up for the Admin before every wake.
    """
    command, _ = fake_claude
    path = config_file(
        models=MODELS,
        roles=ROLES,
        crew=CREW,
        claude={"command": str(command), "run_usd": 0.5},
        swarm={"dir": str(tmp_path / "swarms"), "admin_wait_minutes": 20, "admin_max_unread": 10},
    )
    config = load_config(path)
    directory = lifecycle.create(config.swarm, "Find the NaN", tmp_path, 1.0, 10.0)
    hub = Hub(config, directory, path)
    hub.board.set("status", "running")
    hub.set_goal(ADMIN, "Find the NaN")
    hub.crew.hire("admin", "worker", "m")
    yield hub
    hub.desk.join(10)
    hub.board.close()


def age(hub, minutes):
    """Make every inbox item `minutes` old."""
    with hub.board._write() as db:
        db.execute("UPDATE inbox SET created = ?", (time.time() - minutes * 60,))


def test_the_briefing_has_the_state_the_notes_and_what_waits_most(hub):
    finding = hub.post(WORKER, {"type": "finding", "title": "p underflows", "body": "log(0) in the loss."})
    long = "@admin " + "The dataset path is gone. " * 30
    blocker = hub.post(WORKER, {"type": "blocker", "title": "No data", "body": long})
    for number in range(11):
        hub.post(WORKER, {"type": "question", "title": f"Q{number}", "body": "@admin which loss?"})
    text = briefing(hub.crew)
    assert text.startswith(
        "# Goal\nFind the NaN\n\n# State\n- Status: running, wide, round 0.\n- Spend: $0 of $1, 0 of 10 GPU-hours.\n"
    )
    assert "\n# Your notes from your last wake\n(none: this is your first wake)\n" in text
    assert f"\n- #{finding} [finding] p underflows (worker-1)" in text  # new, and no scribe summed it up
    assert "\n# Waiting for your decision: 12 items, most important first\n\n## Item [2], about #" in text
    assert "\n- [2] blocker, stakes 3: worker-1: No data\n" in text
    start = long[: long.rfind(" ", 0, 601)]  # a long post: its start, at the end of a word, and where the rest is
    assert f"\n#{blocker} by worker-1, its start (read_post shows it whole):\n    {start} ...\n" in text
    assert "\n- [13] mention, stakes 2: worker-1: Q10\n" in text and "more wait" not in text  # every item
    assert text.index("# Waiting for your decision") < text.index("# Your notes from your last wake")  # first
    hub.set_notes(ADMIN, "Wait for the review of #12.")
    asked = hub.board.message("admin", "worker-1", "Which loss?")
    answer = hub.message(WORKER, {"to": "admin", "body": "The focal loss.\nAt epoch 3."})
    [item] = [item for item in hub.board.inbox("admin") if item["kind"] == "message"]  # in its inbox, as an item
    assert item["subject"] == f"#{answer} from worker-1, answering your #{asked}: The focal loss. At epoch 3."
    text = briefing(hub.crew)
    assert "\n# Your notes from your last wake\nWait for the review of #12.\n" in text
    assert "\n# Your crew\nRoom to hire: " in text and f"\n\n{admin_module.MAKE_UP}\n\n" in text  # at every wake
    hub.board.set("crew", json.dumps({"mode": "explicit"}))
    assert admin_module.MAKE_UP not in briefing(hub.crew)  # but where the user picked the agents: it hires none
    hub.board.set("crew", "")
    hub.crew.hire("admin", "clerk", "small")
    text = briefing(hub.crew)
    assert "\nThe crew: 2 agents, 0 at work and 2 idle. The crew tool shows what each one works on.\n" in text
    assert "\n- 1 worker on m\n  idle: worker-1 (score 0)\n- 1 clerk on small\n  idle: clerk-1 (score 0)" in text


def test_the_scribe_sums_up_what_the_agents_wrote_and_the_hubs_facts_stay(hub):
    question = hub.post(WORKER, {"type": "question", "title": "Which loss?", "body": "@admin the focal one?\nOr BCE?"})
    finding = hub.post(WORKER, {"type": "finding", "title": "p underflows", "body": "log(0) in the loss."})
    user = hub.post(Actor("jang", "user"), {"type": "question", "title": "Stop at ten", "body": "Ten epochs."})
    detail, covers = admin_module.briefing_task(hub.crew)
    assert detail.startswith(admin_module.BRIEF_HEAD)
    assert f"\n#{question} by worker-1:\n    @admin the focal one?\n    Or BCE?\n" in detail  # whole, line by line
    assert f"\n#{user} by jang:\n    Ten epochs." in detail and f"\n- #{finding} [finding] p underflows" in detail
    assert sorted(covers) == [question, finding]  # the texts of the agents, not the user's
    hub.board.set("brief_note", "The focal loss is asked in #1.")
    hub.board.set("brief_covers", json.dumps(covers))
    text = briefing(hub.crew)
    assert "\n# The scribe's summary of what the agents wrote\nThe focal loss is asked in #1.\n" in text
    assert "Or BCE?" not in text and "p underflows" not in text  # summed up
    assert f"\n- [2] mention, stakes 2: worker-1: Which loss?\n#{question} [question] Which loss? (worker-1)\n" in text
    assert f"\n#{user} by jang:\n    Ten epochs.\n" in text  # the user's own words, as they are
    later = hub.post(WORKER, {"type": "finding", "title": "Not the loss", "body": "The data.", "reply_to": question})
    assert f"\n- #{later} [finding] Not the loss (worker-1)" in briefing(hub.crew)  # newer than the summary
    hub.board.set("brief_note", "")
    assert "Or BCE?" in briefing(hub.crew)  # no summary: the texts, whole


def test_the_design_is_in_every_briefing_and_the_hub_says_when_most_of_the_crew_shares_a_role(hub):
    none = "\n# Your design of the swarm\n(none yet: record it with design, before you hire)\n"
    assert none in briefing(hub.crew)
    tools = AdminTools(Direct(hub, ADMIN))
    assert tools.call("design", json.dumps({"text": "Two parts.\nA role for each."})).startswith(
        "The design is recorded"
    )
    text = briefing(hub.crew)
    assert "\n# Your design of the swarm\nTwo parts.\nA role for each.\n" in text and none not in text
    assert hub.board.events("swarm")[0]["reason"] == "Designed the swarm."
    hub.crew.hire("admin", "worker", "m", count=2)
    assert hub.crew.one_role() == ""  # three workers: a small crew may share a role
    said = tools.call("hire", json.dumps({"role": "writer", "model": "m", "count": 6, "like": "worker", "prompt": "x"}))
    line = "6 of the 9 agents that do work share one role, writer: a role that most of the crew shares is a generic"
    assert said.startswith("Hired writer-1, ") and line in said  # said at once, in the wake that hired them
    assert f"\n\n{hub.crew.one_role()}\n\n" in briefing(hub.crew) and line in hub.crew.one_role()
    for number in range(1, 5):
        hub.retire(ADMIN, f"writer-{number}", "Split")
    tools.call("hire", json.dumps({"role": "checker", "model": "m", "count": 3, "like": "worker", "prompt": "y"}))
    assert hub.crew.one_role() == ""  # no role has most of them now
    hub.board.set("crew", json.dumps({"mode": "explicit"}))
    assert "# Your design of the swarm" in briefing(hub.crew)  # a design that is there shows, also for a picked crew


def test_a_subforum_without_a_time_limit_never_closes_by_itself_and_one_with_closes_past_its_limit(hub, monkeypatch):
    started = float(hub.board.get("created"))
    monkeypatch.setattr(lifecycle.time, "time", lambda: started + 30 * 24 * 3600)  # a month on, without a limit
    hub.check_limit()
    assert not hub.stopping
    hub.set_time("jang", 240, 80)
    monkeypatch.setattr(lifecycle.time, "time", lambda: started + (240 + lifecycle.OVER_GRACE - 1) * 60)
    hub.check_limit()
    assert not hub.stopping  # the Admin has OVER_GRACE minutes past the limit to write its report and stop
    hub.board.set("status", "paused")
    monkeypatch.setattr(lifecycle.time, "time", lambda: started + (240 + lifecycle.OVER_GRACE) * 60)
    hub.check_limit()
    assert hub.stopping  # paused or not
    assert any("past its time limit of 240 minutes" in event["reason"] for event in hub.board.events())


def test_the_admin_knows_its_time_left_and_wakes_to_wrap_up_and_when_the_time_is_up(hub, monkeypatch):
    assert "\n- Time: " in briefing(hub.crew)
    assert (
        "No time limit: wrap up as soon as the goal is met, and stop the swarm once the final report is written, as "
        "nothing else closes it." in briefing(hub.crew)
    )
    hub.set_time("jang", 240, 80)
    started = float(hub.board.get("created"))
    found = lifecycle.time_left(hub.board, now=started + 108 * 60)
    assert (found["phase"], round(found["left"]), round(found["left_percent"]), round(found["wrap_in"])) == (
        "plan", 132, 55, 84
    )  # fmt: skip
    assert lifecycle.time_text(found) == (
        "132 of 240 minutes left (55% of the time limit), the most the swarm may take: wrap up as soon as the goal is "
        "met, and at the latest from 80% of it used, in 84 minutes."
    )
    wrap = lifecycle.time_left(hub.board, now=started + 210 * 60)
    assert (
        lifecycle.time_text(wrap)
        == "30 of 240 minutes left (12% of the time limit). Wrap up now: 80% of the time limit is used."
    )
    over = lifecycle.time_text(lifecycle.time_left(hub.board, now=started + 255 * 60))
    assert over.startswith("the time limit of 240 minutes is over, by 15 minutes: write the final report with write")
    hub.check_time()
    assert [item for item in hub.board.inbox("admin") if item["kind"] == "time"] == []  # in time: nothing to say
    assert (
        "\n- Time: 240 of 240 minutes left (100% of the time limit), the most the swarm may take: wrap up as soon "
        in (briefing(hub.crew))
    )
    hub.board.set("created", str(time.time() - 200 * 60))  # 200 of 240 minutes are used
    monkeypatch.setattr(hub, "meter", lambda: None)
    hub.tick()  # each round of the hub checks the time
    assert [item["kind"] for item in hub.board.inbox("admin")].count("time") == 1
    hub.check_time()
    [item] = [item for item in hub.board.inbox("admin") if item["kind"] == "time"]  # once
    assert item["stakes"] == 3 and item["subject"].startswith("80% of the time limit is used: 40 of 240 minutes left")
    assert "Wrap up now: start no new part of the work" in item["subject"]
    assert "write the final report with write_report, and stop the swarm as soon as it is written" in item["subject"]
    hub.board.set("created", str(time.time() - 250 * 60))
    hub.check_time()
    told = [item for item in hub.board.inbox("admin") if item["kind"] == "time"]
    assert len(told) == 2 and told[-1]["subject"].startswith("The time is up: the time limit of 240 minutes is over")
    hub.set_time("jang", 300, None)  # a master gives it more time: the Admin hears of the new limit as of the old
    hub.check_time()
    assert len([item for item in hub.board.inbox("admin") if item["kind"] == "time"]) == 3
    with pytest.raises(BoardError, match="must not be negative"):
        hub.set_time("jang", -1, None)


def test_items_about_one_post_show_it_once(hub):
    hub.crew.hire("admin", "worker", "m")
    conclusion = hub.post(WORKER, {"type": "conclusion", "title": "x is 2", "body": "calc.py sets x = 2."})
    review = hub.board.post(
        "worker-2", "review", "Ask the Admin", "Two fixes.\n\nPick one.", reply_to=conclusion, review="flag"
    )
    hub.board.raise_item("admin", "conclusion", f"worker-2 passes #{conclusion} to you", stakes=2, post=conclusion)
    text = briefing(hub.crew)
    ids = [item["id"] for item in hub.board.inbox("admin") if item["post"] == conclusion]
    assert len(ids) == 2 and f"\n## Items [{ids[0]}], [{ids[1]}], about #{conclusion}\n" in text
    assert f"\nReview #{review}, flag by worker-2 on m: Ask the Admin\n" in text
    assert (
        text.count("calc.py sets x = 2.") == 1
        and f"\n#{review} by worker-2:\n    Two fixes.\n\n    Pick one.\n" in text
    )


def test_nothing_of_the_briefing_is_cut_but_a_long_goal_after_the_first_wake_which_reads_all_it_may_hire(hub, tmp_path):
    goal = "Write the talk. " + "Each frame makes one point. " * 200  # most of what the briefing may hold
    hub.set_goal(ADMIN, goal)
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin where is it?"})
    hub.board.set("brief_note", "The blocker first. " * 600)
    text = briefing(hub.crew)
    assert len(text) > 15000 and text.startswith(f"# Goal\n{goal}\n\n# State\n- Status: running")  # in full
    assert "The blocker first. " * 600 in text and "is cut" not in text
    assert "# Waiting for your decision: 1 item, most important first" in text
    assert "Roles you may hire" not in text  # it has a crew
    top = f"- The crew works on {tmp_path}: at its top "  # at the first wake: is what the goal builds on there?
    assert top in text and "config.yaml" in text.split(top)[1].split("\n")[0]
    assert text.split(top)[1].split("\n")[0].endswith(". The files tool lists its folders.")
    hub.retire(ADMIN, "worker-1", "The work is over")
    text = briefing(hub.crew)
    listing = hub.crew.describe(roles=True, grouped=True)
    assert listing.startswith("Roles you may hire") and "\n# Your crew\nRoom to hire: " in text
    assert listing in text and listing.endswith("\nThe crew: no agent yet.")  # all of it, for the Admin that hires
    hub.set_notes(ADMIN, "The crew is hired.")
    assert "The crew works on" not in briefing(hub.crew)  # the ground is of the first wake
    assert briefing(hub.crew).startswith(f"# Goal\n{goal}\n\n# State")  # a goal of a few pages stays whole
    hub.set_goal(ADMIN, "Sum up the day. " + "A meeting of the day, with its talks. " * 400)
    head = hub.board.get("goal")[: hub.crew.settings.admin_body_chars]
    told = f"# Goal\n{head} ... (the whole goal: read_post #{hub.board.get('goal_post')})\n\n# State"
    assert briefing(hub.crew).startswith(told)  # a longer one, read whole at the first wake: its head at later ones


def test_the_admin_wakes_at_once_for_high_stakes_and_waits_for_the_rest(hub):
    assert not hub.desk.due(hub.desk.waiting())
    task = hub.board.add_task("admin", "Find the batch", role="worker")
    hub.board.update_task(task, status="working", assignee="worker-1")  # the swarm is at work
    hub.post(WORKER, {"type": "question", "title": "Which loss?", "body": "@admin the focal one?"})
    assert not hub.desk.due(hub.desk.waiting())  # it waits, to handle several in one wake
    age(hub, 21)
    assert hub.desk.due(hub.desk.waiting())
    hub.board.set("admin_handled", str(time.time()))
    assert hub.desk.waiting() == []  # handled at the last wake, though still open
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    assert hub.desk.due(hub.desk.waiting())  # a blocker wakes it at once
    for _ in range(20):
        hub.board.log("wake", "hub", "swarm", "The Admin wakes.")
    assert hub.desk.due(hub.desk.waiting())  # however many wakes the hour had
    hub.board.record_usage("admin", "claude", "admin", usd=1.0)
    assert not hub.desk.due(hub.desk.waiting())  # at the cap, more money is the user's decision
    hub.board.set("admin_mode", "manual")
    hub.board.set("budget_usd", "5")
    hub.desk.tick()
    assert not hub.desk.awake  # you are the Admin


def test_ten_items_unread_wake_the_admin_at_once_however_recent(hub):
    task = hub.board.add_task("admin", "Find the batch", role="worker")
    hub.board.update_task(task, status="working", assignee="worker-1")  # the swarm is at work: no hurry
    for number in range(9):
        hub.post(WORKER, {"type": "question", "title": f"Q{number}", "body": "@admin which loss?"})
    assert len(hub.desk.waiting()) == 9 and not hub.desk.due(hub.desk.waiting())  # they wait, for one wake
    hub.post(WORKER, {"type": "question", "title": "Q9", "body": "@admin which loss?"})
    assert hub.desk.due(hub.desk.waiting())  # the tenth wakes it at once
    hub.board.set("admin_handled", str(time.time()))
    assert not hub.desk.due(hub.desk.waiting())  # read at its last wake, though still open: none is unread


def test_each_model_of_the_admin_wakes_at_its_own_effort(hub, monkeypatch):
    orders = []
    monkeypatch.setattr(admin_module, "write_private", lambda path, text, *mode: orders.append(json.loads(text)))
    monkeypatch.setattr(hub.crew.executor, "start", lambda *args, **kwargs: None)
    hub.config.crew.admin = DeskModels(["claude", "big"], effort="low", efforts={"big": "max"})
    hub.desk.wake([{"kind": "question"}])
    hub.desk.wake([{"kind": "report"}])  # high stakes: its last model
    hub.config.crew.admin = DeskModels(["claude", "big"])
    hub.desk.wake([{"kind": "report"}])
    assert [(order["model"], order["effort"]) for order in orders] == [
        ("claude", "low"), ("big", "max"), ("big", "high")  # its own effort, else the Admin's, else the model's
    ]  # fmt: skip
    models = hub.config.models
    crew = parse_crew({"admin": {"models": ["claude", "big"], "efforts": {"big": "xhigh", "claude": ""}}}, models)
    assert crew.admin.efforts == {"big": "xhigh"} and crew.admin.effort_of("claude") is None
    with pytest.raises(ValueError, match="does not wake on"):
        parse_crew({"admin": {"models": ["claude"], "efforts": {"big": "max"}}}, models)
    with pytest.raises(ValueError, match="does not suit m"):
        parse_crew({"admin": {"models": ["claude", "m"], "efforts": {"m": "max"}}}, models)  # a local model's
    assert desk_text({"models": ["claude", "big"], "effort": "low", "efforts": {"big": "max"}}) == (
        "claude at effort low, then big at effort max"
    )
    assert desk_text({"models": ["claude"]}) == "claude" and desk_text(None) == "nothing"


def test_a_swarm_with_nothing_at_work_wakes_its_admin_at_once(hub):
    hub.post(WORKER, {"type": "question", "title": "Which loss?", "body": "@admin the focal one?"})
    assert hub.desk.stalled() and hub.desk.due(hub.desk.waiting())  # it waits for the Admin alone: no 20 minutes
    task = hub.board.add_task("admin", "Find the batch", role="worker")
    hub.board.update_task(task, status="working", assignee="worker-1")
    assert not hub.desk.stalled() and not hub.desk.due(hub.desk.waiting())
    brief = hub.board.add_task("hub", "Brief the Admin", role="clerk", kind="brief")
    hub.board.update_task(task, status="review")
    hub.board.update_task(brief, status="working", assignee="clerk-1")
    assert hub.desk.stalled()  # a briefing is no work the swarm waits for, nor a conclusion in review


def test_the_clerk_sums_up_what_the_agents_wrote_before_a_wake(hub):
    hub.crew.hire("admin", "clerk", "small")
    question = hub.post(WORKER, {"type": "question", "title": "Which loss?", "body": "@admin the focal one?"})
    age(hub, 21)
    assert not hub.desk.briefed()
    brief = hub.board.get_task(int(hub.board.get("brief_task")))
    assert (brief["kind"], brief["role"], brief["priority"], brief["title"]) == ("brief", "clerk", 1, "Brief the Admin")
    assert f"\n- [2] mention, stakes 2: worker-1: Which loss?\n#{question} [question] Which loss?" in brief["detail"]
    assert f"\n#{question} by worker-1:\n    @admin the focal one?" in brief["detail"]
    assert json.loads(hub.board.get("brief_covers")) == [question]
    assert not hub.desk.briefed()  # the Clerk is on it
    hub.board.update_task(brief["id"], status="working", assignee="clerk-1")  # as if its process had started
    clerk = Actor("clerk-1", "staff")
    summary = "One question, #1. " * 700  # whole, however long
    answer = hub.crew.report(clerk, {"task": brief["id"], "outcome": "done", "body": summary}, hub.post)
    assert answer == {"post": None, "status": "done"}  # for the Admin, not for the board
    assert hub.board.get("brief_note") == summary.strip()
    assert hub.desk.briefed()
    hub.desk.wake(hub.desk.waiting())
    hub.desk.join(10)
    run = json.loads((hub.directory / "runs" / f"{json.loads(hub.board.get('last_wake'))['run']}.json").read_text())
    said = run["messages"][1]["content"]
    assert f"# The scribe's summary of what the agents wrote\n{summary.strip()}" in said
    assert "the focal one?" not in said  # summed up
    assert (hub.board.get("brief_note"), hub.board.get("brief_covers"), hub.board.get("brief_task")) == ("", "", "")


def test_a_summary_the_clerk_does_not_finish_in_time_is_cancelled(hub):
    hub.crew.hire("admin", "clerk", "small")
    hub.post(WORKER, {"type": "question", "title": "Which loss?", "body": "@admin the focal one?"})
    age(hub, 21)
    assert not hub.desk.briefed()
    brief = int(hub.board.get("brief_task"))
    with hub.board._write() as db:
        db.execute("UPDATE tasks SET created = ? WHERE id = ?", (time.time() - 6 * 60, brief))
    assert hub.desk.briefed()  # the Clerk's 5 minutes are up
    hub.desk.wake(hub.desk.waiting())
    assert (hub.board.get_task(brief)["status"], hub.board.get("brief_task")) == ("cancelled", "")
    hub.desk.join(10)
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    assert not hub.desk.briefed() and hub.board.get("brief_task")  # a blocker is summed up first too
    hub.board.update_task(int(hub.board.get("brief_task")), status="done")
    hub.board.set("brief_task", "")
    for item in hub.board.inbox("admin"):
        hub.board.resolve(item["id"], "handled")
    hub.board.set("admin_handled", str(time.time()))
    hub.board.raise_item("admin", "hire", "2 ready tasks wait.", stakes=2)
    assert hub.desk.briefed() and hub.board.get("brief_task") == ""  # nothing of the agents to sum up


def test_a_subforum_without_a_cap_wakes_its_admin_on_the_cap_of_a_run(hub, tmp_path):
    hub.board.set("budget_usd", "0")  # no cap
    hub.board.record_usage("worker-1", "claude", "claude", usd=5.0)
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    assert hub.desk.due(hub.desk.waiting())  # no cap to stop it
    assert "Spend: $5 (no cap), " in briefing(hub.crew)
    hub.desk.tick()
    hub.desk.join(10)
    arguments = json.loads((tmp_path / "arguments.json").read_text())
    assert arguments[arguments.index("--max-budget-usd") + 1] == "0.5"  # claude.run_usd alone


def test_a_wake_without_a_cap_of_its_own_spends_what_is_left_of_its_subforums_budget(hub, tmp_path):
    hub.config.claude.run_usd = 0.0  # claude.run_usd: no cap of its own
    hub.board.set("budget_usd", "2")
    hub.board.record_usage("worker-1", "claude", "claude", usd=0.75)
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    hub.desk.tick()
    hub.desk.join(10)
    arguments = json.loads((tmp_path / "arguments.json").read_text())
    assert arguments[arguments.index("--max-budget-usd") + 1] == "1.25"  # what is left of the subforum's $2
    hub.board.set("budget_usd", "0")  # nor a subforum's cap: no cap at all
    hub.post(WORKER, {"type": "blocker", "title": "No data again", "body": "@admin"})
    hub.desk.tick()
    hub.desk.join(10)
    assert "--max-budget-usd" not in json.loads((tmp_path / "arguments.json").read_text())


def test_a_wake_is_a_fresh_claude_session_with_the_admins_tools(hub, tmp_path):
    challenged = hub.post(WORKER, {"type": "finding", "title": "Clamp p"})
    hub.board.raise_item("admin", "contested", "reviewer-1 challenges it", stakes=3, post=challenged)
    hub.board.record_usage("worker-1", "claude", "claude", usd=0.75)
    hub.desk.tick()
    hub.desk.join(10)
    arguments = json.loads((tmp_path / "arguments.json").read_text())
    assert arguments[arguments.index("--model") + 1] == "claude-big"  # a challenge is high stakes
    assert arguments[arguments.index("--effort") + 1] == "high"
    assert arguments[arguments.index("--max-budget-usd") + 1] == "0.25"  # what is left of the session's dollar
    assert arguments[arguments.index("--tools") + 1] == ""
    allowed = arguments[arguments.index("--allowedTools") + 1].split(",")
    assert allowed == [f"mcp__admin__{name}" for name in SPECS]
    mcp = Path(arguments[arguments.index("--mcp-config") + 1])
    assert stat.S_IMODE(mcp.stat().st_mode) == 0o600
    server = json.loads(mcp.read_text())["mcpServers"]["admin"]
    assert server["args"][-2:] == [str(hub.directory), "admin"]
    assert server["env"]["F9_AI_TOKEN"] == (hub.directory / "admin.token").read_text().strip()
    assert server["env"]["F9_AI_TOKEN"] not in arguments
    assert (tmp_path / "prompt.txt").read_text().startswith("Your briefing:\n\n# Goal\nFind the NaN\n")  # on its input
    assert not any("Your briefing" in argument for argument in arguments)
    last = json.loads(hub.board.get("last_wake"))
    assert (last["model"], last["status"], last["usd"], last["final"]) == ("big", "done", 0.0042, "main is in cli.py.")
    assert float(hub.board.get("admin_handled")) == pytest.approx(last["started"])
    tiers = {row["tier"]: row for row in hub.board.spend()["by_tier"]}
    assert (tiers["admin"]["usd"], tiers["admin"]["cached_tokens"]) == (0.0042, 12000)
    assert [event["kind"] for event in hub.board.events("swarm")][:1] == ["wake"]


def test_a_failed_wake_is_metered_and_tried_again_a_minute_later_then_twice_as_late(hub, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_END", "crash")
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    hub.desk.tick()
    hub.desk.join(10)
    assert json.loads(hub.board.get("last_wake"))["status"] == "error"
    assert hub.board.get("admin_handled") == ""
    assert "not logged in" in hub.board.events("swarm")[0]["reason"]
    assert float(hub.board.get("wake_retry")) == pytest.approx(time.time() + WAKE_RETRY, abs=5)
    assert not hub.desk.due(hub.desk.waiting())  # not at every round
    hub.board.set("wake_retry", str(time.time() - 1))
    assert hub.desk.due(hub.desk.waiting())  # the blocker still waits
    hub.desk.tick()
    hub.desk.join(10)
    assert float(hub.board.get("wake_retry")) == pytest.approx(time.time() + 2 * WAKE_RETRY, abs=5)
    hub.board.set("wake_failures", "9")
    hub.desk.put_off()
    assert float(hub.board.get("wake_retry")) == pytest.approx(time.time() + WAKE_RETRY_MAX, abs=5)
    monkeypatch.setenv("FAKE_CLAUDE_END", "success")
    hub.board.set("wake_retry", str(time.time() - 1))
    hub.desk.tick()
    hub.desk.join(10)
    assert json.loads(hub.board.get("last_wake"))["status"] == "done"
    assert (hub.board.get("wake_failures"), hub.board.get("wake_retry")) == ("", "")  # a wake that went well


def test_a_wake_at_the_usage_limit_of_its_login_tells_its_runner(hub, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_CLAUDE_END", "limit")
    monkeypatch.setenv("TMPDIR", str(tmp_path))  # the scratch its runner gives it
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    hub.desk.tick()
    hub.desk.join(10)
    last = json.loads(hub.board.get("last_wake"))
    assert last["status"] == "error" and "hit your limit" in last["final"]
    assert "The Claude login met its usage limit" in hub.board.events("swarm")[0]["reason"]
    assert (told(tmp_path)["window"], told(tmp_path)["resets"]) == ("five_hour", 1800000000)
    assert hub.desk.due(hub.desk.waiting())  # the blocker waits for the next wake, on a pledge if need be
    assert hub.board.get("wake_retry") == ""  # at the next round


def test_a_wake_pays_extra_usage_up_to_what_its_pool_gave_and_its_owners_login_counts_it(hub, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_CLAUDE_END", "overage")  # its second turn on extra usage: the 5 hours are spent
    monkeypatch.setenv("TMPDIR", str(tmp_path))  # the scratch its runner gives it
    monkeypatch.setattr(hub.crew.executor, "where", lambda key: "ann")  # its owner's runner, on their login
    monkeypatch.setenv(EXTRA_VARIABLE, "0")  # the pool gave it nothing to pay on top of the subscription
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    hub.desk.tick()
    hub.desk.join(10)
    assert json.loads(hub.board.get("last_wake"))["status"] == "error" and told(tmp_path)["extra"] is True
    assert hub.desk.due(hub.desk.waiting())  # the blocker waits for the next wake
    monkeypatch.setenv(EXTRA_VARIABLE, "1")
    hub.desk.tick()
    hub.desk.join(10)
    assert json.loads(hub.board.get("last_wake"))["status"] == "done"
    rows = hub.board._all("SELECT runner, extra_usd FROM usage WHERE actor = 'admin' ORDER BY id")
    assert [row["runner"] for row in rows] == ["ann", "ann"]  # its own wakes, on its owner's accounts
    assert rows[0]["extra_usd"] == 0 and rows[1]["extra_usd"] == pytest.approx((110 * 1.0 + 20 * 5.0) / 1e6)


def test_a_wake_that_met_the_usage_limit_ends_so_for_its_runner(tmp_path, monkeypatch):
    (tmp_path / "logs").mkdir()
    for limited, code in ((True, LIMIT_EXIT), (False, 0)):
        monkeypatch.setattr(
            wake_module, "wake", lambda directory, stamp, said=limited: {"status": "error", "limited": said}
        )
        assert wake_module.main([str(tmp_path), "1"]) == code
        assert json.loads((tmp_path / "logs" / "wake-1-result.json").read_text())["limited"] == limited


def test_the_admin_tools_act_through_the_hub_with_its_powers(running):
    hub, admin, directory = running
    tools = AdminTools(admin)
    worker = HubClient(admin.port, hub.board.add_actor("worker-1", "member", role="worker"))
    blocker = worker.post("/api/posts", {"type": "blocker", "title": "No data", "body": "@admin"})["id"]
    assert tools.call("inbox", "{}") == f"[1] stakes 3 blocker: worker-1: No data (post #{blocker})"
    assert tools.call("read_post", json.dumps({"post": blocker})) == f"#{blocker} [blocker] No data -- worker-1\n@admin"
    assert tools.call("close_item", json.dumps({"item": 1, "note": "Told it where the data is"})) == "Closed item 1."
    assert tools.call("inbox", "{}") == "Nothing waits."
    assert tools.call("close_item", json.dumps({"item": 1, "note": "again"})) == "Item 1 was closed already."
    assert tools.call("close_item", json.dumps({"item": 9, "note": "x"})) == "Error: No inbox item 9."
    assert tools.call("notes", json.dumps({"text": "Check the clamp."})) == "Your notes are saved for your next wake."
    assert hub.board.get("admin_notes") == "Check the clamp."
    assert (
        tools.call("notes", json.dumps({"text": "x" * 2000})) == "Your notes are saved for your next wake."
    )  # longer than a post
    assert tools.call("notes", json.dumps({"text": "x" * 6001})).startswith("Error: The notes have 6001 characters")
    assert tools.call("notes", json.dumps({"text": "Check the clamp."})) == "Your notes are saved for your next wake."
    assert tools.call("checks", "{}").startswith("Check: none; the hub test-merges the work only. Set one with")
    assert tools.call("checks", json.dumps({"command": "make test"})).startswith("Check: `make test`")
    assert tools.call("closures", "{}") == "No review comments yet: register them with comments."
    table = tools.call("closures", json.dumps({"comments": [{"label": "EB1:M1", "text": "x must be two"}]}))
    assert "| EB1:M1 | x must be two | open | - | - |" in table
    assert tools.call("closures", json.dumps({"comments": [{"label": "EB1:M1", "text": "y"}]})).startswith(
        "Error: EB1:M1 is registered already"
    )
    assert (
        tools.call("add_task", json.dumps({"title": "Check the clamp", "detail": "Run 10 epochs"})) == "Added task t1."
    )
    assert tools.call("cancel_task", json.dumps({"task": "t1", "reason": "Not needed"})) == "Cancelled task t1."
    assert (
        tools.call("cancel_task", json.dumps({"task": 1, "reason": "again"})) == "Error: Task t1 is cancelled already."
    )
    posted = tools.call("post", json.dumps({"title": "Clamp first", "pin": True}))
    assert hub.board.get_post(int(posted.removeprefix("Posted #").rstrip(".")))["pinned"] == 1
    assert tools.call("set_budget", json.dumps({"usd": 3})) == (
        "Caps: $3 of Claude spend and 2 GPU-hours; the swarm is running."
    )
    assert tools.call("set_budget", json.dumps({"usd": 0, "gpu_hours": 0})) == "Caps: none; the swarm is running."
    assert tools.call("accept", json.dumps({"posts": [blocker], "reason": "ok"})) == (
        f"Error: Post {blocker} is not a conclusion."
    )
    assert tools.call("accept", "{").startswith("Error: arguments are not valid JSON")
    assert tools.call("accept", "{}").startswith("Error: wrong arguments for accept")
    assert tools.call("fly", "{}") == "Error: there is no tool fly."
    for path, data in (("/api/inbox/1/close", {"note": "mine"}), ("/api/notes", {"text": "mine"})):
        with pytest.raises(HubError, match="Only the Admin"):
            worker.post(path, data)
    viewer = HubClient(admin.port, (directory / "viewer.token").read_text())
    shown = viewer.get("/api/admin")
    assert (shown["mode"], shown["awake"], shown["last_wake"]) == ("headless", False, None)
    assert "# Your notes from your last wake\nCheck the clamp." in shown["briefing"]
    with pytest.raises(HubError, match="Only the Admin and the viewer"):
        worker.get("/api/admin")
    assert tools.call("stop_swarm", json.dumps({"reason": "done"})) == "The swarm stops. Reply with one line."


def test_a_wake_that_leaves_no_result_is_an_error_to_try_again(hub, monkeypatch):
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    hub.desk.tick()
    assert hub.desk.awake  # its process runs
    hub.desk.tick()
    assert hub.desk.awake and hub.board.get("last_wake") == ""
    hub.crew.executor._processes[WAKE].code = 1
    hub.desk.tick()  # takes it in; the next wake for the blocker tries again a minute later
    last = json.loads(hub.board.get("last_wake"))
    assert (last["status"], last["final"]) == ("error", "its process ended with code 1 and left no result")
    assert hub.board.get("admin_handled") == ""
    errors = [event["reason"] for event in hub.board.events("swarm") if event["kind"] == "error"]
    assert "left no result" in errors[0]


def test_a_wake_waits_for_the_machine_of_the_swarms_owner(hub, monkeypatch):
    monkeypatch.setattr(hub.crew.executor, "can_run", lambda: False)  # on the daemon: the owner's runner is away
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    hub.desk.tick()
    assert not hub.desk.awake and hub.board.get("last_wake") == ""
    assert [event["kind"] for event in hub.board.events("swarm")][:1] != ["wake"]


def test_a_wake_goes_to_a_pledge_of_its_model_when_the_owners_runner_cannot_run_it(hub, monkeypatch):
    started = []
    start = hub.crew.executor.start

    def owner_has_no_claude(key, module, args, env, log, model="", owner=False):
        if owner:
            raise RuntimeError("no `claude` command here")
        started.append((key, model))
        return start(key, module, args, env, log, model=model, owner=owner)

    monkeypatch.setattr(hub.crew.executor, "start", owner_has_no_claude)
    monkeypatch.setattr(hub.crew.executor, "where", lambda key: "bob")  # whose runner took it, on his pledge
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    hub.desk.tick()
    assert started == [(WAKE, "claude")] and hub.desk._wake is not None and hub.desk._wake[2] is False
    hub.desk.join(10)
    rows = hub.board._all("SELECT runner, usd FROM usage WHERE actor = 'admin'")
    assert [row["runner"] for row in rows] == ["bob"] and rows[0]["usd"] > 0  # his pledge paid the wake


def test_an_admin_on_a_local_or_cern_model_wakes_in_the_agents_loop_with_its_tools(hub, monkeypatch):
    stamp = "1.5"
    order = {
        "briefing": "1 blocker waits",
        "model": "m",
        "effort": None,
        "budget": 0.5,
        "config": str(hub.crew.config_file),
    }
    write_private(order_file(hub.directory, stamp), json.dumps(order))
    connected = []

    class Model:
        n_ctx = 32768
        turn = 0

        def chat(self, messages, tools, think=True, max_tokens=None):
            self.turn += 1
            if self.turn == 1:
                assert {"inbox", "accept", "post"} <= {tool["function"]["name"] for tool in tools}
                return Reply(tool_calls=[ToolCall("c1", "inbox", "{}")], prompt_tokens=400, completion_tokens=10)
            assert "No data" in messages[-1]["content"]  # what its inbox tool told it
            return Reply(content="The blocker needs data: asked the worker.", prompt_tokens=500, completion_tokens=8)

    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    monkeypatch.setattr(
        wake_module, "connect", lambda config, model, effort, run, store, out: connected.append(model) or Model()
    )
    monkeypatch.setattr(wake_module, "api_client", lambda directory, token: Direct(hub, ADMIN))
    monkeypatch.setenv("F9_AI_TOKEN", "the Admin's")
    result = wake_module.wake(hub.directory, stamp)
    assert connected == ["m"] and result["status"] == "done" and result["model"] == "m" and result["usd"] == 0
    assert result["final"] == "The blocker needs data: asked the worker." and result["input_tokens"] == 900


def test_a_wake_that_cannot_start_says_why_once_and_tries_again_later_not_at_every_round(hub, monkeypatch):
    tried = []

    def refused(*args, **kwargs):
        tried.append(kwargs.get("owner", False))
        raise RuntimeError("No runner can take a process on claude for the swarm now.")

    monkeypatch.setattr(hub.crew.executor, "start", refused)
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    hub.desk.tick()
    hub.desk.tick()
    assert tried == [True, False]  # its owner's runner, then a pledge, once: no briefing at every round
    failed = [event["reason"] for event in hub.board.events("swarm") if event["kind"] == "wake-failed"]
    no_runner = "No runner can take a process on claude for the swarm now."
    assert failed == [f"The Admin cannot wake on claude now: {no_runner} Nor on a pledge: {no_runner}"]
    assert not hub.desk.awake and hub.desk._wake is None
    hub.board.set("wake_retry", str(time.time() - 1))
    hub.desk.tick()
    assert tried == [True, False, True, False] and len(failed) == 1  # said once
    assert float(hub.board.get("wake_retry")) == pytest.approx(time.time() + 2 * WAKE_RETRY, abs=5)


def test_its_owner_or_a_master_wakes_the_admin_now_whatever_waits_but_not_past_its_cap(hub):
    hub.desk.ask_wake("jang")
    assert hub.board.get("wake_asked") == "jang"
    hub.desk.tick()  # at once: no item waits long enough, and no briefing is asked for first
    assert hub.desk.awake and hub.board.get("wake_asked") == "" and hub.board.get("brief_task") == ""
    wakes = [event["reason"] for event in hub.board.events("swarm") if event["kind"] == "wake"]
    assert wakes[0].startswith("The Admin wakes on claude for ") and wakes[0].endswith(", as jang asked.")
    with pytest.raises(BoardError, match="awake now"):
        hub.desk.ask_wake("jang")
    hub.desk.join(10)
    hub.board.set("budget_usd", str(hub.board.spend()["usd"]))  # at its cap
    with pytest.raises(BoardError, match="cap of dollars"):
        hub.desk.ask_wake("jang")
    hub.board.set("budget_usd", "0")
    hub.board.set("admin_mode", "manual")  # its owner's Claude Code plays the Admin, which no wake needs
    with pytest.raises(BoardError, match="give its seat back first"):
        hub.desk.ask_wake("jang")


def test_the_admin_lists_the_files_of_the_repository_to_see_what_the_goal_builds_on(running, tmp_path):
    hub, admin, _ = running
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "index.md").write_text("# The docs\n")
    tools = AdminTools(admin)
    top = tools.call("files", "{}")
    assert top.startswith("the top of the repository:\ndocs/\n") and "\nconfig.yaml (" in top  # folders first
    assert tools.call("files", json.dumps({"path": "docs"})) == "docs:\nindex.md (11 B)"
    assert tools.call("files", json.dumps({"path": "docs/index.md"})) == "docs/index.md: a file of 11 bytes."
    assert tools.call("files", json.dumps({"path": "sources"})) == "Error: The repository has no sources."
    outside = tools.call("files", json.dumps({"path": "../.."}))
    assert outside == "Error: ../.. is outside the repository the crew works on."
    worker = HubClient(admin.port, hub.board.add_actor("worker-9", "member", role="worker"))
    with pytest.raises(HubError, match="Only the Admin and the viewer list the files"):
        worker.get("/api/files")
    assert "files" in SPECS and "hold" in SPECS and "finding_checks" in SPECS


def test_the_manual_is_plain_and_starts_the_admin_on_a_wide_course():
    manual = admin_module.MANUAL
    assert "\\\n" not in manual  # its lines are joined
    parts = [manual.index(f"\n{name}\n") for name in ("How you work", "Your first wake", "Later wakes", "Rules")]
    assert parts == sorted(parts)  # how a wake goes, the start, the items, the rules
    steps = manual[parts[1] : parts[2]]
    for number, opening in enumerate(
        ("Check the ground.", "Set the check.", "Design the swarm.", "Hire the whole crew now, all that the",
         "Start everything that can start now.", "Pin the rules:", "Save your notes and reply"), 1,
    ):  # fmt: skip
        assert f"\n{number}. {opening}" in steps
    assert "their number has no limit" in steps and "two to five" not in manual.lower()
    assert "up to the room to hire that the briefing shows" in steps and "waves" not in manual
    assert "specialists tailored to the goal rather than generic workers" in steps  # those that do the work
    assert "what it is for, what it delivers and what it leaves to others" in steps  # as the architect's skill has it
    assert "record the design with design" in steps and "The hub hires no crew before the design" in steps
    assert "Give each kind of know-how the work takes a role of its own" in steps  # not one role for all the work
    assert "is a generic worker under another name: split it" in steps
    assert "with one owner for each deliverable" in steps and "Saving replaces them" in manual
    assert "Put the planners on Claude or another model that costs money, when the quota has one" in steps
    assert "in no subforum, each small, each with a name" in steps
    assert "Use hold only when nothing at all can be planned before a result is accepted." in steps
    assert "every wake gets them anew" in manual  # the dollars of a wake: no budget of the subforum
    assert "a time limit: the most it may take, not a time to fill" in manual  # a ceiling, not a target
    assert "Wrap up as soon as the goal is met, however much time is left" in manual
    assert "Time, money or agents left over are no reason to go on" in manual
    assert "and what done means: the results that meet the goal. When they are accepted, you wrap up." in steps
    later = manual[parts[2] : parts[3]]
    for kind in ("user", "conclusion, marked ready", "blocker, question, mention, message", "hire", "idle",
                 "failed, tools", "subforum", "check", "picked", "checkpoint", "time", "budget", "progress",
                 "done, report"):  # fmt: skip
        assert f"\n- {kind}: " in later  # what to do with each kind of item that waits
    assert "Never make up work to keep agents busy, nor to fill the time." in later
    assert "close it with close_subforum when its part of the goal is done" in later
    assert "cancel what the goal no longer needs with cancel_task" in later  # work that a failed task blocks
    for tool in ("design", "notes", "files", "checks", "finding_checks", "add_task", "open_subforum", "hold", "post", "close_item",
                 "accept", "read_post", "message", "approve_checkpoint", "write_report", "stop_swarm", "roles", "skills",
                 "make_skill",
                 "set_phase", "round", "overturn", "closures", "close_subforum", "cancel_task", "approve_plan",
                 "set_budget", "rewire", "graph_frontier", "graph_node", "plan"):  # fmt: skip
        assert tool in SPECS and re.search(rf"\b{tool}\b", manual), tool  # it names the tools it has, and no other


def test_every_admin_follows_the_one_manual_and_claude_sessions_outside_act_as_one_for_its_owner_alone(
    capsys, monkeypatch
):
    monkeypatch.setattr(forums, "current", lambda config: None)  # the swarm's manual, not that of your last subforum
    guide = (Path(__file__).resolve().parents[1] / "instructions" / "f9_ai.md").read_text()
    assert "You act for a subforum only when its owner, your user, asks you\nto: with the `swarm` tool" in guide
    assert "which opens one for them once they confirm it in a dialog it shows them" in guide
    assert "f9-ai talk NAME" in guide and "f9-ai hire" not in guide
    assert cli.main(["manual"]) == 0  # the manual every Admin follows, with its skills: no commands of an Admin
    out = capsys.readouterr().out
    assert out.startswith(admin_module.MANUAL) and "At the terminal" not in out
    config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")  # its skills give the Admin one
    told = wake_module.instructions(config)
    assert told == admin_module.manual_of(config) and guide not in told
    architect = config.skills["swarm-architect"]
    assert architect.agents == ["admin"] and f"swarm-architect: {architect.description}\n\n" in told
    assert architect.instructions in out  # the manual at the terminal has the Admin's skills too
    assert "design the swarm with them before you hire its crew" in told
