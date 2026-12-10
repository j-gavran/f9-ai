"""Recurring swarms: the times they run at, their runs, each a subforum whose goal tells what the last run did, the
Mattermost channel the final report of every run is posted to, its subscribers, who get it by mail, and background
swarms, which take only what no other swarm waits for.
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
from f9_ai.swarm import daemon as daemon_module
from f9_ai.swarm import hub as hub_module
from f9_ai.swarm import mail
from f9_ai.swarm.board import Board, BoardError
from f9_ai.swarm.hub import NotFound
from f9_ai.swarm.knowledge import KnowledgeError
from f9_ai.swarm.lifecycle import SwarmConfig
from f9_ai.swarm.mattermost import POST_CHARS, Mattermost, kb_images, linked, parts, report_text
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
    assert "Its final report is its message to the group: it is posted as it stands to the group's chat" in goal
    assert "leave out post and task numbers, costs and how the swarm worked." in goal
    assert "mail" not in goal
    entry.subscribers = {ME: "me@example.org"}  # a subscriber too: the channel and the mail
    both = run_goal(entry, last)
    assert (
        "group's chat channel on Mattermost, which renders Markdown, and mailed as it stands to the subscribers" in both
    )
    entry.form["mattermost"] = ""
    entry.subscribers, entry.addresses = {}, ["list@example.org"]  # an address a master added: the mail alone
    mailed = run_goal(entry, last)
    assert "its message to the group: it is mailed as it stands to the subscribers of this recurring swarm" in mailed
    assert "Mattermost" not in mailed and "leave out post and task numbers" in mailed
    entry.form["mattermost"], entry.addresses = LINK, []
    cut = run_goal(entry, {**last, "report": "y" * 9000})
    assert cut.endswith("y ...") and cut.count("y") < 4000  # at most REPORT_CHARS of it
    assert "It left no final report." in run_goal(entry, {**last, "report": ""})
    entry.form["description"] = "Add the papers. " * 2000  # a goal has no limit: the whole of it, however long
    assert run_goal(entry, last).startswith(entry.form["description"].strip() + "\n\nThis is a run")


def test_a_recurring_swarm_has_a_name_of_its_own_and_its_times(board):
    schedules = Schedules(board, Opener(), lambda forum: None, set)
    for wrong, said in (
        ({"name": "Hep"}, "3 to 50"), ({"name": "x" * 51}, "3 to 50"), ({"times": []}, "Give the times"),
        ({"name": "taken-name"}, "called taken-name already"), ({"email": "me"}, "An email address"),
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
    del kept[0]["addresses"]  # as kept before masters added addresses: it reads, with none
    kept[0]["subscribers"] = {ME: "me@example.org"}
    [entry] = load(json.dumps(kept))
    assert (entry.subscribers, entry.addresses) == ({ME: "me@example.org"}, [])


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
    assert "This is its first run." in data["description"] and "chat channel on Mattermost" in data["description"]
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


def test_any_user_subscribes_with_their_address_and_sees_only_their_own(board):
    schedules = Schedules(board, Opener(), lambda forum: None, set)
    schedules.add(ME, {**FORM, "email": "me@example.org"}, set())  # the address of the form subscribes its owner
    assert "email" not in schedules.entries["hep-ml-papers"].form  # nor does a run get it: the subscribers do
    schedules.subscribe("hep-ml-papers", "bob", " bob@example.org ")
    schedules.subscribe("hep-ml-papers", "ana", "me@example.org")  # an address twice: one mail
    assert schedules.subscribers("hep-ml-papers") == ["bob@example.org", "me@example.org"]
    assert schedules.subscribed("bob") == {"hep-ml-papers": "bob@example.org"} and schedules.subscribed("carol") == {}
    listing = schedules.listing()
    assert listing[0]["subscribers"] == 2 and "@" not in json.dumps(listing)  # nobody sees the others' addresses
    assert "addresses" not in schedules.details("hep-ml-papers")  # nor on its page, but a master
    for wrong, said in ((" ", "Give the email address"), ("bob", "An email address")):
        with pytest.raises(BoardError, match=said):
            schedules.subscribe("hep-ml-papers", "bob", wrong)
    with pytest.raises(NotFound):
        schedules.subscribe("nothing", "bob", "bob@example.org")
    schedules.subscribe("hep-ml-papers", "bob", None)
    assert schedules.subscribed("bob") == {} and schedules.subscribers("hep-ml-papers") == ["me@example.org"]
    assert Schedules(board, Opener(), lambda forum: None, set).subscribed(ME) == {"hep-ml-papers": "me@example.org"}


def test_a_master_adds_and_removes_any_address(board):
    schedules = Schedules(board, Opener(), lambda forum: None, set)
    schedules.add(ME, FORM, set())
    schedules.subscribe("hep-ml-papers", "bob", "bob@example.org")
    assert schedules.add_address("hep-ml-papers", " list@example.org ") == "list@example.org"
    schedules.add_address("hep-ml-papers", "list@example.org")  # once
    schedules.add_address("hep-ml-papers", "bob@example.org")  # bob's too: one mail
    assert schedules.subscribers("hep-ml-papers") == ["bob@example.org", "list@example.org"]
    assert schedules.listing()[0]["subscribers"] == 2
    assert schedules.details("hep-ml-papers", master=True)["addresses"] == [
        {"address": "bob@example.org", "user": "bob"}, {"address": "list@example.org", "user": ""},
    ]  # fmt: skip
    for wrong, said in (("", "Give the email address"), ("list", "An email address")):
        with pytest.raises(BoardError, match=said):
            schedules.add_address("hep-ml-papers", wrong)
    with pytest.raises(NotFound):
        schedules.add_address("nothing", "list@example.org")
    schedules.remove_address("hep-ml-papers", "bob@example.org")  # a user's subscription, and the master's address
    assert schedules.subscribed("bob") == {} and schedules.subscribers("hep-ml-papers") == ["list@example.org"]
    with pytest.raises(NotFound, match=r"go to no bob@example\.org"):
        schedules.remove_address("hep-ml-papers", "bob@example.org")
    schedules.remove_address("hep-ml-papers", "list@example.org")
    kept = Schedules(board, Opener(), lambda forum: None, set)  # as the board keeps it
    assert kept.subscribers("hep-ml-papers") == [] and kept.details("hep-ml-papers", master=True)["addresses"] == []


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


def test_a_final_report_goes_by_mail_as_its_markdown_and_as_html(board, monkeypatch):
    forum = board.scope("hep-ml-papers-20261123-0600")
    forum.set("goal_post", str(forum.post("admin", "goal", "New HEP ML papers", "Add them.", whole=True)))
    report = (
        "# HEP ML papers, **23** Nov &amp; more\n\n**4 new** <script>alert(1)</script>\n\n"
        "- [A](https://arxiv.org/abs/2611.00001): why it matters\n- [bad](javascript:alert(1))\n\n"
        "| Paper | Votes |\n|---|--:|\n| A | 3 |\n\n~~dropped~~"
    )
    forum.set("report_post", str(forum.post("admin", "report", "HEP ML papers", report, whole=True)))
    subject, text = mail.report_mail(forum, "hep-ml-papers-20261123-0600")
    assert subject == "HEP ML papers, 23 Nov & more"  # its heading, as plain text
    assert text == report_text(forum, "hep-ml-papers-20261123-0600") == report  # what the channel gets, alone
    plain = board.scope("plain")
    plain.set("goal_post", str(plain.post("admin", "goal", "Find the bug", "Find it.", whole=True)))
    plain.set("report_post", str(plain.post("admin", "report", "Final report", "It is in the loss.", whole=True)))
    assert mail.report_mail(plain, "plain") == ("Find the bug", "**Find the bug**\n\nIt is in the loss.")
    assert mail.report_mail(board.scope("bare"), "bare")[0] == "bare"  # no goal: the subforum's name
    Server.sent = []
    monkeypatch.setattr(mail.smtplib, "SMTP", Server)
    mail.send(SwarmConfig(), "me@example.org", subject, text, {})
    [message] = Server.sent
    assert (message["To"], message["Subject"], Server.reached) == ("me@example.org", subject, ("localhost", 25))
    assert message["From"].startswith("F9 AI <f9-ai@") and message.get_content_type() == "multipart/alternative"
    plain_part, html_part = message.iter_parts()
    assert plain_part.get_content_type() == "text/plain" and plain_part.get_content().rstrip("\n") == report
    assert html_part.get_content_type() == "text/html"
    page = html_part.get_content()
    assert page.startswith("<!DOCTYPE html>") and "max-width: 760px" in page
    assert "<h1>HEP ML papers, <strong>23</strong> Nov &amp; more</h1>" in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page and "<script>" not in page  # HTML of it shows as text
    assert '<a href="https://arxiv.org/abs/2611.00001">A</a>: why it matters' in page
    assert "[bad](javascript:alert(1))" in page and '<a href="javascript' not in page  # no link that runs a script
    assert '<table style="border-collapse: collapse;' in page and "<s>dropped</s>" in page
    assert '<td style="border: 1px solid #d0d7de; padding: 4px 8px; text-align: left; text-align:right;">3</td>' in page
    for useless in ("$", "GPU-hours", "subscriber", "board", "F9 AI's website"):
        assert useless not in plain_part.get_content()  # the report alone


def test_a_report_shows_an_image_of_the_knowledge_base_in_its_mail_and_links_its_source_on_the_channel(monkeypatch):
    text = (
        "# News\n\n![KAIROS: t0 within 60 ps](kb:pdf-talk/pages/page-05.png)\n\n![A figure](kb:arxiv-1/pages/page-02.png), "
        "![gone](kb:pdf-gone/figures/a.png), ![again](kb:pdf-talk/pages/page-05.png) and ![](kb:pdf-gone/b.png)"
    )
    assert kb_images(text) == [
        ("pdf-talk", "pages/page-05.png"), ("arxiv-1", "pages/page-02.png"), ("pdf-gone", "figures/a.png"),
        ("pdf-gone", "b.png"),
    ]  # fmt: skip  # each once
    slides = "https://indico.cern.ch/event/1/attachments/2/3/kairos.pdf"
    sources = {"pdf-talk": slides, "arxiv-1": "https://arxiv.org/abs/2611.00001", "pdf-gone": ""}
    assert linked(text, sources) == (
        f"# News\n\n[KAIROS: t0 within 60 ps]({slides}#page=5)\n\n[A figure](https://arxiv.org/abs/2611.00001), "
        f"*gone*, [again]({slides}#page=5) and "
    )  # at its page of a PDF, but not of a page that is not one; with no source, its caption alone
    Server.sent = []
    monkeypatch.setattr(mail.smtplib, "SMTP", Server)
    png = b"\x89PNG\r\n\x1a\n the page"
    mail.send(SwarmConfig(), "me@example.org", "News", text, {("pdf-talk", "pages/page-05.png"): (png, "image/png")})
    [message] = Server.sent
    plain, related = message.iter_parts()
    assert plain.get_content().rstrip("\n") == (
        "# News\n\n*KAIROS: t0 within 60 ps*\n\n*A figure*, *gone*, *again* and "
    )  # the image is in the HTML
    assert related.get_content_type() == "multipart/related"
    page, image = related.iter_parts()
    shown = page.get_content()
    assert shown.count('<img src="cid:image-1@f9-ai"') == 2 and 'alt="KAIROS: t0 within 60 ps"' in shown
    assert 'style="max-width: 100%; height: auto;"' in shown and "<em>gone</em>" in shown and "kb:" not in shown
    assert (image["Content-ID"], image.get_content_type(), image.get_filename()) == (
        "<image-1@f9-ai>", "image/png", "page-05.png"
    )  # fmt: skip
    assert image.get_content() == png


class FakeMattermost(BaseHTTPRequestHandler):
    """An incoming webhook of Mattermost as the tests see it: /hooks/k3y9secret posts to the channels llm and
    town-square of its team, and to no other, and names itself when it refuses; the posts it took.
    """

    posts: ClassVar[list] = []
    status = 404  # of a channel it does not post to, as the server answers

    def answer(self, code, body, kind="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/hooks/k3y9secret":
            return self.answer(400, b'{"message": "Invalid webhook.", "status_code": 400}')
        if data.get("channel") not in ("llm", "town-square"):
            said = b"Failed to handle the payload of media type application/json for incoming webhook k3y9secret."
            return self.answer(FakeMattermost.status, b'{"message": "' + said + b'"}')
        FakeMattermost.posts.append(data)
        return self.answer(200, b"ok", "text/plain")

    def log_message(self, *args):
        pass


@pytest.fixture
def mattermost(tmp_path):
    """Return F9 AI's webhook on a fake Mattermost server, of the team ijs, and the server's address."""
    FakeMattermost.posts, FakeMattermost.status = [], 404
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMattermost)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    webhook = tmp_path / "mattermost.webhook"
    webhook.write_text(f"{url}/hooks/k3y9secret\n")
    yield Mattermost(url, "ijs", webhook), url
    server.shutdown()
    server.server_close()


def test_the_message_to_a_channel_is_the_report_alone(board):
    forum = board.scope("hep-ml-papers-20261123-0600")
    forum.set("goal_post", str(forum.post("admin", "goal", "New HEP ML papers", "Add them.", whole=True)))
    report = "# HEP ML papers, 23 Nov\n\n**4 new**\n\n- [A](https://arxiv.org/abs/2611.00001): why it matters"
    forum.set("report_post", str(forum.post("admin", "report", "HEP ML papers", f"{report}\n", whole=True)))
    assert report_text(forum, "hep-ml-papers-20261123-0600") == report  # its own heading, as it stands
    plain = board.scope("plain")
    plain.set("goal_post", str(plain.post("admin", "goal", "Find the bug", "Find it.", whole=True)))
    plain.set("report_post", str(plain.post("admin", "report", "Final report", "It is in the loss.", whole=True)))
    assert report_text(plain, "plain") == "**Find the bug**\n\nIt is in the loss."  # under the goal's title
    other = board.scope("hunt")
    other.set("goal_post", str(other.post("admin", "goal", "Hunt the NaN", "Find it.", whole=True)))
    assert report_text(other, "hunt") == "**Hunt the NaN**\n\nIt ended with no final report."
    found = other.post("worker-1", "conclusion", "The loss is NaN from step 40", "It is.")
    other.update_post(found, verdict="accepted")
    other.post("worker-2", "conclusion", "The data are fine", "They are.")
    assert report_text(other, "hunt") == (
        "**Hunt the NaN**\n\nIt ended with no final report. What it found:\n\n- The loss is NaN from step 40"
    )


def test_a_long_report_goes_as_several_posts_cut_between_lines():
    assert parts("A short report.\n") == ["A short report."] and parts("\n \n") == []
    lines = [f"- paper {number}: " + "x" * 90 for number in range(400)]  # about 40 000 characters
    found = parts("\n".join(lines))
    assert len(found) == 3 and all(len(part) <= POST_CHARS for part in found)
    assert "\n".join(found) == "\n".join(lines)  # every line whole, in order
    long = "y" * (2 * POST_CHARS + 10)  # a line longer than a post is cut
    assert [len(part) for part in parts(long)] == [POST_CHARS, POST_CHARS, 10]


def test_f9_ai_posts_to_the_channels_of_its_webhooks_team_and_says_why_not(mattermost, tmp_path):
    webhook, url = mattermost
    link = f"{url}/ijs/channels/llm"
    assert webhook.ready() and webhook.check("") == "" and webhook.check(f" {link} ") == link
    assert webhook.check(link + "/") == link + "/"
    for wrong in (LINK, f"{url}/ijs/messages/@bob", f"{url}/ijs", f"{url}/ijs/channels/llm/x", "llm"):
        with pytest.raises(BoardError, match="A channel's link is such as"):
            webhook.check(wrong)
    with pytest.raises(BoardError, match="the channels of the team ijs alone"):  # the same name, of another team
        webhook.check(f"{url}/cern/channels/llm")
    report = "\n".join(f"- paper {number}: " + "x" * 90 for number in range(200))
    assert webhook.post(link, report) == 2
    assert [data["channel"] for data in FakeMattermost.posts] == ["llm", "llm"]
    assert "\n".join(data["text"] for data in FakeMattermost.posts) == report
    with pytest.raises(BoardError, match="posts to no channel other of the team ijs: a public one, or a private"):
        webhook.post(f"{url}/ijs/channels/other", "A report.")
    FakeMattermost.status = 500  # another refusal, which names the webhook's key
    with pytest.raises(BoardError, match=r"Mattermost took no post to .*: Failed to handle the payload") as refused:
        webhook.post(f"{url}/ijs/channels/other", "A report.")
    assert str(refused.value).endswith("for incoming webhook ....")  # its log shows no secret
    assert "k3y9secret" not in str(refused.value) and len(FakeMattermost.posts) == 2
    webhook.webhook_file.write_text(f"{url}/hooks/old\n")
    with pytest.raises(BoardError, match="Invalid webhook"):
        webhook.post(link, "A report.")
    webhook.webhook_file.write_text("https://elsewhere.example.org/hooks/k3y9secret\n")  # to its own server alone
    with pytest.raises(BoardError, match=r"no webhook of http://127\.0\.0\.1"):
        webhook.post(link, "A report.")
    nothing = Mattermost(url, "ijs", tmp_path / "no-webhook")
    assert not nothing.ready() and nothing.check(link) == link  # the link is checked all the same
    with pytest.raises(BoardError, match="no Mattermost webhook"):
        nothing.post(link, "A report.")
    assert not Mattermost(url, "", webhook.webhook_file).ready()
    down = tmp_path / "down.webhook"
    down.write_text("http://127.0.0.1:1/hooks/k3y9secret\n")
    with pytest.raises(OSError, match="Connection refused"):
        Mattermost("http://127.0.0.1:1", "ijs", down).post("http://127.0.0.1:1/ijs/channels/llm", "A report.")
    assert len(FakeMattermost.posts) == 2
    assert (SwarmConfig().mattermost_url, SwarmConfig().mattermost_team) == ("https://mattermost.web.cern.ch", "ijs")
    with pytest.raises(ValueError, match="https address"):
        SwarmConfig(mattermost_url="http://mattermost.web.cern.ch")  # never its webhook in the clear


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
        paused: false, next: 99, last: "hep-ml-papers-20261122-0600", runs: 1, error: "", background: true, subscribers: 2,
        channel: "https://mattermost.web.cern.ch/ijs/channels/llm"}, {name: "quiet", owner: "ana", title: "Quiet", when: "every day at 07:00",
        paused: true, next: null, last: "", runs: 0, error: "", background: false, channel: "", subscribers: 1}]};
    """
    )
    code = """(() => {
      const card = (user, master, subscribed) => { front = {...front, user, master, subscribed}; return recurringCard(); };
      return {ana: card("ana", false, {quiet: "ana@example.org"}), owner: card("jang", false, {}),
        master: card("carol", true, undefined)};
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
        'rel="noopener">~llm</a> &middot; 2 subscribers</div>' in papers["ana"]
    )
    assert (
        '<span class="pill">background</span>' in papers["ana"] and "reports to" not in found["ana"].split("Quiet")[1]
    )
    assert "1 run, the last" in papers["ana"] and "~llm</a> &middot; 2 subscribers</div>" in papers["ana"]
    assert (
        'data-action="subscribe"' in papers["ana"] and 'type="email" placeholder="your email address"' in papers["ana"]
    )
    quiet = found["ana"].split("Quiet")[1]  # her own subscription, with her address alone
    assert "Its reports go to ana@example.org" in quiet and 'data-action="unsubscribe"' in quiet
    assert "1 subscriber</div>" in quiet and "ana@example.org" not in papers["ana"]
    assert 'data-action="subscribe"' in found["master"].split("Quiet")[1]  # no subscription of theirs
    assert 'href="#/recurring/hep-ml-papers"' in papers["ana"]  # its page: its runs and goal, its owner's edit


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_its_owner_edits_a_recurring_swarm_in_the_form_of_a_new_swarm_filled_in(tmp_path):
    page = FRONT.read_text()
    form = page[page.index("// The form of a swarm:") : page.index("// Set up the form of `swarmForm`")]
    times = page[page.index("// A time of a recurring swarm") : page.index("// The times of the rows")]
    code = """(() => {
      const options = {title_chars: 300, budget_usd: 0, budget_gpu_hours: 0, time_limit_minutes: 0,
        wrap_up_percent: 80, prompts: "config", runner: {host: "pc18"}, mail: true,
        mattermost: {url: "https://mattermost.web.cern.ch", team: "ijs"}};
      const values = {name: "hep-ml-papers", title: "New HEP ML papers", description: "Add <every> paper.", background: true,
        budget_usd: 2, time_limit_minutes: 120, times: [{day: "monday", at: "05:00"}, {day: "friday", at: "05:30"}],
        mattermost: "https://mattermost.web.cern.ch/ijs/channels/llm"};
      return {edit: swarmForm(options, values), fresh: swarmForm(options, null),
        none: swarmForm({...options, mattermost: null, mail: false}, null)};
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
    assert 'name="email" type="email" autocomplete="email"' in fresh and "subscribes you to the report" in fresh
    assert 'name="mattermost" type="url" value="https://mattermost.web.cern.ch/ijs/channels/llm"' in edit
    assert 'name="seat"' in fresh and "Open the subforum" in fresh and "readonly" not in fresh
    assert 'name="mattermost" type="url" value=""' in fresh and "a Mattermost channel of the team ijs" in fresh
    assert 'placeholder="https://mattermost.web.cern.ch/ijs/channels/name: empty for none"' in fresh
    assert 'name="mattermost"' not in found["none"] and 'name="email"' not in found["none"]  # no account, no mail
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
        subscribers: 2, last: "hep-ml-papers-20261123-0600", form: {title: "New HEP ML papers", description: "Add <every> paper."},
        ...(front.master ? {addresses: [{address: "bob@example.org", user: "bob"}, {address: "list<x>@example.org", user: ""}]} : {})};
    """
    )
    code = """(async () => {
      const page = async (user, master) => { front = {...front, user, master}; mounts = []; return [await viewRecurring("hep-ml-papers"), mounts.length]; };
      return {owner: await page("jang", false), master: await page("carol", true), other: await page("ana", false)};
    })()"""
    found = run_front(tmp_path, code, prelude=prelude)
    for user, mounted in (("owner", 3), ("master", 3)):
        assert "<form>hep-ml-papers 1</form>" in found[user][0] and found[user][1] == mounted  # the form, to save
    assert "You edit it as a master: its runs still open as jang" in found["master"][0]
    assert "as a master" not in found["owner"][0]
    assert "<form>" not in found["other"][0] and found["other"][1] == 0
    assert "Add &lt;every&gt; paper." in found["other"][0]  # its goal, read only
    assert "0 runs reports to https://mm/ijs/channels/llm &middot; 2 subscribers" in found["other"][0]
    master = found["master"][0]  # every address, to add or remove, which the owner and others do not see
    assert "Its subscribers" in master and 'bob@example.org <span class="meta">bob\'s own</span>' in master
    assert 'list&lt;x&gt;@example.org <span class="meta">added by a master</span>' in master
    assert 'data-action="remove-address" data-address="bob@example.org"' in master
    assert 'data-action="add-address"' in master
    assert all("@example.org" not in found[user][0] for user in ("owner", "other"))
    assert "Send its last report again" in master and "The final report of hep-ml-papers-20261123-0600" in master
    assert '<input type="checkbox" data-to="channel"> to its channel' in master
    assert '<input type="checkbox" data-to="mail"> to its 2 subscribers' in master
    assert 'data-action="send-again"' in master and "Send its last report again" not in found["owner"][0]


class Shelf:
    """A knowledge base of the tests with one talk, of slides of a PDF, and its page 5."""

    def get(self, doc):
        if doc != "pdf-talk":
            raise KnowledgeError(f"The knowledge base has no document {doc}.")
        return {"id": doc, "url": "https://indico.example/kairos.pdf"}

    def raw(self, doc, path):
        if (doc, path) != ("pdf-talk", "pages/page-05.png"):
            raise KnowledgeError(f"{doc} has no image {path}.")
        return b"png", "image/png"


def test_a_recurring_swarm_posts_and_mails_the_report_of_each_run(swarm, runner, mattermost, monkeypatch):  # noqa: F811
    daemon, _, url = swarm
    daemon.mattermost, server = mattermost  # F9 AI's webhook on a Mattermost of the tests, never the real one
    sent = []  # and no mail server: the mails it would send
    images = []

    def send(settings, to, subject, text, shown):
        sent.append((to, subject, text))
        images.append(shown)

    monkeypatch.setattr(daemon_module, "send", send)
    link = f"{server}/ijs/channels/llm"
    monkeypatch.setattr(hub_module, "WAKE_TIMEOUT", 1.0)  # a closing run waits that long for its Admin's wake
    token, bob = runner.token, daemon.board.user_token("bob")
    options = httpx.get(f"{url}/api/new", params={"token": token}).json()
    assert options["mattermost"] == {"url": server, "team": "ijs"} and options["mail"] is True
    times = [{"day": "thursday", "at": "12:00"}, {"day": "monday", "at": "13:00"}]
    long = f"{FORM['description']} {'Check each paper twice. ' * 900}".strip()  # a goal has no limit
    data = {**FORM, "description": long, "times": times, "mattermost": link, "email": "me@example.org"}
    made = httpx.post(f"{url}/api/recurring", params={"token": token}, json=data, timeout=60)
    assert made.status_code == 200, made.text
    assert made.json()["when"] == "every Thursday at 12:00 and every Monday at 13:00" and made.json()["channel"] == link
    front = httpx.get(f"{url}/api/front", params={"token": token}).json()
    assert front["recurring"][0]["name"] == "hep-ml-papers"
    assert front["subscribed"] == {"hep-ml-papers": "me@example.org"}  # the form's address subscribes its owner
    theirs = httpx.get(f"{url}/api/front", params={"token": bob}).json()
    assert theirs["subscribed"] == {} and "me@example.org" not in json.dumps(theirs)  # nobody sees another's address
    said = httpx.post(
        f"{url}/api/recurring/hep-ml-papers/subscribe", params={"token": bob}, json={"email": "bob@example.org"}
    )
    assert said.status_code == 200, said.text
    for action, status in (
        ("run", 403), ("pause", 403), ("delete", 403), ("subscribe", 400), ("add-address", 403), ("fly", 404),
    ):  # fmt: skip
        assert (
            httpx.post(f"{url}/api/recurring/hep-ml-papers/{action}", params={"token": bob}, json={}).status_code
            == status
        )
    daemon.settings.masters = ["carol"]  # a master adds any address, which the masters' log keeps
    carol = daemon.board.user_token("carol")
    added = httpx.post(
        f"{url}/api/recurring/hep-ml-papers/add-address", params={"token": carol}, json={"email": "list@example.org"}
    )
    assert added.status_code == 200 and {"address": "list@example.org", "user": ""} in added.json()["addresses"]
    assert "F9 AI's master carol added list@example.org to the subscribers of the recurring swarm hep-ml-papers" in [
        event["reason"] for event in daemon.board.events(limit=20)
    ]
    for wrong, why in (
        ({"name": "Hep"}, "3 to 50"),
        ({"name": "papers-4", "email": "me"}, "An email address"),
        ({"name": "papers-2", "mattermost": f"{server}/cern/channels/llm"}, "the channels of the team ijs alone"),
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
    assert "Its final report is its message to the group" in goal["body"]
    wait_for(lambda: run in daemon.pool.background)
    listed = httpx.get(f"{url}/api/forums", params={"token": token}).json()
    assert [(item["background"], item["recurring"]) for item in listed if item["forum"] == run] == [
        (True, "hep-ml-papers")
    ]
    assert "and mailed as it stands to the subscribers of this recurring swarm" in goal["body"]
    daemon.hubs[run].stop()
    wait_for(lambda: len(FakeMattermost.posts) == 1 and len(sent) == 3, 30)
    [post] = FakeMattermost.posts
    assert post == {"channel": "llm", "text": "**New HEP ML papers**\n\nIt ended with no final report."}
    assert "The final report was posted to its Mattermost channel." in [
        event["reason"] for event in board.events_of(("mattermost",))
    ]
    assert sorted(to for to, _, _ in sent) == ["bob@example.org", "list@example.org", "me@example.org"]  # one each
    assert {(subject, text) for _, subject, text in sent} == {("New HEP ML papers", post["text"])}  # the same message
    wait_for(lambda: board.events_of(("mail",)), 30)
    assert [event["reason"] for event in board.events_of(("mail",))] == [
        "The final report was mailed to 3 of 3 address(es)."
    ]
    recurring = httpx.get(f"{url}/api/recurring", params={"token": token}).json()
    assert (recurring[0]["last"], recurring[0]["runs"]) == (run, 1)
    # A swarm that runs once posts its report to the channel its owner gave, and one without a channel nowhere.
    alone = {key: value for key, value in FORM.items() if key not in ("times", "seat")}
    sent.clear()  # and mails it to the address its owner gave
    once = httpx.post(
        f"{url}/api/forums",
        params={"token": token},
        json={**alone, "name": "once", "mattermost": link, "email": "me@example.org"},
        timeout=60,
    )
    assert once.status_code == 200, once.text
    quiet = httpx.post(f"{url}/api/forums", params={"token": token}, json={**alone, "name": "quiet"}, timeout=60)
    assert quiet.status_code == 200, quiet.text
    assert daemon.board.scope("once").get("mattermost") == link and daemon.board.scope("quiet").get("mattermost") == ""
    daemon.hubs["quiet"].stop()
    daemon.hubs["once"].stop()
    wait_for(lambda: len(FakeMattermost.posts) == 2, 30)
    wait_for(lambda: "quiet" not in daemon.hubs, 30)
    assert FakeMattermost.posts[1]["text"].startswith("**New HEP ML papers**\n") and len(FakeMattermost.posts) == 2
    assert daemon.board.scope("quiet").events_of(("mattermost",)) == []
    wait_for(lambda: len(sent) == 1, 30)
    assert sent[0][0] == "me@example.org" and daemon.board.scope("quiet").events_of(("mail",)) == []
    details = httpx.get(f"{url}/api/recurring/hep-ml-papers", params={"token": bob}).json()  # its page
    assert details["form"]["title"] == "New HEP ML papers" and details["channel"] == link
    assert details["subscribers"] == 3 and "@" not in json.dumps(details)  # but a master's view
    theirs = httpx.get(f"{url}/api/recurring/hep-ml-papers", params={"token": carol}).json()
    assert [each["address"] for each in theirs["addresses"]] == [
        "bob@example.org",
        "list@example.org",
        "me@example.org",
    ]
    removed = httpx.post(
        f"{url}/api/recurring/hep-ml-papers/remove-address", params={"token": carol}, json={"email": "bob@example.org"}
    )
    assert removed.status_code == 200 and daemon.schedules.subscribed("bob") == {}
    # A master sends the last run's report again: to its channel, to its subscribers of now, or both.
    again = f"{url}/api/recurring/hep-ml-papers/send-again"
    posts, mails = len(FakeMattermost.posts), len(sent)
    assert httpx.post(again, params={"token": bob}, json={"channel": True, "mail": True}).status_code == 403
    assert httpx.post(again, params={"token": token}, json={"channel": True}).status_code == 403  # its owner too
    nowhere = httpx.post(again, params={"token": carol}, json={})
    assert nowhere.status_code == 400 and "Say where" in nowhere.json()["error"]
    mailed = httpx.post(again, params={"token": carol}, json={"mail": True}, timeout=60)
    assert mailed.status_code == 200 and mailed.json()["said"] == ["The final report was mailed to 2 of 2 address(es)."]
    assert len(FakeMattermost.posts) == posts and sorted(to for to, _, _ in sent[mails:]) == [
        "list@example.org", "me@example.org",
    ]  # fmt: skip
    posted = httpx.post(again, params={"token": carol}, json={"channel": True}, timeout=60)
    assert posted.json()["said"] == ["The final report was posted to its Mattermost channel."]
    assert FakeMattermost.posts[-1] == post and len(FakeMattermost.posts) == posts + 1 and len(sent) == mails + 2
    told = f"F9 AI's master carol sent the final report of {run} again: The final report was posted"
    assert any(event["reason"].startswith(told) for event in board.events(limit=20))  # in the run's log too
    with monkeypatch.context() as patched:
        patched.setattr(daemon, "open_forums", lambda: {run})
        running = httpx.post(again, params={"token": carol}, json={"mail": True})
    assert running.status_code == 400 and "still runs" in running.json()["error"]
    # A report that shows a slide of the knowledge base: the mails carry it, the channel links to it.
    report = "# HEP ML papers\n\n![The plot](kb:pdf-talk/pages/page-05.png) ![gone](kb:pdf-gone/pages/page-01.png)"
    board.set("report_post", str(board.post("admin", "report", "HEP ML papers", report, whole=True)))
    monkeypatch.setattr(daemon, "knowledge", Shelf())
    images.clear()
    shown = httpx.post(again, params={"token": carol}, json={"channel": True, "mail": True}, timeout=60)
    assert shown.status_code == 200, shown.text
    assert FakeMattermost.posts[-1]["text"] == (
        "# HEP ML papers\n\n[The plot](https://indico.example/kairos.pdf#page=5) *gone*"
    )
    assert images == [{("pdf-talk", "pages/page-05.png"): (b"png", "image/png")}] * 2  # to each subscriber
    edit = {**data, "title": "HEP ML papers", "times": [{"day": "monday", "at": "05:00"}]}
    address = f"{url}/api/recurring/hep-ml-papers/edit"
    assert httpx.post(address, params={"token": bob}, json=edit).status_code == 403
    assert httpx.post(address, params={"token": token}, json={**edit, "times": []}).status_code == 400
    edited = httpx.post(address, params={"token": token}, json=edit, timeout=60)
    assert edited.status_code == 200 and edited.json()["when"] == "every Monday at 05:00"
    crew = {**CREW, "agents": [{"role": "worker", "model": "m", "count": 2}]}
    by_master = httpx.post(address, params={"token": carol}, json={**edit, "crew": crew}, timeout=60)
    assert by_master.status_code == 200 and by_master.json()["owner"] == edited.json()["owner"]
    assert daemon.schedules.entries["hep-ml-papers"].form["crew"] == crew
    assert httpx.post(f"{url}/api/recurring/hep-ml-papers/pause", params={"token": carol}, json={}).status_code == 200
    nothing = daemon.mattermost.webhook_file.with_name("no-webhook")
    daemon.mattermost = Mattermost(server, "ijs", nothing)  # without its webhook, an edit keeps the channel
    kept = httpx.post(address, params={"token": token}, json={**edit, "mattermost": link}, timeout=60)
    assert kept.status_code == 200 and kept.json()["channel"] == link
    wrong = httpx.post(address, params={"token": token}, json={**edit, "mattermost": "llm"}, timeout=60)
    assert wrong.status_code == 400 and "A channel's link is such as" in wrong.json()["error"]
    assert httpx.get(f"{url}/api/new", params={"token": token}).json()["mattermost"] is None
