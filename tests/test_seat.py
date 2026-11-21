import json
import time

import httpx
import pytest
from test_daemon import join, repository, runner, swarm  # noqa: F401  the fixtures

from f9_swarm.swarm import forums
from f9_swarm.swarm.admin import WAKE
from f9_swarm.swarm.board import URGENT
from f9_swarm.swarm.client import HubClient, HubError
from f9_swarm.swarm.link import FORUM_HEADER
from f9_swarm.swarm.resources import AssistantTools


def test_its_owners_claude_code_takes_the_admins_seat_and_the_hub_wakes_none_until_it_is_given_back(
    swarm,  # noqa: F811
    runner,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    daemon, config, url = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "proj"))
    board = daemon.board.scope(forum)
    board.set("admin_mode", "")  # the hub's own Admin plays it, as in every subforum the website opens
    hub = daemon.hubs[forum]
    owner = HubClient(0, runner.token, base=url, headers={FORUM_HEADER: forum})
    assert owner.get("/api/state")["seat"] is False
    bob = daemon.board.user_token("bob")  # another user reads it, and takes nothing
    answer = httpx.post(f"{url}/f/{forum}/api/admin/seat", params={"token": bob}, json={"take": True})
    assert answer.status_code == 403 and board.get("admin_mode") == ""
    with pytest.raises(HubError, match="Say take, true or false"):
        owner.post("/api/admin/seat", {"take": "yes"})
    with monkeypatch.context() as patch:
        patch.setattr(hub.desk.executor, "running", lambda key: key == WAKE)  # a wake runs: it ends first
        with pytest.raises(HubError, match="awake now"):
            owner.post("/api/admin/seat", {"take": True})
    brief = board.add_task("hub", "Brief the Admin", "Sum up.", kind="brief")
    board.set("brief_task", str(brief))  # the scribe sums up a briefing for the next wake
    found = owner.post("/api/admin/seat", {"take": True})
    assert found == {"seat": True, "token": board.token("admin")} and board.get("admin_mode") == "manual"
    assert board.get_task(brief)["status"] == "cancelled" and board.get("brief_task") == ""  # no wake needs it
    assert owner.get("/api/state")["seat"] is True
    assert [entry["seat"] for entry in daemon.forums_of() if entry["forum"] == forum] == [True]
    seats = [event["reason"] for event in board.events("swarm") if event["kind"] == "seat"]
    assert seats == [f"{runner.user} plays the Admin from Claude Code: the hub wakes none."]
    assert owner.post("/api/admin/seat", {"take": True})["token"] == found["token"]  # again, after a restart
    board.raise_item("admin", "question", "Which file first?", stakes=URGENT)
    hub.desk.tick()  # an urgent item wakes no Admin now
    assert not hub.desk.awake and not [event for event in board.events("swarm") if event["kind"] == "wake"]
    with pytest.raises(HubError, match="which no wake needs: give its seat back first"):
        owner.post("/api/wake", {})
    admin = HubClient(0, found["token"], base=url)  # the daemon knows the subforum by the Admin's token
    made = admin.get("/api/admin")
    assert made["mode"] == "manual" and made["briefing"].startswith("# Goal\nFind the NaN")
    assert "Which file first?" in made["briefing"] and made["as_of"] <= time.time()
    assert "question" in [item["kind"] for item in hub.desk.waiting()]
    assert admin.post("/api/admin/read", {"until": made["as_of"]})["read_until"] == pytest.approx(made["as_of"])
    assert hub.desk.waiting() == []  # read, as a wake that went well marks it
    with pytest.raises(HubError, match="Only the Admin marks"):
        owner.post("/api/admin/read", {})
    assert owner.post("/api/admin/seat", {"take": False}) == {"seat": False, "token": None}
    assert board.get("admin_mode") == "" and hub.desk.mode() == "headless"  # its own Admin wakes again
    with pytest.raises(HubError, match="its wakes mark what they read"):
        admin.post("/api/admin/read", {})
    board.set("status", "stopped")
    with pytest.raises(HubError, match="is stopped: only a running one has an Admin"):
        owner.post("/api/admin/seat", {"take": True})


def test_a_subforum_opened_for_its_owners_claude_code_wakes_no_admin_from_its_start(
    swarm,  # noqa: F811
    runner,  # noqa: F811
    tmp_path,
):
    daemon, config, _ = swarm
    for name, seat, mode in (("played-here", True, "manual"), ("played-there", False, "")):
        workdir = repository(tmp_path / name)
        forums.make_folder(daemon.forums / name, workdir, config.files)
        daemon.join(runner.user, {"forum": name, "goal": "Find the NaN", "source": str(workdir), "seat": seat})
        assert daemon.board.scope(name).get("admin_mode") == mode, name


def test_your_claude_code_plays_the_admin_of_your_subforum_with_the_swarm_tool(
    swarm,  # noqa: F811
    runner,  # noqa: F811
    tmp_path,
):
    daemon, config, url = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "proj"))
    board = daemon.board.scope(forum)
    board.set("admin_mode", "")
    tools = AssistantTools(config, tmp_path / "config.yaml", HubClient(0, runner.token, base=url))
    names = [schema["function"]["name"] for schema in tools.schemas()]
    assert "swarm" in names and "knowledge_search" in names and "arxiv_search" not in names  # it searches the web

    def swarm_tool(action: str, where: str = "", **arguments: object) -> str:
        return tools.call("swarm", json.dumps({"action": action, "forum": where, "arguments": arguments}))

    assert f"{forum} (running, its headless Admin plays it): Find the NaN" in swarm_tool("subforums")
    assert swarm_tool("tasks", forum).startswith(f"Error: You do not play the Admin of {forum} from here")
    assert swarm_tool("take") == "Error: Say the subforum of take: forum."
    assert swarm_tool("fly", forum).startswith("Error: There is no action fly")
    taken = swarm_tool("take", forum)
    assert taken.startswith(f"You play the Admin of subforum {forum} from here, in place of its headless Admin")
    assert "\n\n# Goal\nFind the NaN" in taken and board.get("admin_mode") == "manual"
    assert f"{forum} (running, you play its Admin from here)" in swarm_tool("subforums")
    posted = swarm_tool("post", forum, title="The plan", body="Find the NaN in calc.py first.")
    assert posted.startswith("Posted #")  # as the hub's own Admin posts, by the Admin's tool
    assert [post["author"] for post in board.latest_posts() if post["title"] == "The plan"] == ["admin"]
    listed = swarm_tool("tools")
    assert "\n\nhire: " in listed and "\narguments: {" in listed and "code_read" not in listed  # yours already
    manual = swarm_tool("manual")
    assert manual.startswith("You play the Admin of a subforum from here.") and "You are the Admin of a swarm" in manual
    assert (
        swarm_tool("wait", forum, seconds=1)
        == f"Nothing new for the Admin of {forum} in 1 s: its crew works on. Wait again."
    )
    assert swarm_tool("wait", forum, seconds=700).startswith("Error: Wait more than 0 and at most 600 seconds")
    board.raise_item("admin", "question", "Which file first?", stakes=URGENT)
    started = time.monotonic()
    said = swarm_tool("wait", forum, seconds=60)
    assert said.startswith(f"New for the Admin of {forum}:\n[") and " question: Which file first?" in said
    assert time.monotonic() - started < 10  # at its next look
    assert "Which file first?" in swarm_tool("briefing", forum)
    assert swarm_tool("wait", forum, seconds=1).startswith("Nothing new")  # read now
    bob = AssistantTools(config, tmp_path / "config.yaml", HubClient(0, daemon.board.user_token("bob"), base=url))
    assert bob.call("swarm", json.dumps({"action": "take", "forum": forum})) == (
        "Error: Only the owner of the subforum takes the Admin's seat, or gives it back."
    )
    assert swarm_tool("release", forum).startswith(f"You gave the Admin's seat of {forum} back")
    assert board.get("admin_mode") == "" and swarm_tool("briefing", forum).startswith("Error: You do not play")
    nobody = AssistantTools(config, tmp_path / "config.yaml", None)
    assert nobody.call("swarm", json.dumps({"action": "subforums"})) == "Error: Log in first, with f9-swarm login."
