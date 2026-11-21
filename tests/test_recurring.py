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

from f9_swarm.config import load_config
from f9_swarm.swarm import daemon as daemon_module
from f9_swarm.swarm import hub as hub_module
from f9_swarm.swarm import mail
from f9_swarm.swarm.board import Board, BoardError
from f9_swarm.swarm.hub import NotFound
from f9_swarm.swarm.lifecycle import SwarmConfig
from f9_swarm.swarm.pool import Pool
from f9_swarm.swarm.powers import Forbidden
from f9_swarm.swarm.recurring import (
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
    """Set the local clock to Ljubljana's, as on the swarm's machine, for the test."""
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
    first = run_goal(entry, None, 10000)
    assert first.startswith(
        "Add the papers.\n\nThis is a run of the recurring swarm hep-ml-papers, which runs every day at 06:00"
    )
    assert first.endswith("This is its first run.") and "email" not in first
    entry.subscribers = {ME: "me@example.org"}
    last = {
        "forum": "hep-ml-papers-20261122-0600", "started": at(2026, 11, 22, 6), "closed": at(2026, 11, 22, 7, 30),
        "report": "Four papers: A, B, C and D.",
    }  # fmt: skip
    goal = run_goal(entry, last, 10000)
    assert "The last run, hep-ml-papers-20261122-0600, ran from 2026-11-22 06:00 to 2026-11-22 07:30." in goal
    assert goal.endswith("Its final report:\n\nFour papers: A, B, C and D.") and "by email" in goal
    cut = run_goal(entry, {**last, "report": "x" * 9000}, 2000)
    assert len(cut) <= 2000 and cut.endswith("x ...")  # what fits of it
    assert run_goal(entry, {**last, "report": "y" * 9000}, 10000).count("y") < 4000  # at most REPORT_CHARS
    assert "It left no final report." in run_goal(entry, {**last, "report": ""}, 10000)


def test_a_recurring_swarm_has_a_name_of_its_own_and_its_times(board):
    schedules = Schedules(board, Opener(), lambda forum: None, set, 10000)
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
    schedules = Schedules(board, opener, last.get, lambda: set(running), 10000)
    listed = schedules.add(ME, FORM, set())
    assert listed["when"] == "every day at 06:00" and listed["subscribers"] == 1 and listed["background"]
    entry = schedules.entries["hep-ml-papers"]
    entry.created = at(2026, 11, 21, 12)
    schedules.step(at(2026, 11, 22, 5, 59))  # its first time after it was made is still to come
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
    assert opener.calls == 1  # once a time
    again = Schedules(board, opener, last.get, lambda: set(running), 10000)
    assert again.entries["hep-ml-papers"].last == "hep-ml-papers-20261122-0600"  # the board keeps it
    running.add("hep-ml-papers-20261122-0600")
    schedules.step(at(2026, 11, 23, 6, 1))  # its last run still runs: this time is skipped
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


def test_a_run_that_does_not_open_is_tried_again_until_it_does(local, board):
    opener = Opener()
    schedules = Schedules(board, opener, lambda forum: None, set, 10000)
    schedules.add(ME, FORM, set())
    entry = schedules.entries["hep-ml-papers"]
    entry.created = at(2026, 11, 21, 12)
    opener.failure = BoardError("Your runner does not run: start it with `f9-swarm login` on your machine.")
    moment = at(2026, 11, 22, 6, 1)
    schedules.step(moment)
    settle(schedules)
    assert entry.error.startswith("The run of hep-ml-papers-20261122-0600 did not open: Your runner does not run")
    assert (opener.calls, entry.slot, entry.runs) == (1, 0.0, 0)
    schedules.step(moment + 60)
    assert opener.calls == 1  # not before RETRY_SECONDS
    opener.failure = None
    schedules.step(moment + RETRY_SECONDS + 1)
    settle(schedules)
    assert opener.opened[-1][1]["name"] == "hep-ml-papers-20261122-0600" and (entry.runs, entry.error) == (1, "")
    board.scope("hep-ml-papers-20261123-0600").set("owner", ME)  # a run that opened before the board kept so
    schedules.step(at(2026, 11, 23, 6, 1))
    settle(schedules)
    assert opener.calls == 3 - 1 and (entry.last, entry.runs) == ("hep-ml-papers-20261123-0600", 2)


def test_its_owner_runs_it_now_pauses_and_deletes_it(local, board):
    opener, running = Opener(), set()
    schedules = Schedules(board, opener, lambda forum: None, lambda: set(running), 10000)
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
    assert opener.calls == 1 and schedules.listing()[0]["paused"] and schedules.listing()[0]["next"] is None
    schedules.pause("hep-ml-papers", ME, False)
    schedules.step(time.time() + 60)  # the times it missed while paused do not run
    assert opener.calls == 1 and schedules.listing()[0]["next"] is not None
    with pytest.raises(Forbidden):
        schedules.pause("hep-ml-papers", "bob", True)
    with pytest.raises(Forbidden):
        schedules.remove("hep-ml-papers", "bob")
    schedules.remove("hep-ml-papers", "bob", master=True)
    assert schedules.entries == {} and load(board.swarm_setting("recurring")) == []


def test_any_user_subscribes_with_their_address_and_sees_only_their_own(board):
    schedules = Schedules(board, Opener(), lambda forum: None, set, 10000)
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
    assert subject == "F9 Swarm: New HEP ML papers (2026-11-23)"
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
    assert message["From"].startswith("F9 Swarm <f9-swarm@") and message.get_content() == text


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
    pool.start("hunt", "bob", "t1", "f9_swarm.swarm.member", [], {}, board.path, "claude", False)
    pool.demand[("papers", "claude")] = (time.time(), ME)  # it waits, holding less than bob: nobody waits for it
    assert pool.admits("hunt", "bob", "claude", None)
    pool.background = set()
    assert not pool.admits("hunt", "bob", "claude", None)  # a swarm like any other: bob, who holds more, waits
    board.close()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_swarms_tab_shows_each_user_their_own_subscription_and_its_owner_the_actions(tmp_path):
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
    assert all(f'data-action="{action}"' in found["owner"] for action in ("run", "pause", "delete"))
    assert 'data-action="delete"' in found["master"] and 'data-action="run"' not in found["master"]
    assert "every day at 06:00 &middot; next at 99 &middot; 1 run, the last" in found["ana"]
    assert '<span class="pill">background</span>' in found["ana"] and "2 subscribers" in found["ana"]
    assert 'data-action="subscribe"' in found["other"] and "dan@example.org" not in found["other"]  # of another one


def test_a_recurring_swarm_from_the_website_opens_its_runs_and_mails_their_reports(swarm, runner, monkeypatch):  # noqa: F811
    daemon, _, url = swarm
    sent = []
    monkeypatch.setattr(daemon_module, "send", lambda settings, to, subject, text: sent.append((to, subject, text)))
    monkeypatch.setattr(hub_module, "WAKE_TIMEOUT", 1.0)  # a closing run waits that long for its Admin's wake
    token, bob = runner.token, daemon.board.user_token("bob")
    data = {**FORM, "times": [{"day": "thursday", "at": "12:00"}, {"day": "monday", "at": "13:00"}]}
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
    for wrong, why in (({"name": "Hep"}, "3 to 50"), ({"description": "x" * 9000}, "at most 4500 characters"),
                       ({"name": "papers-2", "email": "me"}, "An email address")):  # fmt: skip
        refused = httpx.post(f"{url}/api/recurring", params={"token": token}, json={**data, **wrong}, timeout=60)
        assert refused.status_code == 400 and why in refused.json()["error"]
    opened = httpx.post(f"{url}/api/recurring/hep-ml-papers/run", params={"token": token}, json={}, timeout=60)
    run = opened.json()["run"]
    wait_for(lambda: run in daemon.hubs, 60)
    board = daemon.board.scope(run)
    goal = board.get_post(int(board.get("goal_post")))
    assert goal["title"] == "New HEP ML papers" and "This is a run of the recurring swarm hep-ml-papers" in goal["body"]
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
    assert all(subject.startswith("F9 Swarm: New HEP ML papers (") for _, subject, _ in sent)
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
