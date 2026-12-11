"""The daily import of Indico: each run of one recurring swarm starts with the meetings of its day in one
category, but the branches left out, added to the knowledge base as the master who turned it on sees them, and
listed in the run's goal; a master turns it on and off on the Master page.
"""

import json
import shutil
import threading
import time

import pytest
from test_daemon import ME
from test_knowledge import (  # noqa: F401  the fixtures
    kb,
    web,
)
from test_master import call, logged, master, swarm  # noqa: F401  the fixtures
from test_recurring import FORM, Opener, board, local, settle  # noqa: F401  the fixtures
from test_site import FRONT, run_front

from f9_ai.indico import IndicoConfig
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.indico_daily import IndicoDaily
from f9_ai.swarm.knowledge import KnowledgeError, Page
from f9_ai.swarm.recurring import Schedules

SETTINGS = IndicoConfig(
    daily_category="6733",
    daily_skip=["National and institute meetings"],
    daily_swarm="news",
    daily_topics=["atlas"],
    daily_home=["Jozef Stefan Institute"],
)
DAY = "2026-12-08"
ROOT = "https://indico.cern.ch"
LISTING = f"{ROOT}/export/categ/6733.json?from={DAY}&to={DAY}&detail=contributions&pretty=no"
EXPORT = ROOT + "/export/event/{id}.json?detail=contributions&pretty=no"
SIGN_IN = Page(
    "https://auth.cern.ch/auth/realms/cern/protocol/openid-connect/auth", "text/html", b"<title>Sign in</title>"
)
ATLAS = [{"id": 0, "title": "Home"}, {"id": 6740, "title": "Experiments"}, {"id": 6733, "title": "ATLAS Meetings"}]
PATHS = {
    "6733": ATLAS,
    "18714": [*ATLAS, {"id": 6751, "title": "Physics"}, {"id": 18714, "title": "Higgs and Di-Higgs Physics"}],
    "2031": [*ATLAS, {"id": 6869, "title": "National and institute meetings"}, {"id": 2031, "title": "China"}],
    "6848": [*ATLAS, {"id": 6848, "title": "ATLAS Collaboration Weeks"}],
    "2636": [*ATLAS, {"id": 2636, "title": "ATLAS Weekly"}],
}
HIDDEN = "4266"  # a category whose meetings Indico lists but whose page it hides, such as an institute's


def slides(event, name):
    return f"{ROOT}/event/{event}/contributions/1/attachments/2/3/{name}"


def talk(event, title, day, at, name="", speaker="", affiliation="", abstract=""):
    """Return a contribution as Indico exports it: of `day` at `at`, with the file `name` and the abstract if given."""
    files = [{"type": "file", "filename": name, "content_type": "application/pdf", "download_url": slides(event, name)}]
    people = [{"fullName": speaker, "affiliation": affiliation}] if speaker else []
    found = {
        "title": title, "startDate": {"date": day, "time": at}, "speakers": people,
        "folders": [{"attachments": files}] if name else [],
    }  # fmt: skip
    if abstract:
        found.update({"description": abstract, "url": page_of(event)})
    return found


def page_of(event):
    return f"{ROOT}/event/{event}/contributions/9/"


def meeting(number, category, title, day, at, talks):
    return {
        "id": str(number), "categoryId": int(category), "title": title, "url": f"{ROOT}/event/{number}/",
        "startDate": {"date": day, "time": at}, "contributions": talks,
    }  # fmt: skip


EVENTS = [
    meeting(1756494, 18714, "Higgs and Di-Higgs  Plenary", DAY, "10:00:00", [
        talk(1756494, "Introduction", DAY, "10:00:00", "intro.pdf", "Yang, Hongtao", "Stefan University (DE)"),
        talk(1756494, "[HIGP Approval] VBF H->tautau", DAY, "10:30:00", "approval.pdf", "Doe, Ann"),
    ]),
    meeting(1761684, 2031, "IHEP ATLAS group meeting", DAY, "07:30:00", [talk(1761684, "News", DAY, "07:30:00", "a.pdf")]),
    meeting(1739400, 6848, "End-of-the-year physics workshop", "2026-12-07", "15:00:00", [
        talk(1739400, "Opening", "2026-12-07", "15:00:00", "old.pdf"),
        talk(1739400, "Top quark summary", DAY, "09:00:00", "top.pdf", "Roe, Bob", "Jo\u017eef  Stefan Institute (SI)"),
    ]),
    meeting(1700000, 2636, "ATLAS Weekly", DAY, "14:00:00", [
        talk(1700000, "Management news", DAY, "14:00:00", "", "Mandi\u0107, Igor", "Jozef Stefan Institute (SI)",
             "The news of the management."),
        talk(1700000, "Old news (CANCELLED)", DAY, "14:30:00", "", "Mandi\u0107, Igor", "Jozef Stefan Institute (SI)"),
    ]),
    meeting(1639365, 18714, "L1CT Weekly Meetings 2026", "2026-01-01", "08:00:00", [
        talk(1639365, "Week 49", "2026-12-01", "08:00:00", "w49.pdf"),
    ]),
]  # fmt: skip


class Indico:
    """Indico as the runner of a user fetches it with their token: what it was asked, and as whom."""

    def __init__(self):
        self.asked: list[tuple[str, str]] = []
        self.down = False
        self.events = EVENTS

    def __call__(self, url, user):
        self.asked.append((url, user))
        if self.down:
            raise KnowledgeError(f"Indico protects {url}, and {user} has no runner with an Indico API token now.")
        if url == LISTING:
            return answer({"count": len(self.events), "results": self.events})
        if url.startswith(f"{ROOT}/export/categ/6733.json?"):  # another day, such as today's for Run now: no meetings
            return answer({"count": 0, "results": []})
        if url == f"{ROOT}/category/{HIDDEN}/info":
            raise KnowledgeError(f"Indico protects {url}: {url} answered HTTP 403.")
        for number, path in PATHS.items():
            if url == f"{ROOT}/category/{number}/info":
                return answer({"category": {"id": int(number), "path": path}})
        for event in EVENTS:
            if url == EXPORT.format(id=event["id"]):
                return answer({"count": 1, "results": [event]})
        if url.endswith("approval.pdf"):
            raise KnowledgeError(f"Indico answered HTTP 500 at {url}.")
        if url.endswith(".pdf"):
            return Page(url, "application/pdf", b"%PDF-1.5 slides")
        raise KnowledgeError(f"{url} answered HTTP 404.")


def answer(data):
    return Page(f"{ROOT}/x", "application/json", json.dumps(data).encode())


@pytest.fixture
def daily(kb, web, board):  # noqa: F811
    """Return the daily import of a test board into the base `kb`, and the Indico it asks."""
    indico = Indico()
    for event in EVENTS:
        for item in event["contributions"]:
            for folder in item["folders"]:
                for found in folder["attachments"]:
                    web.pages[found["download_url"]] = SIGN_IN  # Indico protects them: they come through a runner
    kb.indico, kb.through_indico = SETTINGS, indico
    return IndicoDaily(SETTINGS, board, kb, indico), indico


def at(day, hour, minute=0):
    return time.mktime(time.strptime(f"{day} {hour:02d}:{minute:02d}", "%Y-%m-%d %H:%M"))


def test_a_run_starts_with_the_meetings_of_the_day_before_but_the_branches_left_out(daily, kb, local):  # noqa: F811
    imports, indico = daily
    assert imports.prepare("hep-ml-papers", at("2026-12-09", 0, 30)) == ""  # another swarm: nothing to import
    with pytest.raises(BoardError, match="The daily import of Indico is off: a master turns it on"):
        imports.prepare("news", at("2026-12-09", 0, 30))
    assert indico.asked == []
    imports.turn("ann", True)
    text = imports.prepare("news", at("2026-12-09", 0, 30))
    ids = kb.ids_of([slides(1756494, "intro.pdf"), slides(1739400, "top.pdf")])
    assert len(ids) == 2
    assert text == "\n".join([
        "## The meetings of ATLAS Meetings on Tuesday 8 December 2026",
        "",
        "From Indico's category ATLAS Meetings, https://indico.cern.ch/category/6733/, all its branches but National "
        "and institute meetings: 3 meetings with 3 files of talks of that day. 2 of the files are in the knowledge "
        "base, as the documents named here; the others did not come.",
        "",
        "### Talks of speakers of Jozef Stefan Institute \N{PARTY POPPER}",
        "",
        "The group's own, with slides or not; those with slides are marked \N{PARTY POPPER} in the list too.",
        "- Top quark summary (Bob Roe), at End-of-the-year physics workshop, https://indico.cern.ch/event/1739400/",
        "- Management news (Igor Mandi\u0107), at ATLAS Weekly, https://indico.cern.ch/event/1700000/contributions/9/",
        "",
        "### ATLAS Collaboration Weeks",
        "",
        "**End-of-the-year physics workshop**, 2026-12-07, https://indico.cern.ch/event/1739400/",
        f"- Top quark summary (Bob Roe) \N{PARTY POPPER}: {ids[slides(1739400, 'top.pdf')]}",
        "",
        "### ATLAS Weekly",
        "",
        "**ATLAS Weekly**, 14:00, https://indico.cern.ch/event/1700000/",
        "- no files",
        "",
        "### Physics / Higgs and Di-Higgs Physics",
        "",
        "**Higgs and Di-Higgs Plenary**, 10:00, https://indico.cern.ch/event/1756494/",
        f"- Introduction (Hongtao Yang): {ids[slides(1756494, 'intro.pdf')]}",
        "- [HIGP Approval] VBF H->tautau (Ann Doe): not in the knowledge base",
    ])  # fmt: skip  # by branch; a talk of another day, of a meeting that started before, stays out
    intro = kb.get(ids[slides(1756494, "intro.pdf")])
    assert (intro["title"], intro["authors"], intro["date"], intro["added_by"], intro["topics"]) == (
        "Introduction", ["Hongtao Yang"], DAY, "ann", ["atlas"]
    )  # fmt: skip
    asked = [url for url, _ in indico.asked]
    assert {user for _, user in indico.asked} == {"ann"}  # as the master who turned it on sees it
    assert not any(url.endswith(("a.pdf", "old.pdf", "w49.pdf")) for url in asked)  # left out, of another day
    assert page_of(1700000) not in asked  # a talk without a file stays out, its abstract alone being no material
    assert EXPORT.format(id="1761684") not in asked and EXPORT.format(id="1700000") not in asked  # nothing to add
    last = imports.state()["last"]
    assert {key: last[key] for key in ("day", "by", "meetings", "skipped", "files", "kept", "failed", "error")} == {
        "day": DAY, "by": "ann", "meetings": 3, "skipped": 1, "files": 3, "kept": 2, "failed": [], "error": "",
    }  # fmt: skip
    assert imports.progress is None and last["finished"] >= last["started"]
    assert imports.prepare("news", at("2026-12-08", 23, 30)) == text  # in the evening, its own day
    again = imports.prepare("news", at("2026-12-09", 6))  # a run tried again: what is there is not fetched again
    assert again == text and asked.count(slides(1756494, "intro.pdf")) == 1
    assert [url for url, _ in indico.asked].count(slides(1756494, "intro.pdf")) == 1
    assert [url for url, _ in indico.asked].count(f"{ROOT}/category/18714/info") == 1  # the paths, kept


def test_a_meeting_in_a_category_indico_hides_stays_out_and_the_import_goes_on(daily, kb, local):  # noqa: F811
    imports, indico = daily
    indico.events = [
        *EVENTS,
        meeting(1762000, HIDDEN, "OSU group meeting", DAY, "16:00:00", [talk(1762000, "Status", DAY, "16:00:00", "osu.pdf")]),
    ]  # fmt: skip
    imports.turn("ann", True)
    text = imports.prepare("news", at("2026-12-09", 0, 30))
    assert "3 meetings with 3 files" in text and "OSU" not in text
    last = imports.state()["last"]
    assert (last["meetings"], last["skipped"], last["kept"], last["error"]) == (3, 1, 2, "")
    info = f"{ROOT}/category/{HIDDEN}/info"
    assert last["failed"] == [f"OSU group meeting: Indico protects {info}: {info} answered HTTP 403."]  # on the page
    assert not any(url.endswith("osu.pdf") for url, _ in indico.asked)


def test_a_run_opens_once_docling_read_the_files_of_its_day(daily, kb, local):  # noqa: F811
    imports, _ = daily
    kb.uses_docling = True  # each PDF waits for Docling's model once it is in
    imports.read_wait, imports.read_poll = 20.0, 0.02
    seen = {}

    def docling():  # reads both files once they wait, as a runner with the model would
        for _ in range(1000):
            with kb._lock:
                waiting = [row[0] for row in kb._db.execute("SELECT doc FROM reading")]
            if len(waiting) == 2 and imports.progress and imports.progress.get("reading"):
                seen["progress"] = dict(imports.progress)
                with kb._lock:
                    kb._db.execute("DELETE FROM reading")
                seen["read"] = time.time()
                return
            time.sleep(0.01)

    reader = threading.Thread(target=docling)
    reader.start()
    imports.turn("ann", True)
    started = time.time()
    imports.prepare("news", at("2026-12-09", 0, 30))
    reader.join()
    assert seen["read"] <= time.time() and time.time() - started < 10  # it waited for Docling, and no longer
    assert seen["progress"]["reading"] == 2 and seen["progress"]["day"] == DAY  # the Master page says so
    assert imports.state()["last"]["unread"] == 0 and imports.progress is None


def test_a_run_waits_for_docling_no_longer_than_its_limit(daily, kb, local):  # noqa: F811
    imports, _ = daily
    kb.uses_docling = True
    imports.read_wait, imports.read_poll = 0.3, 0.02
    imports.turn("ann", True)
    started = time.time()
    text = imports.prepare("news", at("2026-12-09", 0, 30))
    assert time.time() - started >= 0.3 and "3 meetings with 3 files" in text  # it opens without Docling's text
    assert imports.state()["last"]["unread"] == 2 and imports.progress is None


def test_an_import_that_cannot_list_the_day_keeps_why_and_the_run_does_not_open(daily, board, local):  # noqa: F811
    imports, indico = daily
    imports.turn("ann", True)
    indico.down = True
    with pytest.raises(BoardError, match=r"The meetings of 2026-12-08 did not come: Indico protects .*, and ann has"):
        imports.prepare("news", at("2026-12-09", 0, 30))
    assert imports.state()["last"]["error"].startswith("The meetings of 2026-12-08 did not come: Indico protects")
    opener = Opener()
    schedules = Schedules(board, opener, lambda forum: None, set, imports.prepare)
    schedules.add(ME, {**FORM, "name": "news", "times": [{"day": "day", "at": "00:30"}]}, set())
    schedules.run_now("news", ME)
    settle(schedules)
    assert opener.calls == 0 and "did not open: The meetings of" in schedules.entries["news"].error
    indico.down = False
    schedules.run_now("news", ME)
    settle(schedules)
    [(_, form)] = opener.opened
    assert form["name"].startswith("news-") and "\n\n## The meetings of ATLAS Meetings on " in form["description"]
    imports.turn("ann", False)
    assert imports.state()["by"] == ""
    with pytest.raises(BoardError, match="The config names no category of Indico for a daily import"):
        IndicoDaily(IndicoConfig(), board, None, indico).turn("ann", True)
    assert IndicoDaily(IndicoConfig(), board, None, indico).state() is None


def test_the_daily_imports_settings_go_together():
    with pytest.raises(ValueError, match=r"indico\.daily_category and indico\.daily_swarm go together"):
        IndicoConfig(daily_category="6733")
    with pytest.raises(ValueError, match=r"indico\.daily_category is the number of a category, not 'ATLAS'"):
        IndicoConfig(daily_category="ATLAS", daily_swarm="news")
    with pytest.raises(ValueError, match=r"indico\.daily_skip is a list of the titles of branches"):
        IndicoConfig(daily_category="6733", daily_swarm="news", daily_skip="National and institute meetings")
    with pytest.raises(ValueError, match=r"indico\.daily_topics is a list of topics, not 'atlas'"):
        IndicoConfig(daily_category="6733", daily_swarm="news", daily_topics="atlas")
    with pytest.raises(ValueError, match=r"indico\.daily_home is a list of affiliations"):
        IndicoConfig(daily_category="6733", daily_swarm="news", daily_home="Jozef Stefan Institute")
    found = IndicoConfig(
        daily_category=" 6733 ", daily_swarm="news", daily_skip=[" A ", ""], daily_topics=[" atlas "],
        daily_home=["  Jozef  Stefan ", " "],
    )  # fmt: skip
    assert (found.daily_category, found.daily_skip, found.daily_topics) == ("6733", ["A"], ["atlas"])
    assert found.daily_home == ["Jozef Stefan"]


def test_a_master_turns_the_daily_import_on_and_off_on_the_master_page(master):  # noqa: F811
    daemon = master.daemon
    assert call(master, master.mine, "/api/master").json()["indico_daily"] is None  # the config names none
    daemon.indico_daily.settings = SETTINGS
    path = "/api/master/indico/on"
    assert call(master, master.bob, path, {"reason": "news"}).status_code == 403
    assert call(master, master.mine, path, {}).status_code == 400  # without a reason
    done = call(master, master.mine, path, {"reason": "the group wants the news"}).json()["indico_daily"]
    assert (done["by"], done["category"], done["skip"], done["swarm"]) == (
        ME, "6733", ["National and institute meetings"], "news"
    )  # fmt: skip
    assert call(master, master.mine, "/api/master").json()["indico_daily"]["by"] == ME
    assert logged(daemon.board)[0] == (
        f"F9 AI's master {ME} turned the daily import of Indico on, through the runner of {ME}: the group wants the news"
    )
    off = call(master, master.mine, "/api/master/indico/off", {"reason": "a quiet week"}).json()
    assert off["indico_daily"]["by"] == "" and daemon.board.swarm_setting("indico_daily_by") == ""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_master_page_shows_the_daily_import_and_turns_it_on_or_off(tmp_path):
    page = FRONT.read_text()
    card = page[page.index("function indicoDailyCard(daily, act) {") : page.index("// The allocations' form")]
    prelude = (
        card
        + """
      const plural = (count, noun) => `${count} ${noun}${count === 1 ? "" : "s"}`;
      const ago = (when) => `at ${when}`;
      const act = (label, action) => `<a data-master="${action}">${label}</a>`;
      const daily = {category: "6733", url: "https://indico.cern.ch/category/6733/", skip: ["National and institute meetings"],
        swarm: "new-in-atlas", by: "", running: null, last: null};
    """
    )
    code = """({
      none: indicoDailyCard(null, act),
      off: indicoDailyCard(daily, act),
      on: indicoDailyCard({...daily, by: "jang", running: {day: "2026-12-08", done: 4, meetings: 100, started: 7},
        last: {day: "2026-12-07", started: 0, finished: 3600, meetings: 98, files: 180, kept: 177, skipped: 45,
        failed: ["ATLAS Weekly: Indico shows no event 1700000"], error: ""}}, act),
      failed: indicoDailyCard({...daily, by: "jang", last: {day: "2026-12-08", started: 0, finished: 60,
        error: "The meetings of 2026-12-08 did not come: no runner"}}, act),
      reading: indicoDailyCard({...daily, by: "jang", running: {day: "2026-12-08", done: 100, meetings: 100, started: 7,
        reading: 12}, last: {day: "2026-12-07", started: 0, finished: 3600, meetings: 98, files: 180, kept: 177, unread: 3,
        skipped: 0, failed: [], error: ""}}, act),
    })"""
    found = run_front(tmp_path, code, prelude=prelude)
    assert found["none"] == ""  # the config names no category
    assert "<div>Off.</div>" in found["off"] and '<a data-master="indico/on">Turn on</a>' in found["off"]
    assert "No import yet." in found["off"] and "all its branches but National and institute meetings" in found["off"]
    assert (
        "Each run of the recurring swarm new-in-atlas starts by adding the meetings of its day, its own in the evening"
        in found["off"]
    )
    on = found["on"]
    assert "On, through the runner of jang." in on and '<a data-master="indico/off">Turn off</a>' in on
    assert "Adding the meetings of 2026-12-08: 4 of 100, since at 7." in on
    assert (
        "The last, of 2026-12-07, at 3600, in 60 min: 98 meetings, 177 of their 180 files in the knowledge base, "
        "45 meetings of the branches left out." in on
    )
    assert "<summary>1 meeting did not come</summary>" in on and "Indico shows no event 1700000" in on
    assert "The last, of 2026-12-08, at 60: The meetings of 2026-12-08 did not come: no runner" in found["failed"]
    reading = found["reading"]
    assert "The meetings of 2026-12-08 are in; Docling still reads 12 files of them before the run opens" in reading
    assert (
        "177 of their 180 files in the knowledge base, 3 of them not yet read by Docling when the run opened."
        in reading
    )


def test_what_a_run_starts_with_takes_its_time_off_the_runs_time_limit(board):  # noqa: F811
    opener = Opener()
    material = {"news": "## The meetings"}
    schedules = Schedules(board, opener, lambda forum: None, set, lambda name, moment: material.get(name, ""))
    for name in ("news", "quiet"):
        schedules.add(
            ME, {**FORM, "name": name, "time_limit_minutes": 300, "times": [{"day": "day", "at": "23:30"}]}, set()
        )
    now = time.time()
    schedules._open("news", now - 2 * 3600)  # its import took two hours, a retry included
    schedules._open("quiet", now - 2 * 3600)  # nothing to start with: its limit stays
    schedules._open("news", now - 10 * 3600 - 60)
    limits = [form["time_limit_minutes"] for _, form in opener.opened]
    assert 179 < limits[0] <= 180 and limits[1] == 300 and limits[2] == 30  # at least 30 minutes for its work
    assert schedules.entries["news"].form["time_limit_minutes"] == 300  # the form of the next runs is as it was
