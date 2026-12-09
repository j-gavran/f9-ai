"""Recurring swarms: the times they run at, their runs, each a subforum whose goal tells what the last run did, the
Mattermost channel the final report of every run is posted to, and background swarms, which take only what no other
swarm waits for.
"""

import json
import os
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import httpx
import pytest
from test_daemon import ME, runner, swarm, wait_for  # noqa: F401  the fixtures
from test_site import FRONT, run_front

from f9_ai.config import load_config
from f9_ai.swarm import hub as hub_module
from f9_ai.swarm.board import Board, BoardError
from f9_ai.swarm.hub import NotFound
from f9_ai.swarm.lifecycle import SwarmConfig
from f9_ai.swarm.mattermost import POST_CHARS, Mattermost, parts, report_text
from f9_ai.swarm.pool import Pool
from f9_ai.swarm.powers import Forbidden
from f9_ai.swarm.recurring import (
    RETRY_SECONDS,
    Recurring,
    Schedules,
    check_times,
    latest,
    load,
    run_goal,
    run_name,
    times_text,
    upcoming,
)

CREW = {"mode": "explicit", "admin": {"models": ["claude"], "effort": "high"},
        "agents": [{"role": "worker", "model": "m", "count": 1}]}  # fmt: skip
FORM = {
    "title": "New HEP ML papers", "description": "Add the new HEP ML papers of the day to the knowledge base.",
    "name": "hep-ml-papers", "crew": CREW, "workdir": "", "times": [{"day": "day", "at": "06:00"}],
    "background": True, "seat": True,
}  # fmt: skip
LINK = "https://mattermost.web.cern.ch/ijs/channels/llm"  # a channel's link, as a browser shows it


@pytest.fixture
def local():
    """Set the local clock to Ljubljana's, as on F9 AI's machine, for the test."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/Ljubljana"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


@pytest.fixture
def board(tmp_path):
    found = Board(tmp_path / "board.db", 100, 1500)
    yield found
    found.close()


def at(year, month, day, hour, minute=0):
    """Return the moment of `year`-`month`-`day` `hour`:`minute` by the local clock."""
    return time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))


class Opener:
    """The daemon's open_forum as the tests see it: how often it was asked, the runs it opened, or its failure."""

    def __init__(self):
        self.calls = 0
        self.opened = []
        self.failure = None

    def __call__(self, owner, data):
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        self.opened.append((owner, data))
        return {"forum": data["name"]}


def settle(schedules):
    """Wait until no run of `schedules` is still opening."""
    wait_for(lambda: not schedules._opening)


def test_the_times_of_a_recurring_swarm_are_weekdays_or_every_day_at_an_hour(local):
    times = check_times(
        [{"day": "Thursday", "at": "12:00"}, {"day": "monday", "at": "13:00"}, {"day": "thursday", "at": "12:00"}]
    )
    assert times == [{"day": "thursday", "at": "12:00"}, {"day": "monday", "at": "13:00"}]  # each once
    assert times_text(times) == "every Thursday at 12:00 and every Monday at 13:00"
    assert times_text([{"day": "day", "at": "06:00"}]) == "every day at 06:00"
    thursday = at(2026, 11, 19, 11)
    assert upcoming(times, thursday) == at(2026, 11, 19, 12) and latest(times, thursday) == at(2026, 11, 16, 13)
    assert upcoming(times, at(2026, 11, 19, 12)) == at(2026, 11, 23, 13)  # at its time: the next one
    both = [{"day": "day", "at": "06:00"}, {"day": "thursday", "at": "12:00"}]
    assert latest(both, thursday) == at(2026, 11, 19, 6) and upcoming(both, thursday) == at(2026, 11, 19, 12)
    spring = time.localtime(upcoming([{"day": "day", "at": "06:00"}], at(2026, 3, 28, 7)))  # the clocks change
    assert (spring.tm_mday, spring.tm_hour, spring.tm_min) == (29, 6, 0)
    for wrong, said in (
        ([], "Give the times"), ("daily", "Give the times"), ([{"day": "someday", "at": "12:00"}], "A day is"),
        ([{"day": "day", "at": "24:00"}], "HH:MM"), ([{"day": "day", "at": "7:00"}], "HH:MM"),
        ([{"day": "day", "at": "06:00"}] * 21, "20 times at most"),
    ):  # fmt: skip
        with pytest.raises(BoardError, match=said):
            check_times(wrong)


def test_a_run_is_named_by_its_time_and_its_goal_tells_what_the_last_run_did(local):
    entry = Recurring("hep-ml-papers", ME, [{"day": "day", "at": "06:00"}], {"description": "Add the papers."}, 0.0)
    assert run_name("hep-ml-papers", at(2026, 11, 23, 6)) == "hep-ml-papers-20261123-0600"
    first = run_goal(entry, None)
    assert first.startswith(
        "Add the papers.\n\nThis is a run of the recurring swarm hep-ml-papers, which runs every day at 06:00"
    )
    assert first.endswith("This is its first run.") and "Mattermost" not in first
    entry.form["mattermost"] = LINK
    last = {
        "forum": "hep-ml-papers-20261122-0600", "started": at(2026, 11, 22, 6), "closed": at(2026, 11, 22, 7, 30),
        "report": "Four papers: A, B, C and D.",
    }  # fmt: skip
    goal = run_goal(entry, last)
    assert "The last run, hep-ml-papers-20261122-0600, ran from 2026-11-22 06:00 to 2026-11-22 07:30." in goal
    assert goal.endswith("Its final report:\n\nFour papers: A, B, C and D.")
    assert "Its final report is posted to a Mattermost channel, in Markdown" in goal
    cut = run_goal(entry, {**last, "report": "y" * 9000})
    assert cut.endswith("y ...") and cut.count("y") < 4000  # at most REPORT_CHARS of it
    assert "It left no final report." in run_goal(entry, {**last, "report": ""})
    entry.form["description"] = "Add the papers. " * 2000  # a goal has no limit: the whole of it, however long
    assert run_goal(entry, last).startswith(entry.form["description"].strip() + "\n\nThis is a run")


def test_a_recurring_swarm_has_a_name_of_its_own_and_its_times(board):
    schedules = Schedules(board, Opener(), lambda forum: None, set)
    for wrong, said in (
        ({"name": "Hep"}, "3 to 50"), ({"name": "x" * 51}, "3 to 50"), ({"times": []}, "Give the times"),
        ({"name": "taken-name"}, "called taken-name already"),
    ):  # fmt: skip
        with pytest.raises(BoardError, match=said):
            schedules.add(ME, {**FORM, **wrong}, {"taken-name"})
    schedules.add(ME, {**FORM, "mattermost": LINK}, set())
    with pytest.raises(BoardError, match="called hep-ml-papers already"):
        schedules.add("bob", FORM, set())
    form = schedules.entries["hep-ml-papers"].form
    assert "seat" not in form and "times" not in form and form["mattermost"] == LINK  # nobody plays a run's Admin
    assert load("not json") == [] and load('[{"name": "x"}]') == []  # what does not read is left out
    kept = json.loads(board.swarm_setting("recurring"))
    kept[0]["subscribers"] = {ME: "me@example.org"}  # of the email subscriptions, before the channels
    assert [entry.name for entry in load(json.dumps(kept))] == ["hep-ml-papers"]


def test_a_recurring_swarm_opens_a_run_at_each_of_its_times_one_at_a_time(local, board):
    opener, running, last = Opener(), set(), {}
    schedules = Schedules(board, opener, last.get, lambda: set(running))
    listed = schedules.add(ME, {**FORM, "mattermost": LINK}, set())
    assert listed["when"] == "every day at 06:00" and listed["channel"] == LINK and listed["background"]
    entry = schedules.entries["hep-ml-papers"]
    entry.created = at(2026, 11, 21, 12)
    schedules.step(at(2026, 11, 22, 5, 59))  # its first time after it was made is still to come
    settle(schedules)
    assert opener.calls == 0
    schedules.step(at(2026, 11, 22, 6, 1))
    settle(schedules)
    [(owner, data)] = opener.opened
    assert (owner, data["name"], data["recurring"], data["background"]) == (
        ME,
        "hep-ml-papers-20261122-0600",
        "hep-ml-papers",
        True,
    )
    assert "seat" not in data and data["mattermost"] == LINK and data["title"] == "New HEP ML papers"
    assert "This is its first run." in data["description"] and "Mattermost channel" in data["description"]
    assert (entry.last, entry.runs, entry.slot) == ("hep-ml-papers-20261122-0600", 1, at(2026, 11, 22, 6))
    schedules.step(at(2026, 11, 22, 6, 2))
    settle(schedules)
    assert opener.calls == 1  # once a time
    again = Schedules(board, opener, last.get, lambda: set(running))
    assert again.entries["hep-ml-papers"].last == "hep-ml-papers-20261122-0600"  # the board keeps it
    running.add("hep-ml-papers-20261122-0600")
    schedules.step(at(2026, 11, 23, 6, 1))  # its last run still runs: this time is skipped
    settle(schedules)
    assert opener.calls == 1 and entry.slot == at(2026, 11, 23, 6)
    assert (
        entry.error == "The run of 2026-11-23 06:00 was skipped: the last run, hep-ml-papers-20261122-0600, still ran."
    )
    running.clear()
    last["hep-ml-papers-20261122-0600"] = {
        "forum": "hep-ml-papers-20261122-0600", "started": at(2026, 11, 22, 6), "closed": at(2026, 11, 22, 7),
        "report": "Two new papers.",
    }  # fmt: skip
    schedules.step(at(2026, 11, 24, 6, 1))
    settle(schedules)
    assert opener.opened[-1][1]["name"] == "hep-ml-papers-20261124-0600" and entry.error == ""
    assert opener.opened[-1][1]["description"].endswith("Its final report:\n\nTwo new papers.")


def test_a_run_that_does_not_open_is_tried_again_until_it_does(board):
    opener = Opener()
    schedules = Schedules(board, opener, lambda forum: None, set)
    hour = (time.localtime().tm_hour - 6) % 24  # its time six hours ago: no other comes within the test
    schedules.add(ME, {**FORM, "times": [{"day": "day", "at": f"{hour:02d}:00"}]}, set())
    entry = schedules.entries["hep-ml-papers"]
    entry.created = time.time() - 3 * 86400
    run = run_name("hep-ml-papers", latest(entry.times, time.time()))
    opener.failure = BoardError("Your runner does not run: start it with `f9-ai login` on your machine.")
    schedules.step()
    settle(schedules)
    assert entry.error.startswith(f"The run of {run} did not open: Your runner does not run")
    assert (opener.calls, entry.slot, entry.runs) == (1, 0.0, 0)
    schedules.step(time.time() + 60)
    settle(schedules)
    assert opener.calls == 1  # not again before RETRY_SECONDS, counted from the failure
    opener.failure = None
    schedules.step(time.time() + RETRY_SECONDS + 1)
    settle(schedules)
    assert opener.opened[-1][1]["name"] == run and (opener.calls, entry.runs, entry.error) == (2, 1, "")
    following = upcoming(entry.times, time.time())
    board.scope(run_name("hep-ml-papers", following)).set("owner", ME)  # a run that opened before the board kept so
    schedules.step(following + 60)
    settle(schedules)
    assert opener.calls == 2 and (entry.last, entry.runs) == (run_name("hep-ml-papers", following), 2)


def test_its_owner_or_a_master_runs_it_now_pauses_and_deletes_it(local, board):
    opener, running = Opener(), set()
    schedules = Schedules(board, opener, lambda forum: None, lambda: set(running))
    schedules.add(ME, FORM, set())
    with pytest.raises(Forbidden):
        schedules.run_now("hep-ml-papers", "bob")
    with pytest.raises(NotFound):
        schedules.run_now("nothing", ME)
    run = schedules.run_now("hep-ml-papers", ME)
    settle(schedules)
    assert opener.opened[-1][1]["name"] == run and schedules.entries["hep-ml-papers"].last == run
    running.add(run)
    with pytest.raises(BoardError, match="still runs"):
        schedules.run_now("hep-ml-papers", ME)
    running.clear()
    schedules.pause("hep-ml-papers", ME, True)
    schedules.step(time.time() + 2 * 86400)
    settle(schedules)
    assert opener.calls == 1 and schedules.listing()[0]["paused"] and schedules.listing()[0]["next"] is None
    schedules.pause("hep-ml-papers", ME, False)
    schedules.step(time.time() + 60)  # the times it missed while paused do not run
    settle(schedules)
    assert opener.calls == 1 and schedules.listing()[0]["next"] is not None
    with pytest.raises(Forbidden):
        schedules.pause("hep-ml-papers", "bob", True)
    schedules.pause("hep-ml-papers", "bob", True, master=True)  # a master acts on anyone's
    assert schedules.listing()[0]["paused"]
    schedules.pause("hep-ml-papers", "bob", False, master=True)
    run = schedules.run_now("hep-ml-papers", "bob", master=True)
    settle(schedules)
    assert opener.opened[-1][0] == ME and opener.opened[-1][1]["name"] == run  # it opens as its owner
    with pytest.raises(Forbidden):
        schedules.remove("hep-ml-papers", "bob")
    schedules.remove("hep-ml-papers", "bob", master=True)
    assert schedules.entries == {} and load(board.swarm_setting("recurring")) == []


def test_its_owner_or_a_master_edits_it_from_its_next_run_on(local, board):
    opener = Opener()
    schedules = Schedules(board, opener, lambda forum: None, set)
    schedules.add(ME, FORM, set())
    entry = schedules.entries["hep-ml-papers"]
    entry.created = at(2026, 11, 1, 12)  # long before the times it gets
    changed = {
        **FORM, "title": "HEP ML papers", "description": "Add every new HEP ML paper.", "mattermost": LINK,
        "times": [{"day": "monday", "at": "05:00"}],
    }  # fmt: skip
    with pytest.raises(Forbidden):
        schedules.edit("hep-ml-papers", "bob", changed)
    schedules.edit("hep-ml-papers", "bob", {**changed, "title": "By a master"}, master=True)
    assert entry.form["title"] == "By a master" and entry.owner == ME  # its owner stays
    with pytest.raises(BoardError, match="Give the times"):
        schedules.edit("hep-ml-papers", ME, {**changed, "times": []})
    listed = schedules.edit("hep-ml-papers", ME, changed)
    assert (listed["when"], listed["title"]) == ("every Monday at 05:00", "HEP ML papers")
    assert entry.form["description"] == "Add every new HEP ML paper." and entry.form["mattermost"] == LINK
    assert listed["channel"] == LINK
    schedules.step(time.time() + 60)  # a Monday 05:00 the change put in the past does not run
    settle(schedules)
    assert opener.calls == 0
    details = schedules.details("hep-ml-papers")
    assert details["form"]["title"] == "HEP ML papers" and details["channel"] == LINK
    with pytest.raises(NotFound):
        schedules.details("nothing")


class FakeMattermost(BaseHTTPRequestHandler):
    """Mattermost's API as the tests see it: of the team ijs, the channel llm, which F9 AI's account is in, and other,
    which it is not; the posts it took, and the token they came with.
    """

    posts: ClassVar[list] = []

    def answer(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers["Authorization"] != "Bearer secret":
            return self.answer(401, {"message": "Invalid or expired session"})
        found = {
            "/api/v4/users/me": {"username": "f9-ai-bot"},
            "/api/v4/teams/name/ijs/channels/name/llm": {"id": "c1"},
            "/api/v4/teams/name/ijs/channels/name/other": {"id": "c2"},
            "/api/v4/channels/c1/members/me": {"channel_id": "c1"},
        }.get(self.path)
        return self.answer(200, found) if found is not None else self.answer(404, {"message": "not found"})

    def do_POST(self):
        if self.headers["Authorization"] != "Bearer secret":
            return self.answer(401, {"message": "Invalid or expired session"})
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeMattermost.posts.append((self.path, data))
        return self.answer(201, {"id": f"p{len(FakeMattermost.posts)}"})

    def log_message(self, *args):
        pass


@pytest.fixture
def mattermost(tmp_path):
    """Return F9 AI's account on a fake Mattermost server, with its token, and the server's address."""
    FakeMattermost.posts = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMattermost)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    token = tmp_path / "mattermost.token"
    token.write_text("secret\n")
    yield Mattermost(url, token), url
    server.shutdown()
    server.server_close()


def test_a_final_report_is_markdown_with_its_title_and_what_it_cost(local, board):
    forum = board.scope("hep-ml-papers-20261123-0600")
    forum.set("created", str(at(2026, 11, 23, 6)))
    forum.set("closed", str(at(2026, 11, 23, 7, 30)))
    forum.set("goal_post", str(forum.post("admin", "goal", "New HEP ML papers", "Add them.", whole=True)))
    forum.set("report_post", str(forum.post("admin", "report", "Final report", "Four papers.", whole=True)))
    text = report_text(forum, "hep-ml-papers-20261123-0600")
    assert text.startswith(
        "**New HEP ML papers**\nSwarm hep-ml-papers-20261123-0600, from 2026-11-23 06:00 to 2026-11-23 07:30: $0.00 "
        "and 0.00 GPU-hours.\n\nFour papers.\n"
    )
    assert text.endswith("Its board is on F9 AI's website, under Swarms: hep-ml-papers-20261123-0600.")
    other = board.scope("hunt")
    found = other.post("worker-1", "conclusion", "The loss is NaN from step 40", "It is.")
    other.update_post(found, verdict="accepted")
    assert (
        f"No final report was signed off. The conclusions it accepted:\n\n- #{found} The loss is NaN from step 40"
        in report_text(other, "hunt")
    )


def test_a_long_report_goes_as_several_posts_cut_between_lines():
    assert parts("A short report.\n") == ["A short report."] and parts("\n \n") == []
    lines = [f"- paper {number}: " + "x" * 90 for number in range(400)]  # about 40 000 characters
    found = parts("\n".join(lines))
    assert len(found) == 3 and all(len(part) <= POST_CHARS for part in found)
    assert "\n".join(found) == "\n".join(lines)  # every line whole, in order
    long = "y" * (2 * POST_CHARS + 10)  # a line longer than a post is cut
    assert [len(part) for part in parts(long)] == [POST_CHARS, POST_CHARS, 10]


def test_f9_ai_posts_to_a_channel_its_account_is_in_and_says_why_not(mattermost, tmp_path):
    account, url = mattermost
    link = f"{url}/ijs/channels/llm"
    assert account.ready() and account.check("") == "" and account.check(f" {link} ") == link
    assert account.check(link + "/") == link + "/" and account.name() == "f9-ai-bot"
    for wrong in (LINK, f"{url}/ijs/messages/@bob", f"{url}/ijs", f"{url}/ijs/channels/llm/x", "llm"):
        with pytest.raises(BoardError, match="A channel's link is such as"):
            account.check(wrong)
    for missing in (f"{url}/ijs/channels/other", f"{url}/ijs/channels/none", f"{url}/cern/channels/llm"):
        with pytest.raises(BoardError, match=r"F9 AI is not in the channel .* add @f9-ai-bot to it first"):
            account.check(missing)
    report = "\n".join(f"- paper {number}: " + "x" * 90 for number in range(200))
    assert account.post(link, report) == 2
    assert [(path, data["channel_id"]) for path, data in FakeMattermost.posts] == [("/api/v4/posts", "c1")] * 2
    assert "\n".join(data["message"] for _, data in FakeMattermost.posts) == report
    with pytest.raises(BoardError, match="add @f9-ai-bot"):  # nothing goes to a channel it is not in
        account.post(f"{url}/ijs/channels/other", "A report.")
    assert len(FakeMattermost.posts) == 2
    nobody = Mattermost(url, tmp_path / "no-token")
    assert not nobody.ready() and nobody.name() == ""
    with pytest.raises(BoardError, match="no Mattermost account"):
        nobody.check(link)
    account.token_file.write_text("expired\n")  # read at each call: a new token needs no restart
    with pytest.raises(BoardError, match="refused F9 AI's token"):
        account.check(link)
    down = Mattermost("http://127.0.0.1:1", account.token_file)
    with pytest.raises(BoardError, match="Mattermost did not answer"):
        down.check("http://127.0.0.1:1/ijs/channels/llm")
    with pytest.raises(OSError, match="Connection refused"):
        down.post("http://127.0.0.1:1/ijs/channels/llm", "A report.")
    assert SwarmConfig().mattermost_url == "https://mattermost.web.cern.ch"
    with pytest.raises(ValueError, match="https address"):
        SwarmConfig(mattermost_url="http://mattermost.web.cern.ch")  # never its token in the clear


def test_a_background_swarm_takes_only_what_no_other_swarm_waits_for(config_file, tmp_path):
    config = load_config(config_file())
    board = Board(tmp_path / "board.db", 100, 1500)
    board.set_pledge(ME, 50.0, False)
    pool = Pool(config.models, board)
    pool.set_budget({"claude": 4})
    pool.hello(ME, "pc", {}, None)
    pool.background = {"papers"}
    assert pool.admits("papers", ME, "claude", None)  # nobody else waits for the model
    pool.demand[("hunt", "claude")] = (time.time(), "bob")  # another swarm waits for it
    assert not pool.admits("papers", ME, "claude", None)
    pool.demand.clear()
    pool.start("hunt", "bob", "t1", "f9_ai.swarm.member", [], {}, board.path, "claude", False)
    pool.demand[("papers", "claude")] = (time.time(), ME)  # it waits, holding less than bob: nobody waits for it
    assert pool.admits("hunt", "bob", "claude", None)
    pool.background = set()
    assert not pool.admits("hunt", "bob", "claude", None)  # a swarm like any other: bob, who holds more, waits
    board.close()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_swarms_tab_shows_each_recurring_swarm_its_channel_and_its_owner_and_a_master_the_actions(tmp_path):
    page = FRONT.read_text()
    card = page[page.index("function recurringCard() {") : page.index("// A time of a recurring swarm")]
    prelude = (
        card
        + """
      let mounts = [], editing = false;
      const plural = (count, noun) => `${count} ${noun}${count === 1 ? "" : "s"}`;
      const untilText = (when) => `at ${when}`;
      const forumLink = (forum) => `/f/${forum}/`;
      let front = {recurring: [{name: "hep-ml-papers", owner: "jang", title: "New HEP ML papers", when: "every day at 06:00",
        paused: false, next: 99, last: "hep-ml-papers-20261122-0600", runs: 1, error: "", background: true,
        channel: "https://mattermost.web.cern.ch/ijs/channels/llm"}, {name: "quiet", owner: "ana", title: "Quiet", when: "every day at 07:00",
        paused: true, next: null, last: "", runs: 0, error: "", background: false, channel: ""}]};
    """
    )
    code = """(() => {
      const card = (user, master) => { front = {...front, user, master}; return recurringCard(); };
      return {ana: card("ana", false), owner: card("jang", false), master: card("carol", true)};
    })()"""
    found = run_front(tmp_path, code, prelude=prelude)
    papers = {user: found[user].split('<div class="recurring">')[1] for user in found}  # hep-ml-papers, jang's
    assert 'data-action="run"' not in papers["ana"] and 'data-action="delete"' not in papers["ana"]
    for user in ("owner", "master"):
        assert all(f'data-action="{action}"' in papers[user] for action in ("run", "pause", "delete"))
    assert 'data-action="resume"' in found["ana"]  # of her own, which is paused
    assert "every day at 06:00 &middot; next at 99 &middot; 1 run, the last" in papers["ana"]
    assert (
        ' &middot; reports to <a href="https://mattermost.web.cern.ch/ijs/channels/llm" target="_blank" '
        'rel="noopener">~llm</a></div>' in papers["ana"]
    )
    assert (
        '<span class="pill">background</span>' in papers["ana"] and "reports to" not in found["ana"].split("Quiet")[1]
    )
    assert "subscri" not in found["ana"] and "email" not in found["ana"]
    assert 'href="#/recurring/hep-ml-papers"' in papers["ana"]  # its page: its runs and goal, its owner's edit


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_its_owner_edits_a_recurring_swarm_in_the_form_of_a_new_swarm_filled_in(tmp_path):
    page = FRONT.read_text()
    form = page[page.index("// The form of a swarm:") : page.index("// Set up the form of `swarmForm`")]
    times = page[page.index("// A time of a recurring swarm") : page.index("// The times of the rows")]
    code = """(() => {
      const options = {title_chars: 300, budget_usd: 0, budget_gpu_hours: 0, time_limit_minutes: 0,
        wrap_up_percent: 80, prompts: "config", runner: {host: "pc18"},
        mattermost: {url: "https://mattermost.web.cern.ch", account: "f9-ai-bot"}};
      const values = {name: "hep-ml-papers", title: "New HEP ML papers", description: "Add <every> paper.", background: true,
        budget_usd: 2, time_limit_minutes: 120, times: [{day: "monday", at: "05:00"}, {day: "friday", at: "05:30"}],
        mattermost: "https://mattermost.web.cern.ch/ijs/channels/llm"};
      return {edit: swarmForm(options, values), fresh: swarmForm(options, null),
        none: swarmForm({...options, mattermost: null}, null)};
    })()"""
    found = run_front(tmp_path, code, prelude=form + times)
    edit, fresh = found["edit"], found["fresh"]
    assert 'value="hep-ml-papers" readonly' in edit and 'value="New HEP ML papers"' in edit
    assert "Add &lt;every&gt; paper.</textarea>" in edit and '<input type="checkbox" checked name="background">' in edit
    assert 'name="budget_usd" type="number" min="0" step="1" value="2"' in edit
    assert 'name="time_hours" type="number" min="0" step="0.25" value="2"' in edit
    assert '<option value="monday" selected>Every Monday</option>' in edit and 'value="05:30"' in edit
    assert 'name="repeat" checked disabled' in edit and "Save the changes" in edit
    assert 'name="seat"' not in edit  # nobody plays its Admin
    assert 'name="mattermost" type="url" value="https://mattermost.web.cern.ch/ijs/channels/llm"' in edit
    assert 'name="seat"' in fresh and "Open the subforum" in fresh and "readonly" not in fresh
    assert 'name="mattermost" type="url" value=""' in fresh and "F9 AI's account, @f9-ai-bot, is in" in fresh
    assert 'name="mattermost"' not in found["none"] and 'name="email"' not in fresh  # no account: no channel
    assert '<div id="repeat-times" hidden>' in fresh


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_its_page_gives_its_owner_and_a_master_the_form_and_others_its_goal(tmp_path):
    page = FRONT.read_text()
    view = page[page.index("async function viewRecurring(name) {") : page.index("// The GPU pcs, as the runners'")]
    prelude = (
        view
        + """
      let mounts = [], front = {forums: []};
      const plural = (count, noun) => `${count} ${noun}${count === 1 ? "" : "s"}`;
      const untilText = (when) => `at ${when}`;
      const channelText = (link) => link ? ` reports to ${link}` : "";
      const swarmForm = (options, values) => `<form>${values.name} ${values.times.length}</form>`;
      const api = async (path) => path === "/api/new" ? {} : {name: "hep-ml-papers", owner: "jang", title: "New HEP ML papers",
        when: "every day at 06:00", paused: false, next: 99, runs: 0, channel: "https://mm/ijs/channels/llm", times: [{day: "day", at: "06:00"}],
        form: {title: "New HEP ML papers", description: "Add <every> paper."}};
    """
    )
    code = """(async () => {
      const page = async (user, master) => { front = {...front, user, master}; mounts = []; return [await viewRecurring("hep-ml-papers"), mounts.length]; };
      return {owner: await page("jang", false), master: await page("carol", true), other: await page("ana", false)};
    })()"""
    found = run_front(tmp_path, code, prelude=prelude)
    for user in ("owner", "master"):
        assert "<form>hep-ml-papers 1</form>" in found[user][0] and found[user][1] == 1  # the form, mounted to save
    assert "You edit it as a master: its runs still open as jang" in found["master"][0]
    assert "as a master" not in found["owner"][0]
    assert "<form>" not in found["other"][0] and found["other"][1] == 0
    assert "Add &lt;every&gt; paper." in found["other"][0]  # its goal, read only
    assert "0 runs reports to https://mm/ijs/channels/llm" in found["other"][0]


def test_a_recurring_swarm_of_the_website_posts_the_report_of_each_run(swarm, runner, mattermost, monkeypatch):  # noqa: F811
    daemon, _, url = swarm
    daemon.mattermost, server = mattermost  # F9 AI's account on a Mattermost of the tests, never the real one
    link = f"{server}/ijs/channels/llm"
    monkeypatch.setattr(hub_module, "WAKE_TIMEOUT", 1.0)  # a closing run waits that long for its Admin's wake
    token, bob = runner.token, daemon.board.user_token("bob")
    options = httpx.get(f"{url}/api/new", params={"token": token}).json()
    assert options["mattermost"] == {"url": server, "account": "f9-ai-bot"}
    times = [{"day": "thursday", "at": "12:00"}, {"day": "monday", "at": "13:00"}]
    long = f"{FORM['description']} {'Check each paper twice. ' * 900}".strip()  # a goal has no limit
    data = {**FORM, "description": long, "times": times, "mattermost": link}
    made = httpx.post(f"{url}/api/recurring", params={"token": token}, json=data, timeout=60)
    assert made.status_code == 200, made.text
    assert made.json()["when"] == "every Thursday at 12:00 and every Monday at 13:00" and made.json()["channel"] == link
    front = httpx.get(f"{url}/api/front", params={"token": token}).json()
    assert front["recurring"][0]["name"] == "hep-ml-papers" and "subscribed" not in front
    for action, status in (("run", 403), ("pause", 403), ("delete", 403), ("subscribe", 404), ("fly", 404)):
        assert (
            httpx.post(f"{url}/api/recurring/hep-ml-papers/{action}", params={"token": bob}, json={}).status_code
            == status
        )
    for wrong, why in (
        ({"name": "Hep"}, "3 to 50"),
        ({"name": "papers-2", "mattermost": f"{server}/ijs/channels/other"}, "add @f9-ai-bot to it first"),
        ({"name": "papers-3", "mattermost": LINK}, "A channel's link is such as"),  # of another server
    ):
        refused = httpx.post(f"{url}/api/recurring", params={"token": token}, json={**data, **wrong}, timeout=60)
        assert refused.status_code == 400 and why in refused.json()["error"]
    opened = httpx.post(f"{url}/api/recurring/hep-ml-papers/run", params={"token": token}, json={}, timeout=60)
    run = opened.json()["run"]
    wait_for(lambda: run in daemon.hubs, 60)
    board = daemon.board.scope(run)
    goal = board.get_post(int(board.get("goal_post")))
    assert goal["title"] == "New HEP ML papers" and "This is a run of the recurring swarm hep-ml-papers" in goal["body"]
    assert goal["body"].startswith(long) and len(long) > 20000  # the whole description, past every post's limit
    assert "This is its first run." in goal["body"] and board.get("recurring") == "hep-ml-papers"
    assert board.get("background") == "1" and board.get("mattermost") == link
    assert "Its final report is posted to a Mattermost channel" in goal["body"]
    wait_for(lambda: run in daemon.pool.background)
    listed = httpx.get(f"{url}/api/forums", params={"token": token}).json()
    assert [(item["background"], item["recurring"]) for item in listed if item["forum"] == run] == [
        (True, "hep-ml-papers")
    ]
    daemon.hubs[run].stop()
    wait_for(lambda: len(FakeMattermost.posts) == 1, 30)
    [(_, post)] = FakeMattermost.posts
    assert post["channel_id"] == "c1" and post["message"].startswith(f"**New HEP ML papers**\nSwarm {run}, from ")
    assert "The final report was posted to its Mattermost channel." in [
        event["reason"] for event in board.events_of(("mattermost",))
    ]
    recurring = httpx.get(f"{url}/api/recurring", params={"token": token}).json()
    assert (recurring[0]["last"], recurring[0]["runs"]) == (run, 1)
    # A swarm that runs once posts its report to the channel its owner gave, and one without a channel nowhere.
    alone = {key: value for key, value in FORM.items() if key not in ("times", "seat")}
    once = httpx.post(
        f"{url}/api/forums", params={"token": token}, json={**alone, "name": "once", "mattermost": link}, timeout=60
    )
    assert once.status_code == 200, once.text
    quiet = httpx.post(f"{url}/api/forums", params={"token": token}, json={**alone, "name": "quiet"}, timeout=60)
    assert quiet.status_code == 200, quiet.text
    assert daemon.board.scope("once").get("mattermost") == link and daemon.board.scope("quiet").get("mattermost") == ""
    daemon.hubs["quiet"].stop()
    daemon.hubs["once"].stop()
    wait_for(lambda: len(FakeMattermost.posts) == 2, 30)
    wait_for(lambda: "quiet" not in daemon.hubs, 30)
    assert "Swarm once, from " in FakeMattermost.posts[1][1]["message"] and len(FakeMattermost.posts) == 2
    assert daemon.board.scope("quiet").events_of(("mattermost",)) == []
    details = httpx.get(f"{url}/api/recurring/hep-ml-papers", params={"token": bob}).json()  # its page
    assert details["form"]["title"] == "New HEP ML papers" and details["channel"] == link
    edit = {**data, "title": "HEP ML papers", "times": [{"day": "monday", "at": "05:00"}]}
    address = f"{url}/api/recurring/hep-ml-papers/edit"
    assert httpx.post(address, params={"token": bob}, json=edit).status_code == 403
    assert httpx.post(address, params={"token": token}, json={**edit, "times": []}).status_code == 400
    edited = httpx.post(address, params={"token": token}, json=edit, timeout=60)
    assert edited.status_code == 200 and edited.json()["when"] == "every Monday at 05:00"
    daemon.settings.masters = ["carol"]  # a master edits anyone's, which stays its owner's
    carol = daemon.board.user_token("carol")
    crew = {**CREW, "agents": [{"role": "worker", "model": "m", "count": 2}]}
    by_master = httpx.post(address, params={"token": carol}, json={**edit, "crew": crew}, timeout=60)
    assert by_master.status_code == 200 and by_master.json()["owner"] == edited.json()["owner"]
    assert daemon.schedules.entries["hep-ml-papers"].form["crew"] == crew
    assert httpx.post(f"{url}/api/recurring/hep-ml-papers/pause", params={"token": carol}, json={}).status_code == 200
    nothing = daemon.mattermost.token_file.with_name("no-token")
    daemon.mattermost = Mattermost(server, nothing)  # without its token, an edit keeps the channel
    kept = httpx.post(address, params={"token": token}, json={**edit, "mattermost": link}, timeout=60)
    assert kept.status_code == 200 and kept.json()["channel"] == link
    wrong = httpx.post(address, params={"token": token}, json={**edit, "mattermost": "llm"}, timeout=60)
    assert wrong.status_code == 400 and "A channel's link is such as" in wrong.json()["error"]
    assert httpx.get(f"{url}/api/new", params={"token": token}).json()["mattermost"] is None
