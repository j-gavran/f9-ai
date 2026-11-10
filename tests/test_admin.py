import json
import re
import stat
import time
from pathlib import Path

import pytest
from conftest import BASE
from test_long_runs import FakeProcess
from test_teamwork import Direct

from f9_swarm.agents.model import Reply, ToolCall
from f9_swarm.cli import main as cli
from f9_swarm.config import load_config, parse_crew
from f9_swarm.swarm import admin as admin_module
from f9_swarm.swarm import executor as executor_module
from f9_swarm.swarm import lifecycle
from f9_swarm.swarm import wake as wake_module
from f9_swarm.swarm.admin import SPECS, WAKE, AdminTools, briefing, order_file, write_private
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.client import HubClient, HubError
from f9_swarm.swarm.hub import Hub
from f9_swarm.swarm.powers import Actor
from f9_swarm.swarm.roles import DeskModels, desk_text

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
    """Return a hub, not serving, whose Admin wakes headless on the fake `claude`, with a worker and a Clerk."""
    command, _ = fake_claude
    path = config_file(
        models=MODELS,
        roles=ROLES,
        crew=CREW,
        claude={"command": str(command), "run_usd": 0.5},
        swarm={"dir": str(tmp_path / "swarms"), "admin_wait_minutes": 20, "admin_wakes_per_hour": 2},
    )
    config = load_config(path)
    directory = lifecycle.create(config.swarm, "Find the NaN", tmp_path, 1.0, 10.0)
    hub = Hub(config, directory, path)
    hub.board.set("status", "running")
    hub.set_goal(ADMIN, "Find the NaN")
    hub.crew.hire("admin", "worker", "m")
    hub.crew.hire("admin", "clerk", "small")
    yield hub
    hub.desk.join(10)
    hub.board.close()


def age(hub, minutes):
    """Make every inbox item `minutes` old."""
    with hub.board._write() as db:
        db.execute("UPDATE inbox SET created = ?", (time.time() - minutes * 60,))


def test_the_briefing_has_the_state_the_notes_and_what_waits_most(hub):
    finding = hub.post(WORKER, {"type": "finding", "title": "p underflows", "body": "log(0) in the loss."})
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin " + "The dataset path is gone. " * 30})
    for number in range(11):
        hub.post(WORKER, {"type": "question", "title": f"Q{number}", "body": "@admin which loss?"})
    text = briefing(hub.crew)
    assert text.startswith("Goal: Find the NaN\nStatus: running, wide, round 0. Spend: $0 of $1, 0 of 10 GPU-hours.")
    assert "Your notes from your last wake:\n(none: this is your first wake)" in text
    assert f"- #{finding} [finding] p underflows (worker-1)" in text  # new since the last wake, as no Clerk briefed
    assert (
        "Waiting for your decision: 12 item(s), most important first.\n- [2] stakes 3 blocker: worker-1: No data"
        in text
    )
    blocker = ("@admin " + "The dataset path is gone. " * 30)[:600]
    assert f"{blocker}... (read_post shows it whole)" in text  # a long post: its start, and where the rest is
    assert "- [13] stakes 2 mention: worker-1: Q10" in text and "more wait" not in text  # every item
    assert text.index("Waiting for your decision") < text.index("Your notes from your last wake")  # first
    hub.set_notes(ADMIN, "Wait for the review of #12.")
    hub.board.set("brief_note", "Only the blocker matters.")
    text = briefing(hub.crew)
    assert "Your notes from your last wake:\nWait for the review of #12." in text
    assert "The scribe's briefing:\nOnly the blocker matters." in text
    assert "p underflows" not in text  # the Clerk's briefing replaces the list of new posts
    asked = hub.board.message("admin", "worker-1", "Which loss?")
    answer = hub.message(WORKER, {"to": "admin", "body": "The focal loss.\nAt epoch 3."})
    [item] = [item for item in hub.board.inbox("admin") if item["kind"] == "message"]  # in its inbox, as an item
    assert item["subject"] == f"#{answer} from worker-1, answering your #{asked}: The focal loss. At epoch 3."
    hub.board.set("brief_note", "x" * 9000)
    text = briefing(hub.crew)
    assert "x" * 9000 in text and "is cut" not in text  # nothing is cut for the Admin


def test_nothing_of_the_briefing_is_cut_and_a_first_wake_reads_all_it_may_hire(hub, tmp_path):
    goal = "Write the talk. " + "Each frame makes one point. " * 200  # most of what the briefing may hold
    hub.set_goal(ADMIN, goal)
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin where is it?"})
    hub.board.set("brief_note", "The blocker first. " * 150)
    text = briefing(hub.crew)
    assert len(text) > 8000 and text.startswith(f"Goal: {goal}\nStatus: running")  # in full
    assert "Waiting for your decision: 1 item(s)" in text and "blocker: worker-1: No data" in text
    assert "is cut" not in text and "Roles you may hire" not in text  # it has a crew
    assert "\nThe crew: 2 agent(s), 0 at work and 2 idle. The crew tool shows what each one works on.\n" in text
    assert "\n- 1 worker(s) on m; idle: worker-1 (score 0)" in text  # a line per role and model
    assert "\nRoom to hire: " in text  # what the quota still has: the Admin hires all of it
    top = f"The crew works on {tmp_path}: at its top "  # at the first wake: is what the goal builds on there?
    assert top in text and "config.yaml" in text.split(top)[1].split("\n")[0]
    assert text.split(top)[1].split("\n")[0].endswith(". The files tool lists its folders.")
    for name in ("worker-1", "clerk-1"):
        hub.retire(ADMIN, name, "The work is over")
    hub.board.set("brief_note", "x" * 9000)
    text = briefing(hub.crew)
    listing = hub.crew.describe(roles=True, grouped=True)
    assert listing.startswith("Roles you may hire") and listing in text  # all of it, for the Admin that hires
    assert listing.endswith("\nThe crew: no agent yet.")
    assert "x" * 9000 in text and "is cut" not in text
    hub.set_notes(ADMIN, "The crew is hired.")
    assert "The crew works on" not in briefing(hub.crew)  # the ground is of the first wake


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
    for _ in range(2):
        hub.board.log("wake", "hub", "swarm", "The Admin wakes.")
    assert not hub.desk.due(hub.desk.waiting())  # two wakes an hour at most
    with hub.board._write() as db:
        db.execute("UPDATE events SET created = ?", (time.time() - 3700,))
    assert hub.desk.due(hub.desk.waiting())
    hub.board.record_usage("admin", "claude", "admin", usd=1.0)
    assert not hub.desk.due(hub.desk.waiting())  # at the cap, more money is the user's decision
    hub.board.set("admin_mode", "manual")
    hub.board.set("budget_usd", "5")
    hub.desk.tick()
    assert not hub.desk.awake  # you are the Admin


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


def test_the_clerk_briefs_the_admin_before_a_wake(hub):
    question = hub.post(WORKER, {"type": "question", "title": "Which loss?", "body": "@admin the focal one?"})
    age(hub, 21)
    waiting = hub.desk.waiting()
    assert not hub.desk.briefed(waiting)
    brief = hub.board.get_task(int(hub.board.get("brief_task")))
    assert (brief["kind"], brief["role"], brief["priority"], brief["title"]) == ("brief", "clerk", 1, "Brief the Admin")
    assert f"- [2] stakes 2 mention: worker-1: Which loss? (post #{question})" in brief["detail"]
    assert f"- #{question} [question] Which loss? (worker-1)" in brief["detail"]
    assert not hub.desk.briefed(waiting)  # the Clerk is on it
    hub.board.update_task(brief["id"], status="working", assignee="clerk-1")  # as if its process had started
    clerk = Actor("clerk-1", "staff")
    answer = hub.crew.report(clerk, {"task": brief["id"], "outcome": "done", "body": "One question, #2."}, hub.post)
    assert answer == {"post": None, "status": "done"}  # for the Admin, not for the board
    assert hub.board.get("brief_note") == "One question, #2."
    assert hub.desk.briefed(waiting)
    hub.desk.wake(waiting)
    hub.desk.join(10)
    run = json.loads((hub.directory / "runs" / f"{json.loads(hub.board.get('last_wake'))['run']}.json").read_text())
    assert "The scribe's briefing:\nOne question, #2." in run["messages"][1]["content"]
    assert (hub.board.get("brief_note"), hub.board.get("brief_task")) == ("", "")


def test_a_briefing_the_clerk_does_not_finish_in_time_is_cancelled(hub):
    hub.post(WORKER, {"type": "question", "title": "Which loss?", "body": "@admin the focal one?"})
    age(hub, 21)
    waiting = hub.desk.waiting()
    assert not hub.desk.briefed(waiting)
    brief = int(hub.board.get("brief_task"))
    with hub.board._write() as db:
        db.execute("UPDATE tasks SET created = ? WHERE id = ?", (time.time() - 6 * 60, brief))
    assert hub.desk.briefed(waiting)  # the Clerk's 5 minutes are up
    hub.desk.wake(waiting)
    assert (hub.board.get_task(brief)["status"], hub.board.get("brief_task")) == ("cancelled", "")
    hub.desk.join(10)
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    assert hub.desk.briefed(hub.desk.waiting())  # a blocker does not wait for the Clerk
    assert hub.board.get("brief_task") == ""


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
    assert server["env"]["F9_SWARM_TOKEN"] == (hub.directory / "admin.token").read_text().strip()
    assert server["env"]["F9_SWARM_TOKEN"] not in arguments
    assert arguments[-1].startswith("Your briefing:\n\nGoal: Find the NaN")
    last = json.loads(hub.board.get("last_wake"))
    assert (last["model"], last["status"], last["usd"], last["final"]) == ("big", "done", 0.0042, "main is in cli.py.")
    assert float(hub.board.get("admin_handled")) == pytest.approx(last["started"])
    tiers = {row["tier"]: row for row in hub.board.spend()["by_tier"]}
    assert (tiers["admin"]["usd"], tiers["admin"]["cached_tokens"]) == (0.0042, 12000)
    assert [event["kind"] for event in hub.board.events("swarm")][:1] == ["wake"]


def test_a_failed_wake_is_metered_and_tried_again(hub, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_END", "crash")
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    hub.desk.tick()
    hub.desk.join(10)
    assert json.loads(hub.board.get("last_wake"))["status"] == "error"
    assert hub.board.get("admin_handled") == ""
    assert "not logged in" in hub.board.events("swarm")[0]["reason"]
    assert hub.desk.due(hub.desk.waiting())  # the blocker still waits, within the quota of wakes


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
    assert "Your notes from your last wake:\nCheck the clamp." in shown["briefing"]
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
    hub.desk.tick()  # takes it in, and wakes the Admin again for the blocker, within the quota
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
    assert hub.board.spent_by("bob", 0) > 0  # his pledge paid the wake, and counts it in his day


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
    monkeypatch.setenv("F9_SWARM_TOKEN", "the Admin's")
    result = wake_module.wake(hub.directory, stamp)
    assert connected == ["m"] and result["status"] == "done" and result["model"] == "m" and result["usd"] == 0
    assert result["final"] == "The blocker needs data: asked the worker." and result["input_tokens"] == 900


def test_a_wake_that_cannot_start_says_why_once_and_the_round_goes_on(hub, monkeypatch):
    def refused(*args, **kwargs):
        raise RuntimeError("No runner can take a process on claude for the swarm now.")

    monkeypatch.setattr(hub.crew.executor, "start", refused)
    hub.post(WORKER, {"type": "blocker", "title": "No data", "body": "@admin"})
    hub.desk.tick()
    hub.desk.tick()
    failed = [event["reason"] for event in hub.board.events("swarm") if event["kind"] == "wake-failed"]
    no_runner = "No runner can take a process on claude for the swarm now."
    assert failed == [f"The Admin cannot wake on claude now: {no_runner} Nor on a pledge: {no_runner}"]
    assert not hub.desk.awake and hub.desk._wake is None
    assert hub.desk.wakes_last_hour() == 0  # a wake that never started takes none of the wakes of an hour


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
    hub.board.set("admin_mode", "manual")
    with pytest.raises(BoardError, match="no Admin of its own"):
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


def test_the_manual_is_short_and_plain_and_starts_the_admin_on_a_wide_course():
    manual = admin_module.MANUAL
    assert len(manual) < 9000 and "\\\n" not in manual  # half of what it was, and its lines are joined
    parts = [manual.index(f"\n{name}\n") for name in ("How you work", "Your first wake", "Later wakes", "Rules")]
    assert parts == sorted(parts)  # how a wake goes, the start, the items, the rules
    steps = manual[parts[1] : parts[2]]
    for number, opening in enumerate(
        ("Check the ground.", "Set the check.", "Split the goal into areas.", "Hire the whole crew now, all that the",
         "Start everything that can start now.", "Pin the rules:", "Save your notes and reply"), 1,
    ):  # fmt: skip
        assert f"\n{number}. {opening}" in steps
    assert "their number has no limit" in steps and "two to five" not in manual.lower()
    assert "up to the room to hire that the briefing shows" in steps and "waves" not in manual
    assert "in no subforum, each small, each with a name" in steps
    assert "Use hold only when nothing at all can be planned before a result is accepted." in steps
    assert "every wake gets them anew" in manual  # the dollars of a wake: no budget of the subforum
    later = manual[parts[2] : parts[3]]
    for kind in ("user", "conclusion, marked ready", "blocker, question, mention, message", "hire", "idle",
                 "failed, tools", "subforum", "check", "picked", "checkpoint", "budget", "progress", "done, report"):  # fmt: skip
        assert f"\n- {kind}: " in later  # what to do with each kind of item that waits
    for tool in ("notes", "files", "checks", "finding_checks", "add_task", "open_subforum", "hold", "post", "close_item",
                 "accept", "read_post", "message", "approve_checkpoint", "draft_report", "sign_off", "stop_swarm",
                 "set_phase", "round", "overturn", "closures", "close_subforum"):  # fmt: skip
        assert tool in SPECS and re.search(rf"\b{tool}\b", manual), tool  # it names the tools it has, and no other


def test_the_guide_sends_every_admin_to_the_one_manual(capsys):
    guide = wake_module.GUIDE.read_text()
    assert "`f9-swarm manual` prints it" in guide and "in waves" not in guide and "idle agent is waste" not in guide
    assert cli.main(["manual"]) == 0  # for an Admin at the terminal: the same manual, and its commands
    out = capsys.readouterr().out
    assert out.startswith(admin_module.MANUAL) and "\nAt the terminal\n" in out
    assert "add_task: `f9-swarm task`" in out and "open_subforum: `f9-swarm subforum`" in out
    told = wake_module.instructions()
    assert told.startswith(admin_module.MANUAL) and "Follow your manual above" in told and guide in told
