import getpass
import stat
import threading
import time
from pathlib import Path

import httpx
import pytest

from f9_ai.compute import hosts
from f9_ai.compute.hosts import HostState, ServerState
from f9_ai.config import load_config
from f9_ai.swarm import lifecycle
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.hub import LIST_DETAIL, Hub


def member(hub: Hub, admin: HubClient, name: str = "worker-1", rank: str = "member") -> HubClient:
    return HubClient(admin.port, hub.board.add_actor(name, rank, role="worker"))


def test_the_goal_is_pinned_and_the_state_reported(running):
    _, admin, _ = running
    state = admin.get("/api/state")
    assert (state["status"], state["goal"]["type"], state["goal"]["pinned"]) == ("running", "goal", 1)
    assert (state["budget_usd"], state["budget_gpu_hours"]) == (1.0, 2.0)
    assert admin.get("/api/threads")["threads"][0]["id"] == state["goal"]["id"]


def test_the_board_lists_the_threads_of_a_tag_and_counts_the_threads_of_each(running):
    hub, admin, _ = running
    worker = member(hub, admin)
    found = worker.post("/api/posts", {"type": "finding", "title": "Loss is NaN", "body": "In epoch 3."})["id"]
    worker.post("/api/posts", {"type": "question", "title": "Which seed?"})
    worker.post("/api/posts", {"type": "finding", "title": "A second finding"})
    worker.post("/api/posts", {"type": "finding", "title": "A reply", "reply_to": found})  # not a thread
    board = admin.get("/api/threads")
    assert board["types"] == {"finding": 2, "goal": 1, "question": 1}  # the threads of every tag
    assert len(board["threads"]) == 4 and all("body" not in thread for thread in board["threads"])  # titles alone
    tagged = admin.get("/api/threads", type="finding")
    assert [thread["title"] for thread in tagged["threads"]] == ["Loss is NaN", "A second finding"]  # the latest active
    assert tagged["types"] == board["types"]  # every tag still counted, to pick another
    assert admin.get("/api/threads", type="conclusion")["threads"] == []


def test_a_conclusion_waits_for_the_admin_who_accepts_it_with_a_reason(running):
    hub, admin, _ = running
    worker = member(hub, admin)
    finding = worker.post("/api/posts", {"type": "finding", "title": "log(0) in the focal loss"})["id"]
    conclusion = worker.post("/api/posts", {"type": "conclusion", "title": "Clamp p", "refs": [finding]})["id"]
    inbox = admin.get("/api/inbox", tier="admin")
    assert [(item["kind"], item["post"]) for item in inbox] == [("conclusion", conclusion)]
    with pytest.raises(HubError, match="needs a reason"):
        admin.post("/api/decide", {"posts": [conclusion], "verdict": "accepted", "reason": " "})
    decision = admin.post("/api/decide", {"posts": [conclusion], "verdict": "accepted", "reason": "Verified"})
    assert admin.get(f"/api/posts/{conclusion}")["verdict"] == "accepted"
    thread = admin.get(f"/api/threads/{conclusion}")
    assert [post["id"] for post in thread] == [conclusion, *decision["decisions"]]
    assert thread[1]["type"] == "decision"
    assert admin.get("/api/log")[0]["kind"] == "accept"
    assert admin.get("/api/inbox", tier="admin") == []
    with pytest.raises(HubError, match="is not a conclusion"):
        admin.post("/api/decide", {"posts": [finding], "verdict": "rejected", "reason": "no"})


def test_powers_are_checked_on_every_call(running):
    hub, admin, directory = running
    worker = member(hub, admin)
    viewer = HubClient(admin.port, (directory / "viewer.token").read_text())
    for client, path, data, message in [
        (worker, "/api/posts", {"type": "goal", "title": "Mine now"}, "may post action"),
        (worker, "/api/tasks", {"title": "Do it"}, "Split only the task you work on"),
        (worker, "/api/decide", {"posts": [1], "verdict": "accepted", "reason": "x"}, "may not accept"),
        (worker, "/api/stop", {}, "may not stop"),
        (worker, "/api/messages", {"to": "all", "body": "hi"}, "may not nudge"),
        (viewer, "/api/posts", {"type": "finding", "title": "x"}, "may not post"),
        (HubClient(admin.port, "wrong"), "/api/posts", {}, "Unknown or expired token"),
    ]:
        with pytest.raises(HubError, match=message):
            client.post(path, data)
    with pytest.raises(HubError, match="Only the Admin reads its inbox"):
        worker.get("/api/inbox")
    staff = member(hub, admin, "dispatcher", "staff")
    task = staff.post("/api/tasks", {"title": "Find the NaN", "to": "worker-1"})["id"]
    assert admin.get("/api/tasks")[0] == {
        **admin.get("/api/tasks")[0],
        "id": task,
        "assignee": "worker-1",
        "status": "assigned",
    }
    briefing = "Item 1: the briefing of the Admin, whole. " * 500  # as the scribe's task holds it, 20 kB
    long = hub.board.add_task("hub", "Brief the Admin", briefing, role="worker")
    [listed] = [found for found in admin.get("/api/tasks") if found["id"] == long]
    assert listed["detail"].endswith(f"(cut at {LIST_DETAIL} characters)") and len(listed["detail"]) < LIST_DETAIL + 40
    assert admin.get(f"/api/tasks/{long}")["detail"] == briefing  # whole


def test_blockers_and_mentions_go_to_the_inbox(running):
    hub, admin, _ = running
    worker = member(hub, admin)
    worker.post("/api/posts", {"type": "blocker", "title": "No GPU free", "body": "@admin, may I use pc04?"})
    worker.post("/api/posts", {"type": "blocker", "title": "No data"})  # the crew helps first, see check_questions
    worker.post("/api/posts", {"type": "question", "title": "Which loss?", "body": "@admin, the focal one?"})
    worker.post("/api/posts", {"type": "question", "title": "To the scribe", "body": "mail@admin.example"})
    assert [(item["kind"], item["stakes"]) for item in admin.get("/api/inbox", tier="admin")] == [
        ("blocker", 3),
        ("mention", 2),
    ]


def test_a_low_score_holds_no_post_and_muting_silences(running):
    hub, admin, _ = running
    worker = member(hub, admin)
    hub.board.reward("reject", "admin", "worker-1", "Wrong", -20.0)
    shown = worker.post("/api/posts", {"type": "finding", "title": "Posted all the same"})["id"]
    assert worker.get(f"/api/threads/{shown}")[0]["state"] == "visible"  # a score holds nothing back
    with pytest.raises(HubError, match="The leaderboard is for the staff, the Admin and the user"):
        worker.get("/api/leaderboard")
    assert isinstance(admin.get("/api/leaderboard"), list)  # the Admin reads it
    hub.board.set_status("worker-1", "muted")
    with pytest.raises(HubError, match="is muted"):
        worker.post("/api/posts", {"type": "finding", "title": "Silenced"})


def test_the_caps_tell_the_admin_then_pause_the_swarm(running):
    hub, admin, _ = running
    hub.board.record_usage("admin", "opus", "admin", usd=0.85)
    hub.check_caps()
    hub.check_caps()  # told once
    assert [item["kind"] for item in admin.get("/api/inbox", tier="admin")] == ["budget"]
    assert admin.get("/api/state")["status"] == "running"
    hub.board.record_usage("admin", "opus", "admin", usd=0.2)
    hub.check_caps()
    assert admin.get("/api/state")["status"] == "paused"
    state = admin.post("/api/budget", {"budget_usd": 3.0})
    assert (state["status"], state["budget_usd"]) == ("running", 3.0)
    state = admin.post("/api/budget", {"budget_usd": 0, "budget_gpu_hours": 0})
    assert (state["budget_usd"], state["budget_gpu_hours"]) == (0.0, 0.0)  # no caps
    hub.board.record_usage("admin", "opus", "admin", usd=50.0)
    hub.check_caps()
    assert admin.get("/api/state")["status"] == "running"
    with pytest.raises(HubError, match="must not be negative, 0 for no cap"):
        admin.post("/api/budget", {"budget_gpu_hours": -1})


def test_the_website_needs_a_token(running):
    _, admin, directory = running
    viewer = (directory / "viewer.token").read_text()
    page = httpx.get(f"{admin.base}/", params={"token": viewer}, timeout=5)
    assert page.status_code == 200
    assert "{{" not in page.text
    assert httpx.get(f"{admin.base}/", timeout=5).status_code == 403
    assert ">F9 AI</a>" in page.text and 'rel="icon" href="data:image/svg+xml,' in page.text  # no request
    assert httpx.get(f"{admin.base}/elsewhere", params={"token": viewer}, timeout=5).status_code == 404


def test_stopping_archives_the_board_and_stops_its_own_servers_alone(running, tmp_path, monkeypatch):
    hub, admin, directory = running
    seen = HostState(
        servers={
            "m": ServerState(supervised=True, supervisor=getpass.getuser()),
            "small": ServerState(supervised=True, supervisor="bob"),
        }
    )  # its server of m on each pc, and bob's of small, which a probe sees too
    stopped = []
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: seen)
    monkeypatch.setattr(hosts.Server, "stop", lambda server: stopped.append((server.host.name, server.name)) or "")
    admin.post("/api/stop", {"reason": "done"})
    deadline = time.monotonic() + 10
    while (directory / "hub.json").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not (directory / "hub.json").exists()
    archive = hub.config.state_dir / "swarms" / f"{directory.name}.db"
    assert archive.is_file()
    assert stopped == [("a", "m"), ("b", "m")]  # bob's server stays for its own runs


def test_a_swarm_keeps_a_copy_of_its_crew_file_and_starts_without_agents(config_file, tmp_path, monkeypatch):
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="no ssh in tests"))
    crew = {"models": ["m", {"model": "claude", "agents": 1}]}
    path = config_file(roles={"worker": {}}, crew=crew, swarm={"dir": str(tmp_path / "swarms"), "refresh": 0.2})
    config = load_config(path)
    directory = lifecycle.create(config.swarm, "Find the NaN", tmp_path, 1.0, 2.0, config.files)
    (tmp_path / "crew.yaml").write_text("models: []\n")  # a later change of the file does not reach the swarm
    hub = Hub(load_config(path, lifecycle.files_of(directory)), directory, path)
    thread = threading.Thread(target=hub.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not (directory / "hub.json").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        admin = HubClient.admin(directory)
        admin.post("/api/goal", {"text": "Find the NaN"})
        assert admin.get("/api/state")["agents"] == 0
        item = admin.get("/api/inbox", tier="admin")[0]
        assert (item["kind"], item["stakes"]) == ("crew", 3)  # it wakes the Admin at once, to hire
        text = admin.get("/api/crew")["text"]
        assert "- worker (work, read tools, member)" in text
        assert "- m (local" in text and "- claude (Claude" in text and "0 of 1 agent(s)" in text
        with pytest.raises(HubError, match="Design the swarm before you hire its crew"):
            admin.post("/api/agents", {"role": "worker", "model": "claude"})  # the hub's own Admin designs first
        with pytest.raises(HubError, match="The design needs its text"):
            admin.post("/api/design", {"text": " "})
        assert admin.post("/api/design", {"text": "One part: find the NaN. One role: worker."}) == {"saved": True}
        assert admin.post("/api/agents", {"role": "worker", "model": "claude"}) == {"agents": ["worker-1"], "note": ""}
        assert admin.get("/api/inbox", tier="admin") == []
        with pytest.raises(HubError, match="may have 1 agent"):
            admin.post("/api/agents", {"role": "worker", "model": "claude"})
        assert admin.post("/api/agents/worker-1/retire", {"reason": "Not needed"}) == {"retired": "worker-1"}
        assert admin.get("/api/state")["agents"] == 0
    finally:
        hub.stop()
        thread.join(timeout=10)


def test_the_user_comments_on_posts_from_a_private_url(running, tmp_path):
    hub, admin, directory = running
    token = directory / "user.token"
    assert stat.S_IMODE(token.stat().st_mode) == 0o600
    user = HubClient(admin.port, token.read_text())
    me = user.get("/api/me")
    assert (me["name"], me["rank"]) == (getpass.getuser(), "user")
    worker = member(hub, admin)
    finding = worker.post("/api/posts", {"type": "finding", "title": "log(0) in the loss"})["id"]
    reply = user.post("/api/posts", {"type": "question", "title": "Did you check epoch 3?", "reply_to": finding})["id"]
    assert admin.get(f"/api/posts/{reply}")["parent"] == finding
    item = admin.get("/api/inbox", tier="admin")[0]
    assert (item["kind"], item["stakes"], item["post"]) == ("user", 3, reply)  # it wakes the Admin at once
    for path, data, message in [
        ("/api/posts", {"type": "conclusion", "title": "Mine"}, "may post question, finding, guidance"),
        ("/api/posts", {"type": "guidance", "title": "Pinned", "pin": True}, "may not pin"),
        ("/api/decide", {"posts": [finding], "verdict": "accepted", "reason": "x"}, "may not accept"),
    ]:
        with pytest.raises(HubError, match=message):
            user.post(path, data)
    assert user.post("/api/budget", {"budget_usd": 2})["budget_usd"] == 2.0  # its caps are its owner's, and stopping
    assert user.post("/api/budget", {"time_limit_minutes": 1800})["time_limit_minutes"] == 1800.0  # its time limit too
    with pytest.raises(HubError, match="Only its owner, or a master, changes the time limit"):
        admin.post("/api/budget", {"time_limit_minutes": 60})  # never its Admin
    with pytest.raises(HubError, match="must not be negative"):
        user.post("/api/budget", {"time_limit_minutes": -60})
    assert admin.get("/api/state")["time_limit_minutes"] == 1800.0
    assert user.get("/api/inbox")  # the user reads what the viewer reads
    assert admin.get("/api/state")["agents"] == 0  # the user is no agent of the crew
    page = httpx.get(f"{admin.base}/", params={"token": token.read_text()}, timeout=5).text
    assert "reply-link" in page and "openReply" in page


def test_the_owner_changes_the_goal_which_the_admin_reads_at_its_next_wake(running):
    hub, admin, directory = running
    user = HubClient(admin.port, (directory / "user.token").read_text())
    first = int(hub.board.get("goal_post"))
    text = "Find the NaN in the loss, then the inf in the gradient."
    goal = user.post("/api/goal", {"title": "Find the NaN, then the inf", "text": text})["id"]
    shown = admin.get("/api/state")["goal"]
    assert (shown["id"], shown["author"], shown["body"], shown["pinned"]) == (goal, getpass.getuser(), text, 1)
    assert hub.board.get_post(first)["pinned"] == 0  # the old goal stays, as it was
    assert hub.board.get("goal") == f"Find the NaN, then the inf\n\n{text}"  # the briefing's and the digests'
    items = [item for item in admin.get("/api/inbox", tier="admin") if item["kind"] == "goal"]
    assert [(item["stakes"], item["post"]) for item in items] == [(2, goal)]  # at its next wake, not at once
    with pytest.raises(HubError, match="Describe the goal"):
        user.post("/api/goal", {"text": " "})
    assert int(hub.board.get("goal_post")) == goal
    long = "x" * (hub.board.admin_body_chars * 3)  # a goal has no limit, unlike a post of theirs or the Admin's
    assert user.post("/api/goal", {"text": long})["id"] and hub.board.get("goal") == long
    page = httpx.get(f"{admin.base}/", params={"token": (directory / "user.token").read_text()}, timeout=5).text
    assert 'id="edit-goal"' in page and "function editGoal" in page


def test_the_user_keeps_their_name_from_the_agents_the_admin_hires(config_file, tmp_path, monkeypatch):
    path = config_file(roles={"worker": {}}, swarm={"dir": str(tmp_path / "swarms")})
    config = load_config(path)
    hub = Hub(config, lifecycle.create(config.swarm, "Find the NaN", tmp_path, 1.0, 2.0, config.files), path)
    with pytest.raises(BoardError, match="new name"):
        hub.crew.hire("admin", "worker", "m", name=getpass.getuser())
    hub.board.close()
    monkeypatch.setattr(getpass, "getuser", lambda: "admin")
    hub = Hub(config, lifecycle.create(config.swarm, "Find the NaN", tmp_path, 1.0, 2.0, config.files), path)
    assert hub.board.actor("user")["rank"] == "user"  # an owner called like the hub's own actors
    hub.board.close()


def test_the_admin_writes_the_final_report_as_long_as_it_is_and_hears_where_its_file_is(running):
    hub, admin, _ = running
    text = (
        "## What the swarm found\n\n" + "The NaN came from the fp16 softmax, #3. " * 2000
    )  # far past any post's limit
    answer = admin.post("/api/report/write", {"title": "  The NaN  hunt ", "text": text, "reason": "Goal met"})
    assert answer["path"] == str(hub.report_file()) and Path(answer["path"]).read_text().count("fp16 softmax") == 2000
    post = hub.board.get_post(answer["post"])
    assert (post["type"], post["author"], post["title"], post["verdict"], post["pinned"]) == (
        "report", "admin", "The NaN hunt", "accepted", 1,
    )  # fmt: skip  # signed off, and pinned on the board
    report = admin.get("/api/report")
    assert report["signed"] and report["path"] == answer["path"] and "## What the swarm found" in report["text"]
    with pytest.raises(HubError, match="needs its text"):
        admin.post("/api/report/write", {"title": "Empty", "text": " ", "reason": "Goal met"})
    worker = member(hub, admin)
    with pytest.raises(HubError):
        worker.post("/api/report/write", {"title": "Mine", "text": "Done.", "reason": "I say so"})  # the Admin's alone
    assert [post["author"] for post in hub.board.latest_posts("report")] == ["admin"]  # and nothing of it posted
    again = admin.post("/api/report/write", {"title": "T" * 500, "text": "Shorter.", "reason": "Rewritten"})
    assert len(hub.board.get_post(again["post"])["title"]) == hub.board.title_chars  # cut, not refused
    assert hub.board.get("report_post") == str(again["post"]) and "Shorter." in Path(again["path"]).read_text()


def test_before_its_final_report_a_subforum_says_so_and_shows_no_path(running):
    _, admin, _ = running
    report = admin.get("/api/report")
    assert (report["signed"], report["path"]) == (False, "") and "No report was signed off" in report["text"]
