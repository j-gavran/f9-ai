"""Recurring swarms: the times they run at, their runs, each a subforum whose goal tells what the last run did, their
subscribers, who get the final report of every run by mail, and background swarms, which take only what no other
swarm waits for.
"""

import json
import os
import shutil
import time
from typing import ClassVar

import httpx
import pytest
from test_daemon import ME, runner, swarm, wait_for  # noqa: F401  the fixtures
from test_site import FRONT, run_front

from f9_ai.config import load_config
from f9_ai.swarm import daemon as daemon_module
from f9_ai.swarm import hub as hub_module
from f9_ai.swarm import mail
from f9_ai.swarm.board import Board, BoardError
from f9_ai.swarm.hub import NotFound
from f9_ai.swarm.lifecycle import SwarmConfig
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
    "background": True, "email": "me@example.org", "seat": True,
}  # fmt: skip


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
    assert first.endswith("This is its first run.") and "email" not in first
    entry.subscribers = {ME: "me@example.org"}
    last = {
        "forum": "hep-ml-papers-20261122-0600", "started": at(2026, 11, 22, 6), "closed": at(2026, 11, 22, 7, 30),
        "report": "Four papers: A, B, C and D.",
    }  # fmt: skip
    goal = run_goal(entry, last)
    assert "The last run, hep-ml-papers-20261122-0600, ran from 2026-11-22 06:00 to 2026-11-22 07:30." in goal
    assert goal.endswith("Its final report:\n\nFour papers: A, B, C and D.") and "by email" in goal
    cut = run_goal(entry, {**last, "report": "y" * 9000})
    assert cut.endswith("y ...") and cut.count("y") < 4000  # at most REPORT_CHARS of it
    assert "It left no final report." in run_goal(entry, {**last, "report": ""})
    entry.form["description"] = "Add the papers. " * 2000  # a goal has no limit: the whole of it, however long
    assert run_goal(entry, last).startswith(entry.form["description"].strip() + "\n\nThis is a run")


def test_a_recurring_swarm_has_a_name_of_its_own_and_its_times(board):
    schedules = Schedules(board, Opener(), lambda forum: None, set)
    for wrong, said in (
        ({"name": "Hep"}, "3 to 50"), ({"name": "x" * 51}, "3 to 50"), ({"times": []}, "Give the times"),
        ({"email": "me"}, "An email address"), ({"name": "taken-name"}, "called taken-name already"),
    ):  # fmt: skip
        with pytest.raises(BoardError, match=said):
            schedules.add(ME, {**FORM, **wrong}, {"taken-name"})
    schedules.add(ME, FORM, set())
    with pytest.raises(BoardError, match="called hep-ml-papers already"):
        schedules.add("bob", FORM, set())
    form = schedules.entries["hep-ml-papers"].form
    assert "seat" not in form and "email" not in form and "times" not in form  # nobody plays a run's Admin
    assert load("not json") == [] and load('[{"name": "x"}]') == []  # what does not read is left out


def test_a_recurring_swarm_opens_a_run_at_each_of_its_times_one_at_a_time(local, board):
    opener, running, last = Opener(), set(), {}
    schedules = Schedules(board, opener, last.get, lambda: set(running))
    listed = schedules.add(ME, FORM, set())
    assert listed["when"] == "every day at 06:00" and listed["subscribers"] == 1 and listed["background"]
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
    assert "seat" not in data and "email" not in data and data["title"] == "New HEP ML papers"
    assert "This is its first run." in data["description"] and "by email" in data["description"]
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
        **FORM, "title": "HEP ML papers", "description": "Add every new HEP ML paper.", "email": "x@example.org",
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
    assert entry.form["description"] == "Add every new HEP ML paper." and "email" not in entry.form
    assert schedules.subscribed(ME) == {"hep-ml-papers": "me@example.org"}  # its subscribers stay
    schedules.step(time.time() + 60)  # a Monday 05:00 the change put in the past does not run
    settle(schedules)
    assert opener.calls == 0
    details = schedules.details("hep-ml-papers")
    assert details["form"]["title"] == "HEP ML papers" and "@" not in json.dumps(details)
    with pytest.raises(NotFound):
        schedules.details("nothing")


def test_any_user_subscribes_with_their_address_and_sees_only_their_own(board):
    schedules = Schedules(board, Opener(), lambda forum: None, set)
    schedules.add(ME, FORM, set())  # the address of the form subscribes its owner
    schedules.subscribe("hep-ml-papers", "bob", " bob@example.org ")
    schedules.subscribe("hep-ml-papers", "ana", "me@example.org")  # an address twice: one mail
    assert schedules.subscribers("hep-ml-papers") == ["bob@example.org", "me@example.org"]
    assert schedules.subscribed("bob") == {"hep-ml-papers": "bob@example.org"} and schedules.subscribed("carol") == {}
    listing = schedules.listing()
    assert listing[0]["subscribers"] == 3 and "@" not in json.dumps(listing)  # nobody sees the others' addresses
    for wrong, said in ((" ", "Give the email address"), ("bob", "An email address")):
        with pytest.raises(BoardError, match=said):
            schedules.subscribe("hep-ml-papers", "bob", wrong)
    with pytest.raises(NotFound):
        schedules.subscribe("nothing", "bob", "bob@example.org")
    schedules.subscribe("hep-ml-papers", "bob", None)
    assert schedules.subscribed("bob") == {} and schedules.subscribers("hep-ml-papers") == ["me@example.org"]


class Server:
    """An SMTP server of the tests: where it was reached, and the mails it took."""

    sent: ClassVar[list] = []
    reached: ClassVar[tuple] = ()

    def __init__(self, host, port, timeout):
        Server.reached = (host, port)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def send_message(self, message):
        Server.sent.append(message)


def test_a_final_report_goes_out_by_mail_with_its_title_and_what_it_cost(local, board, monkeypatch):
    forum = board.scope("hep-ml-papers-20261123-0600")
    forum.set("created", str(at(2026, 11, 23, 6)))
    forum.set("closed", str(at(2026, 11, 23, 7, 30)))
    forum.set("goal_post", str(forum.post("admin", "goal", "New HEP ML papers", "Add them.", whole=True)))
    forum.set("report_post", str(forum.post("admin", "report", "Final report", "Four papers.", whole=True)))
    subject, text = mail.report_mail(forum, "hep-ml-papers-20261123-0600", "hep-ml-papers")
    assert subject == "F9 AI: New HEP ML papers (2026-11-23)"
    assert text.startswith(
        "New HEP ML papers\n\nSwarm hep-ml-papers-20261123-0600, from 2026-11-23 06:00 to 2026-11-23 07:30: $0.00 and "
        "0.00 GPU-hours.\n\nFour papers.\n"
    )
    assert "a subscriber of the recurring swarm hep-ml-papers: unsubscribe on the website" in text
    other = board.scope("hunt")
    found = other.post("worker-1", "conclusion", "The loss is NaN from step 40", "It is.")
    other.update_post(found, verdict="accepted")
    _, alone = mail.report_mail(other, "hunt")
    assert (
        f"No final report was signed off. The conclusions it accepted:\n\n- #{found} The loss is NaN from step 40"
        in alone
    )
    assert "subscriber" not in alone
    Server.sent = []
    monkeypatch.setattr(mail.smtplib, "SMTP", Server)
    mail.send(SwarmConfig(), "me@example.org", subject, text)
    [message] = Server.sent
    assert (message["To"], message["Subject"], Server.reached) == ("me@example.org", subject, ("localhost", 25))
    assert message["From"].startswith("F9 AI <f9-ai@") and message.get_content() == text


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
def test_the_swarms_tab_shows_each_user_their_own_subscription_and_its_owner_and_a_master_the_actions(tmp_path):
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
        paused: false, next: 99, last: "hep-ml-papers-20261122-0600", runs: 1, error: "", subscribers: 2, background: true}]};
    """
    )
    code = """(() => {
      const card = (user, master, subscribed) => { front = {...front, user, master, subscribed}; return recurringCard(); };
      return {bob: card("bob", false, {"hep-ml-papers": "bob@example.org"}), ana: card("ana", false, {}),
        owner: card("jang", false, {}), master: card("carol", true, {}), other: card("dan", false, {"other-swarm": "dan@example.org"})};
    })()"""
    found = run_front(tmp_path, code, prelude=prelude)
    assert "Its reports go to bob@example.org" in found["bob"] and 'data-action="unsubscribe"' in found["bob"]
    assert 'data-action="subscribe"' in found["ana"] and 'type="email"' in found["ana"] and "@" not in found["ana"]
    for user in ("bob", "ana"):
        assert 'data-action="run"' not in found[user] and 'data-action="delete"' not in found[user]
    for user in ("owner", "master"):
        assert all(f'data-action="{action}"' in found[user] for action in ("run", "pause", "delete"))
    assert "every day at 06:00 &middot; next at 99 &middot; 1 run, the last" in found["ana"]
    assert '<span class="pill">background</span>' in found["ana"] and "2 subscribers" in found["ana"]
    assert 'data-action="subscribe"' in found["other"] and "dan@example.org" not in found["other"]  # of another one
    assert 'href="#/recurring/hep-ml-papers"' in found["ana"]  # its page: its runs and goal, its owner's edit


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_its_owner_edits_a_recurring_swarm_in_the_form_of_a_new_swarm_filled_in(tmp_path):
    page = FRONT.read_text()
    form = page[page.index("// The form of a swarm:") : page.index("// Set up the form of `swarmForm`")]
    times = page[page.index("// A time of a recurring swarm") : page.index("// The times of the rows")]
    code = """(() => {
      const options = {title_chars: 300, budget_usd: 0, budget_gpu_hours: 0, time_limit_minutes: 0,
        wrap_up_percent: 80, mail: true, prompts: "config", runner: {host: "pc18"}};
      const values = {name: "hep-ml-papers", title: "New HEP ML papers", description: "Add <every> paper.", background: true,
        budget_usd: 2, time_limit_minutes: 120, times: [{day: "monday", at: "05:00"}, {day: "friday", at: "05:30"}]};
      return {edit: swarmForm(options, values), fresh: swarmForm(options, null)};
    })()"""
    found = run_front(tmp_path, code, prelude=form + times)
    edit, fresh = found["edit"], found["fresh"]
    assert 'value="hep-ml-papers" readonly' in edit and 'value="New HEP ML papers"' in edit
    assert "Add &lt;every&gt; paper.</textarea>" in edit and '<input type="checkbox" checked name="background">' in edit
    assert 'name="budget_usd" type="number" min="0" step="1" value="2"' in edit
    assert 'name="time_hours" type="number" min="0" step="0.25" value="2"' in edit
    assert '<option value="monday" selected>Every Monday</option>' in edit and 'value="05:30"' in edit
    assert 'name="repeat" checked disabled' in edit and "Save the changes" in edit
    assert 'name="seat"' not in edit and 'name="email"' not in edit  # nobody plays its Admin; subscribers get mail
    assert (
        'name="seat"' in fresh and 'name="email"' in fresh and "Open the subforum" in fresh and "readonly" not in fresh
    )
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
      const swarmForm = (options, values) => `<form>${values.name} ${values.times.length}</form>`;
      const api = async (path) => path === "/api/new" ? {} : {name: "hep-ml-papers", owner: "jang", title: "New HEP ML papers",
        when: "every day at 06:00", paused: false, next: 99, runs: 0, subscribers: 0, times: [{day: "day", at: "06:00"}],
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


def test_a_recurring_swarm_from_the_website_opens_its_runs_and_mails_their_reports(swarm, runner, monkeypatch):  # noqa: F811
    daemon, _, url = swarm
    sent = []
    monkeypatch.setattr(daemon_module, "send", lambda settings, to, subject, text: sent.append((to, subject, text)))
    monkeypatch.setattr(hub_module, "WAKE_TIMEOUT", 1.0)  # a closing run waits that long for its Admin's wake
    token, bob = runner.token, daemon.board.user_token("bob")
    times = [{"day": "thursday", "at": "12:00"}, {"day": "monday", "at": "13:00"}]
    long = f"{FORM['description']} {'Check each paper twice. ' * 900}".strip()  # a goal has no limit
    data = {**FORM, "description": long, "times": times}
    made = httpx.post(f"{url}/api/recurring", params={"token": token}, json=data, timeout=60)
    assert made.status_code == 200, made.text
    assert made.json()["when"] == "every Thursday at 12:00 and every Monday at 13:00"
    front = httpx.get(f"{url}/api/front", params={"token": token}).json()
    assert front["recurring"][0]["name"] == "hep-ml-papers" and front["subscribed"] == {
        "hep-ml-papers": "me@example.org"
    }
    theirs = httpx.get(f"{url}/api/front", params={"token": bob}).json()
    assert theirs["subscribed"] == {} and "me@example.org" not in json.dumps(theirs)  # nobody sees another's address
    said = httpx.post(
        f"{url}/api/recurring/hep-ml-papers/subscribe", params={"token": bob}, json={"email": "bob@example.org"}
    )
    assert said.status_code == 200, said.text
    for action, status in (("run", 403), ("pause", 403), ("delete", 403), ("fly", 404)):
        assert (
            httpx.post(f"{url}/api/recurring/hep-ml-papers/{action}", params={"token": bob}, json={}).status_code
            == status
        )
    for wrong, why in (({"name": "Hep"}, "3 to 50"), ({"name": "papers-2", "email": "me"}, "An email address")):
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
    assert board.get("background") == "1" and board.get("email") == ""  # the subscribers get its report
    wait_for(lambda: run in daemon.pool.background)
    listed = httpx.get(f"{url}/api/forums", params={"token": token}).json()
    assert [(item["background"], item["recurring"]) for item in listed if item["forum"] == run] == [
        (True, "hep-ml-papers")
    ]
    daemon.hubs[run].stop()
    wait_for(lambda: len(sent) == 2, 30)
    assert sorted(to for to, _, _ in sent) == ["bob@example.org", "me@example.org"]  # one mail each
    assert all(subject.startswith("F9 AI: New HEP ML papers (") for _, subject, _ in sent)
    assert "a subscriber of the recurring swarm hep-ml-papers" in sent[0][2]
    assert "The final report was mailed to 2 of 2 address(es)." in [
        event["reason"] for event in board.events_of(("mail",))
    ]
    recurring = httpx.get(f"{url}/api/recurring", params={"token": token}).json()
    assert (recurring[0]["last"], recurring[0]["runs"]) == (run, 1)
    sent.clear()  # a swarm that runs once mails its report to the address its owner gave
    alone = {key: value for key, value in FORM.items() if key not in ("times", "seat")}
    once = httpx.post(f"{url}/api/forums", params={"token": token}, json={**alone, "name": "once"}, timeout=60)
    assert once.status_code == 200, once.text
    assert daemon.board.scope("once").get("email") == "me@example.org"
    daemon.hubs["once"].stop()
    wait_for(lambda: len(sent) == 1, 30)
    assert sent[0][0] == "me@example.org" and "subscriber" not in sent[0][2]
    details = httpx.get(f"{url}/api/recurring/hep-ml-papers", params={"token": bob}).json()  # its page
    assert details["form"]["title"] == "New HEP ML papers" and "me@example.org" not in json.dumps(details)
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
