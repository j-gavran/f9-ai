"""CERN's Indico as its users see it, protected events too, with a personal API token of theirs: what login keeps,
the agents' tools, who may use whose token, and the protected pages that the knowledge base takes.
"""

import json
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_knowledge import (  # noqa: F401  the fixtures
    Fake,
    kb,
    web,
)

from f9_ai.agents.tools import ToolsConfig
from f9_ai.cli import daemon as cli_daemon
from f9_ai.cli import main as cli
from f9_ai.cli import tool_list
from f9_ai.config import load_config
from f9_ai.indico import IndicoConfig, event_of, talks_of
from f9_ai.swarm import indico as indico_module
from f9_ai.swarm import knowledge as knowledge_module
from f9_ai.swarm import mcp as mcp_module
from f9_ai.swarm.board import Board
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.indico import GUIDE, IndicoError, IndicoTools, indico_tools, whoami
from f9_ai.swarm.knowledge import KnowledgeError, Page
from f9_ai.swarm.mcp import BoardServer
from f9_ai.swarm.pool import INDICO, Pool
from f9_ai.swarm.resources import ResourceTools
from f9_ai.swarm.tools import SwarmTools

SETTINGS = IndicoConfig()
TOKEN = "indp_not-a-real-token"  # noqa: S105  a stand-in
EXPORT = "https://indico.cern.ch/export/event/{id}.json?detail=contributions&pretty=no"
SLIDES = "https://indico.cern.ch/event/1752432/contributions/7/attachments/8/9/slides.pdf"
EVENT = {
    "id": "1752432", "title": "A protected meeting", "url": "https://indico.cern.ch/event/1752432/",
    "startDate": {"date": "2026-11-20", "time": "14:00:00", "tz": "Europe/Zurich"},
    "endDate": {"date": "2026-11-20", "time": "16:00:00", "tz": "Europe/Zurich"},
    "location": "CERN", "room": "40/S2-B01", "chairs": [{"fullName": "Doe, Ann", "affiliation": "CERN"}],
    "description": "<p>The <b>weekly</b> meeting.</p>",
    "contributions": [
        {"title": "News", "startDate": {"date": "2026-11-20", "time": "14:30:00"}, "speakers": [], "folders": []},
        {
            "title": "Jet tagging", "startDate": {"date": "2026-11-20", "time": "14:00:00"},
            "speakers": [{"fullName": "Roe, Bob", "affiliation": "IJS"}], "session": "Physics",
            "folders": [{"attachments": [{"filename": "slides.pdf", "size": 2_000_000, "download_url": SLIDES}]}],
        },
    ],
}  # fmt: skip


class Indico:
    """Indico as it answers a token: the pages it has, by address, and what it was asked, with what header."""

    def __init__(self, pages: dict[str, Any]) -> None:
        self.pages = pages
        self.asked: list[tuple[str, str, tuple[str, ...]]] = []

    def __call__(self, url: str, headers: dict[str, str] | None = None, proxy: Any = None, hosts: Any = ()) -> Page:
        self.asked.append((url, (headers or {}).get("Authorization", ""), tuple(hosts)))
        found = self.pages.get(url)
        if isinstance(found, Exception):
            raise found
        if found is None:
            raise KnowledgeError(f"{url} answered HTTP 404.")
        return found


def answer(data: Any) -> Page:
    return Page("https://indico.cern.ch/x", "application/json", json.dumps(data).encode())


def test_the_indico_config_keeps_the_token_in_the_private_folder(tmp_path):
    with pytest.raises(ValueError, match="https URL"):
        IndicoConfig(url="http://indico.cern.ch")
    with pytest.raises(ValueError, match="a file name"):
        IndicoConfig(token_file="secrets/indico.token")  # noqa: S106  a name, not a password
    assert SETTINGS.token(tmp_path) is None and SETTINGS.tokens == "https://indico.cern.ch/user/tokens/"
    (tmp_path / "indico.token").write_text(f"{TOKEN}\n")
    assert SETTINGS.token(tmp_path) == TOKEN
    assert SETTINGS.owns("https://indico.cern.ch/event/1/") and not SETTINGS.owns("http://indico.cern.ch/event/1/")
    assert not SETTINGS.owns("https://indico.cern.ch.example.org/event/1/")  # the token goes to Indico alone


def test_indico_event_lists_an_events_contributions_with_their_files(monkeypatch):
    indico = Indico({EXPORT.format(id="1752432"): answer({"count": 1, "results": [EVENT]})})
    monkeypatch.setattr(indico_module, "fetch", indico)
    tools = IndicoTools(SETTINGS, TOKEN)
    text = tools.call("indico_event", {"event": "https://indico.cern.ch/event/1752432/timetable/"})
    assert text.splitlines()[:5] == [
        "Event 1752432: A protected meeting", "https://indico.cern.ch/event/1752432/",
        "When: 2026-11-20 14:00 to 2026-11-20 16:00; where: CERN, 40/S2-B01", "Chairs: Doe, Ann (CERN)",
        "Description: The weekly meeting.",
    ]  # fmt: skip
    assert "- [2026-11-20 14:00] Jet tagging -- Roe, Bob (IJS) (Physics)\n    file: slides.pdf, 2.0 MB: " in text
    assert text.index("Jet tagging") < text.index("News")  # in their order
    assert indico.asked == [(EXPORT.format(id="1752432"), f"Bearer {TOKEN}", ("indico.cern.ch",))]  # Indico alone
    assert "Contributions: 2, from 1" in tools.call("indico_event", {"event": "1752432", "offset": 1})
    indico.pages[EXPORT.format(id="9")] = answer({"count": 0, "results": []})
    with pytest.raises(IndicoError, match="shows your token no event 9: it does not exist, or your user may not"):
        tools.call("indico_event", {"event": "9"})
    with pytest.raises(IndicoError, match="names no event of Indico"):
        tools.call("indico_event", {"event": "the weekly meeting"})


def test_indico_read_reads_the_pages_and_files_of_indico_alone(monkeypatch):
    page = "https://indico.cern.ch/event/1752432/contributions/7/"
    indico = Indico({
        page: Page(page, "text/html", b"<html><title>Jet tagging</title><main><p>The abstract.</p></main></html>"),
        SLIDES: Page(SLIDES, "application/pdf", b"%PDF-1.5 slides"),
        "https://indico.cern.ch/a.pptx": Page("https://indico.cern.ch/a.pptx", "application/vnd.ms-powerpoint", b"x"),
        "https://indico.cern.ch/event/9/": KnowledgeError(
            "https://auth.cern.ch/auth/realms/cern is not fetched this way: indico.cern.ch alone is."
        ),
    })  # fmt: skip
    monkeypatch.setattr(indico_module, "fetch", indico)
    monkeypatch.setattr(indico_module, "pdf_text", lambda path: "Slide one: jets. " * 2000)
    tools = IndicoTools(SETTINGS, TOKEN)
    assert tools.call("indico_read", {"url": page}) == f"Jet tagging\n{page}\n\nThe abstract."
    slides = tools.call("indico_read", {"url": "/event/1752432/contributions/7/attachments/8/9/slides.pdf"})
    assert slides.startswith(f"{SLIDES}\n\nSlide one: jets.") and "more characters: offset 20000 reads on]" in slides
    assert tools.call("indico_read", {"url": SLIDES, "offset": 20000}).endswith("Slide one: jets.")  # the rest
    assert "which indico_read cannot read: add its address to the knowledge base" in tools.call(
        "indico_read", {"url": "https://indico.cern.ch/a.pptx"}
    )
    with pytest.raises(IndicoError, match=r"asks for a login at https://indico\.cern\.ch/event/9/: your token cannot"):
        tools.call("indico_read", {"url": "https://indico.cern.ch/event/9/"})
    asked = len(indico.asked)
    with pytest.raises(IndicoError, match=r"is no address of indico\.cern\.ch"):
        tools.call("indico_read", {"url": "https://example.org/indico.cern.ch"})
    assert len(indico.asked) == asked  # the token went nowhere


def test_the_token_is_checked_with_indico_before_it_is_kept(monkeypatch):
    indico = Indico({"https://indico.cern.ch/api/user/": answer({"first_name": "Ann", "last_name": "Doe"})})
    monkeypatch.setattr(indico_module, "fetch", indico)
    assert whoami(SETTINGS, TOKEN) == "Ann Doe"
    indico.pages["https://indico.cern.ch/api/user/"] = KnowledgeError(
        "https://indico.cern.ch/api/user/ answered HTTP 401."
    )
    with pytest.raises(
        IndicoError, match=r"does not take the token: make one at https://indico\.cern\.ch/user/tokens/"
    ):
        whoami(SETTINGS, TOKEN)


def test_login_asks_for_your_indico_api_token_and_keeps_it_yours_alone(config_file, tmp_path, monkeypatch, capsys):
    config = load_config(config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""}))
    (tmp_path / "private").mkdir()
    checked = []
    monkeypatch.setattr(cli_daemon, "whoami", lambda settings, token: checked.append(token) or "Ann Doe")
    assert cli_daemon.ask_indico(config, lambda question: "", str) == "Indico is not added; `f9-ai login` asks again."
    said = cli_daemon.ask_indico(config, lambda question: "y", lambda question: f" {TOKEN} ")
    out = capsys.readouterr().out
    path = tmp_path / "private" / "indico.token"
    assert "Get an Indico API token at https://indico.cern.ch/user/tokens/" in out and "Everything (only GET)" in out
    assert said.startswith(f"Indico is added, with your API token in {path}: Indico knows it as Ann Doe.")
    assert path.read_text() == f"{TOKEN}\n" and stat.S_IMODE(path.stat().st_mode) == 0o600 and checked == [TOKEN]
    assert TOKEN not in said and TOKEN not in out  # never shown
    kept = cli_daemon.ask_indico(config, lambda question: "", str)  # what you added is the default
    assert kept == "Your agents and the knowledge base read Indico as you."
    assert (
        cli_daemon.ask_indico(config, lambda question: "n", str).startswith("Indico is removed") and not path.exists()
    )

    def refused(settings, token):
        raise IndicoError("Indico does not take the token: make one at https://indico.cern.ch/user/tokens/.")

    monkeypatch.setattr(cli_daemon, "whoami", refused)
    said = cli_daemon.ask_indico(config, lambda question: "y", lambda question: "a mistyped token")
    assert said.startswith("Indico is not added: Indico does not take the token") and not path.exists()


def test_indico_is_called_on_the_runner_of_the_user_whose_work_it_is_with_their_token(tmp_path):
    (tmp_path / "indico.token").write_text(TOKEN)
    found = indico_tools(SETTINGS, tmp_path)  # your own session's, or your runner's, with your own token
    assert found is not None and found.token == TOKEN
    assert indico_tools(SETTINGS, tmp_path / "nobody") is None  # no token: no tools
    board = Board(tmp_path / "board.db")
    pool = Pool({}, board)
    ann = pool.hello("ann", "pc18", {INDICO: None}, None)
    pool.hello("bob", "pc14", {INDICO: "no Indico API token: `f9-ai login` adds it"}, None)
    assert pool.serves("ann", "indico") and not pool.serves("bob", "indico") and not pool.serves("carol", "indico")
    pool.start("a", "ann", "t1", "m", [], {}, tmp_path / "log", "", True)
    assert ann.jobs[-1]["env"] == {}  # no token, nor a word of one, goes with a process
    assert pool.through_tool("bob", "indico", "indico_event", {"event": "1"}, 1.0) == (
        "fail", "bob has no runner with Indico now: their own runner calls it, with their token.",
    )  # fmt: skip  # nobody else's runner, nor its token, serves bob's work
    called: list[tuple[str, str]] = []
    asking = threading.Thread(
        target=lambda: called.append(pool.through_tool("ann", "indico", "indico_event", {"event": "1752432"}, 5.0))
    )
    asking.start()
    for _ in range(500):
        if ann.jobs and ann.jobs[-1]["kind"] == "tool":
            break
        time.sleep(0.01)
    job = ann.jobs[-1]
    assert (job["service"], job["name"], job["arguments"]) == ("indico", "indico_event", {"event": "1752432"})
    pool.result(ann.token, job["id"], ["done", 0, "Event 1752432: A protected meeting"])
    asking.join(10)
    assert called == [("done", "Event 1752432: A protected meeting")]  # from ann's runner, with ann's token
    status, why, _ = pool.through_indico(SLIDES, "bob", 1.0)
    assert status == "fail" and why == (
        f"Indico protects {SLIDES}, and bob has no runner with an Indico API token now: `f9-ai login` adds one."
    )
    fetched: list[tuple[str, str, bytes]] = []
    asking = threading.Thread(target=lambda: fetched.append(pool.through_indico(SLIDES, "ann", 5.0)))
    asking.start()  # ann's runner fetches it with ann's token, and sends it back in parts, then its result
    for _ in range(500):
        if ann.jobs and ann.jobs[-1]["kind"] == "indico_fetch":
            break
        time.sleep(0.01)
    job = ann.jobs[-1]
    assert (job["kind"], job["url"]) == ("indico_fetch", SLIDES)
    pool.part(ann.token, job["id"], b"%PDF-1.5 ")
    pool.part(ann.token, job["id"], b"slides")
    came = json.dumps({"url": SLIDES, "type": "application/pdf", "charset": "utf-8"})
    pool.result(ann.token, job["id"], ["done", 0, came])
    asking.join(10)
    assert fetched == [("done", came, b"%PDF-1.5 slides")]


def test_the_knowledge_base_takes_a_protected_page_of_indico_through_its_users_runner(kb):  # noqa: F811
    protected = "https://indico.cern.ch/event/1752432/contributions/7/attachments/8/9/talk.pdf"
    sign_in = "https://auth.cern.ch/auth/realms/cern/protocol/openid-connect/auth?client_id=indico-cern"
    kb.fetch.pages[protected] = Page(sign_in, "text/html", b"<html><title>Sign in to CERN</title></html>")
    with pytest.raises(KnowledgeError, match="asks for a CERN login or an access key, and the knowledge base keeps"):
        kb.add(protected, "ann")  # never CERN's sign-in as the document
    asked = []
    kb.through_indico = lambda url, user: asked.append((url, user)) or Page(url, "application/pdf", b"%PDF-1.5 talk")
    kb.owner_of = lambda forum: {"weekly": "ann"}.get(forum, "")
    found = kb.add(protected, "kb-ingester-1", forum="weekly")
    assert asked == [(protected, "ann")]  # with the token of the owner of the subforum, on their runner
    assert found["kind"] == "pdf" and (kb.documents_dir / found["id"] / "paper.pdf").read_bytes() == b"%PDF-1.5 talk"
    kb.fetch.pages[protected.replace("talk", "notes")] = kb.fetch.pages[protected]
    kb.add(protected.replace("talk", "notes"), "bob")  # a person's own: theirs
    assert asked[-1] == (protected.replace("talk", "notes"), "bob")


def test_the_knowledge_base_never_keeps_the_form_for_an_events_access_key(kb):  # noqa: F811
    keyed = "https://indico.cern.ch/event/1738926/contributions/7311119/attachments/3364544/6037075/talk.pdf"
    form = (  # what Indico answers, with HTTP 200 at the file's own address, to who brings no key
        b"<html><title>Indico</title><h1>Access Denied</h1><p>This event is protected with an access key.</p>"
        b'<form action="/event/1738926/key-access" method="post" id="access-key-form"></form></html>'
    )
    kb.fetch.pages[keyed] = Page(keyed, "text/html", form)
    with pytest.raises(KnowledgeError, match="asks for a CERN login or an access key, and the knowledge base keeps"):
        kb.add(keyed, "ann")  # no runner to ask: never the form as the document
    asked = []
    kb.through_indico = lambda url, user: asked.append((url, user)) or Page(url, "text/html", form)
    with pytest.raises(KnowledgeError, match=r"Indico protects .* from ann too"):
        kb.add(keyed, "ann")  # a token that may not see it either
    kb.through_indico = lambda url, user: asked.append((url, user)) or Page(url, "application/pdf", b"%PDF-1.5 talk")
    found = kb.add(keyed, "ann")
    assert asked == [(keyed, "ann"), (keyed, "ann")]
    assert found["kind"] == "pdf" and (kb.documents_dir / found["id"] / "paper.pdf").read_bytes() == b"%PDF-1.5 talk"
    assert not list(kb.documents_dir.glob("web-*"))


def test_the_agents_tools_carry_indicos_when_they_may_read_it(tmp_path, monkeypatch):
    indico = Indico({EXPORT.format(id="1752432"): answer({"count": 1, "results": [EVENT]})})
    monkeypatch.setattr(indico_module, "fetch", indico)
    task = {"id": 1, "kind": "work"}
    agent = SwarmTools(tmp_path, "read", ToolsConfig(), None, task, indico=IndicoTools(SETTINGS, TOKEN))
    names = [schema["function"]["name"] for schema in agent.schemas()]
    assert set(indico_module.SPECS) <= set(names) and GUIDE in agent.instructions()
    assert agent.call("indico_event", '{"event": "1752432"}').startswith("Event 1752432: A protected meeting")
    assert agent.call("indico_read", '{"url": "https://example.org/x"}').startswith(
        "Error: https://example.org/x is no"
    )
    without = SwarmTools(tmp_path, "read", ToolsConfig(), None, task)
    assert "indico_event" not in [schema["function"]["name"] for schema in without.schemas()]
    assert GUIDE not in without.instructions()
    sources = ResourceTools(Path(tmp_path), "none", ToolsConfig(), None)
    sources.indico = IndicoTools(SETTINGS, TOKEN)  # your own Claude Code's, with your own token
    assert set(indico_module.SPECS) <= {schema["function"]["name"] for schema in sources.schemas()}
    assert GUIDE in sources.instructions() and "Event 1752432" in sources.call("indico_event", '{"event": "1752432"}')


def test_a_claude_agent_gets_indicos_tools_from_its_boards_server_as_its_owner_sees_them(tmp_path):
    posted: list[tuple[str, dict[str, Any]]] = []
    tools = {name: [text, schema] for name, (text, schema) in indico_module.SPECS.items()}
    task = {"id": 3, "kind": "work", "title": "Read the meeting"}
    answers = {"/api/tasks/3": task, "/api/state": {"workdir": str(tmp_path)}, "/api/relay/indico": {"tools": tools}}

    def get(path: str, **params: Any) -> Any:
        return answers.get(path, {"tools": {}})

    def post(path: str, data: dict[str, Any], timeout: float = 0) -> Any:
        posted.append((path, data))
        return {"text": "Event 1752432: A protected meeting"}

    client = SimpleNamespace(token="not-a-token", get=get, post=post)  # noqa: S106  the agent's, with the daemon
    served = mcp_module.tools_of(tmp_path, ["3"], client)  # the board's server of its Claude session
    names = {schema["function"]["name"] for schema in served.schemas()}
    assert set(indico_module.SPECS) <= names and not any(name.startswith("aos_") for name in names)
    assert served.call("indico_event", '{"event": "1752432"}') == "Event 1752432: A protected meeting"
    assert posted == [("/api/relay/indico", {"name": "indico_event", "arguments": {"event": "1752432"}})]


def test_a_runner_without_a_token_sends_nothing_to_indico(config_file, tmp_path, monkeypatch):
    from f9_ai.swarm import runner as runner_module

    config = load_config(config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""}))
    (tmp_path / "private").mkdir()
    running = runner_module.Runner(config, None, "")  # its link: the stand-in below
    sent: list[tuple[str, Any]] = []
    running.link = SimpleNamespace(call=lambda method, path, token, data: sent.append((path, data)))

    def never(*args: Any) -> Page:
        raise AssertionError("no token: nothing may go to Indico")

    monkeypatch.setattr(runner_module, "indico_get", never)
    running.indico_fetch({"id": "j1", "url": SLIDES})
    why = f"{running.user} has no Indico API token here: `f9-ai login` adds it."
    assert sent == [("/runner/result", {"id": "j1", "result": ["fail", None, why]})]


SEARCH = "https://indico.cern.ch/search/api/search?"
HITS = {
    "total": 23, "pages": 3,
    "results": [
        {
            "type": "contribution", "title": "Jet tagging with transformers", "url": "/event/1752432/contributions/7/",
            "start_dt": "2026-11-20T14:00:00+00:00", "persons": [{"name": "Bob Roe", "affiliation": "IJS"}],
            "event_path": [{"type": "event", "title": "A protected meeting", "url": "/event/1752432/"}],
            "description": "<p>We tag <b>jets</b>.</p>",
        },
        {
            "type": "event", "title": "ML forum", "url": "/event/9/", "start_dt": "2026-10-01T08:00:00+00:00",
            "persons": [], "event_path": [{"type": "event", "title": "ML forum"}], "description": "",
        },
    ],
}  # fmt: skip


def test_indico_search_finds_talks_files_and_minutes_by_words_with_their_filters(monkeypatch):
    asked = "q=jet+tagging&type=contribution&page=2&start_range=%5B2026-01-01+TO+%2A%5D&person_name=Bob+Roe"
    indico = Indico({
        f"{SEARCH}{asked}&sort=mostrecent": answer(HITS),
        f"{SEARCH}q=minutes+of+nothing&type=event_note&page=1": answer({"total": 0, "pages": 0, "results": []}),
    })  # fmt: skip
    monkeypatch.setattr(indico_module, "fetch", indico)
    tools = IndicoTools(SETTINGS, TOKEN)
    arguments = {"query": " jet tagging ", "since": "2026-01-01", "person": "Bob Roe", "newest": True, "page": 2}
    assert tools.call("indico_search", arguments).splitlines() == [
        "23 contribution hit(s) for 'jet tagging', page 2 of 3:",
        "- [2026-11-20] Jet tagging with transformers -- Bob Roe (IJS) (in A protected meeting)",
        "  https://indico.cern.ch/event/1752432/contributions/7/",
        "  We tag jets.",
        "- [2026-10-01] ML forum",
        "  https://indico.cern.ch/event/9/",
        "[page 3 has the next]",
    ]
    assert indico.asked[0][1:] == (f"Bearer {TOKEN}", ("indico.cern.ch",))  # as the user, to Indico alone
    found = tools.call("indico_search", {"query": "minutes of nothing", "kind": "minutes"})
    assert found == "Indico finds no minutes for 'minutes of nothing'."
    for wrong, why in (
        ({"query": "jets", "since": "last week"}, "Give a day as YYYY-MM-DD, not last week"),
        ({"query": "jets", "kind": "category"}, "Search for event, contribution, file, minutes, not category"),
        ({"query": " "}, "Give the words to search for"),
    ):
        with pytest.raises(IndicoError, match=why):
            tools.call("indico_search", wrong)
    assert len(indico.asked) == 2  # nothing asked of Indico for those


def test_indico_category_lists_a_categorys_events_between_two_days(monkeypatch):
    events = [
        {
            "title": f"Weekly meeting {day}", "url": f"https://indico.cern.ch/event/{day}/",
            "startDate": {"date": f"2026-11-{day:02d}", "time": "14:00:00", "tz": "Europe/Zurich"},
            "location": "CERN", "room": "40/S2-B01" if day == 16 else "",
        }
        for day in range(16, 30)
    ]  # fmt: skip
    indico = Indico({
        "https://indico.cern.ch/export/categ/6725.json?from=-7d&to=%2B14d&order=start&pretty=no": answer(
            {"count": len(events), "results": events}
        ),
        "https://indico.cern.ch/export/categ/1.json?from=today&to=%2B14d&order=start&pretty=no": answer(
            {"count": 0, "results": []}
        ),
    })  # fmt: skip
    monkeypatch.setattr(indico_module, "fetch", indico)
    monkeypatch.setattr(indico_module, "LISTED", 10)
    tools = IndicoTools(SETTINGS, TOKEN)
    text = tools.call("indico_category", {"category": "https://indico.cern.ch/category/6725/", "since": "-7d"})
    assert text.splitlines()[:3] == [
        "Category 6725, from -7d to +14d: 14 event(s)",
        "- [2026-11-16 14:00] Weekly meeting 16 (CERN, 40/S2-B01)",
        "  https://indico.cern.ch/event/16/",
    ]
    assert text.endswith("[4 more: offset 10 lists them]") and "Weekly meeting 26" not in text  # 10 at a time
    rest = tools.call("indico_category", {"category": "6725", "since": "-7d", "offset": 10})
    assert rest.splitlines()[0].endswith(", from 10") and "Weekly meeting 29 (CERN)" in rest
    assert tools.call("indico_category", {"category": "1"}) == (
        "Category 1 has no event that your user sees from today to +14d."
    )
    with pytest.raises(IndicoError, match="Give a day as today, \\+14d, -7d or YYYY-MM-DD, not next week"):
        tools.call("indico_category", {"category": "1", "until": "next week"})
    with pytest.raises(IndicoError, match="names no category of Indico"):
        tools.call("indico_category", {"category": "the ATLAS meetings"})


def test_indico_event_gives_its_timetable_day_by_day(monkeypatch):
    def at(day: str, time: str) -> dict[str, str]:
        return {"date": day, "time": f"{time}:00", "tz": "Europe/Zurich"}

    days = {
        "20261121": {
            "c9": {"entryType": "Contribution", "title": "Summary", "startDate": at("2026-11-21", "09:00"),
                   "endDate": at("2026-11-21", "09:30"), "presenters": [{"firstName": "Ann", "familyName": "Doe"}]},
        },
        "20261120": {
            "b1": {"entryType": "Break", "title": "Coffee", "startDate": at("2026-11-20", "15:00"),
                   "endDate": at("2026-11-20", "15:30")},
            "s1": {
                "entryType": "Session", "title": "Physics", "slotTitle": "", "room": "40/S2-B01",
                "startDate": at("2026-11-20", "14:00"), "endDate": at("2026-11-20", "15:00"),
                "conveners": [{"firstName": "Ann", "familyName": "Doe"}],
                "entries": {
                    "c2": {"entryType": "Contribution", "title": "Jet tagging", "startDate": at("2026-11-20", "14:20"),
                           "endDate": at("2026-11-20", "14:40"), "presenters": [{"firstName": "Bob", "familyName": "Roe"}],
                           "room": "40/S2-B01"},
                    "c1": {"entryType": "Contribution", "title": "News", "startDate": at("2026-11-20", "14:00"),
                           "endDate": at("2026-11-20", "14:20"), "presenters": []},
                },
            },
        },
    }  # fmt: skip
    url = "https://indico.cern.ch/export/timetable/1752432.json?pretty=no"
    indico = Indico({url: answer({"count": 1, "results": {"1752432": days}})})
    monkeypatch.setattr(indico_module, "fetch", indico)
    tools = IndicoTools(SETTINGS, TOKEN)
    text = tools.call("indico_event", {"event": "https://indico.cern.ch/event/1752432/", "timetable": True})
    assert text.splitlines() == [
        "Timetable of event 1752432:",
        "2026-11-20",
        "  14:00-15:00 Session: Physics -- Ann Doe [40/S2-B01]",
        "    14:00 News",
        "    14:20 Jet tagging -- Bob Roe",
        "  15:00-15:30 Break: Coffee",
        "2026-11-21",
        "  09:00 Summary -- Ann Doe",
    ]
    assert indico.asked == [(url, f"Bearer {TOKEN}", ("indico.cern.ch",))]
    later = tools.call("indico_event", {"event": "1752432", "timetable": True, "offset": 6})
    assert later.splitlines() == [
        "Timetable of event 1752432, from entry 6:",
        "2026-11-21",
        "  09:00 Summary -- Ann Doe",
    ]
    indico.pages[url.replace("1752432", "9")] = answer({"count": 0, "results": {}})
    with pytest.raises(IndicoError, match="Indico shows your token no timetable of event 9"):
        tools.call("indico_event", {"event": "9", "timetable": True})


def test_claude_code_sees_indicos_tools_only_when_you_added_a_token(config_file, tmp_path, monkeypatch, capsys):
    path = str(config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""}))
    (tmp_path / "private").mkdir()
    served: list[tuple[set[str], str]] = []

    class Served(BoardServer):
        def serve(self, reader: Any, writer: Any) -> None:  # what Claude Code lists of `f9-ai mcp`
            served.append(({entry["name"] for entry in self.tool_list()}, self.tools.instructions()))

    monkeypatch.setattr(cli, "user_client", lambda config: HubClient(0, ""))  # logged in
    monkeypatch.setattr(cli, "atlas_tools", lambda config: None)
    monkeypatch.setattr(tool_list, "atlas_tools", lambda config: None)
    monkeypatch.setattr(cli, "BoardServer", Served)
    assert cli.main(["mcp", "--config", path]) == 0
    names, instructions = served[-1]
    assert "knowledge_search" in names and not any(name.startswith("indico_") for name in names)
    assert GUIDE not in instructions
    for command in ("list-all-tools", "list-all-mcp-tools"):  # nor do the listings, as with ATLAS Search
        assert cli.main([command, "--config", path]) == 0
        out = capsys.readouterr().out
        assert [line for line in out.splitlines() if "Indico" in line or "indico_" in line] == [
            "  Indico's tools are not listed: you added no Indico API token at f9-ai login."
        ]
    (tmp_path / "private" / "indico.token").write_text(TOKEN)  # login added yours
    assert cli.main(["mcp", "--config", path]) == 0
    names, instructions = served[-1]
    assert set(indico_module.SPECS) <= names and GUIDE in instructions
    for command in ("list-all-tools", "list-all-mcp-tools"):
        assert cli.main([command, "--config", path]) == 0
        out = capsys.readouterr().out
        assert "Indico's tools are not listed" not in out
        for name in indico_module.SPECS:
            assert f"\n    {name} " in out, (command, name)
    yours = out[out.index("\nf9-ai mcp, server") : out.index("\nServer ", out.index("\nf9-ai mcp, server"))]
    assert all(f"\n    {name} " in yours for name in indico_module.SPECS) and GUIDE.split(":")[0] in yours


IML = "https://indico.cern.ch/event/1691500"
PDF = "application/pdf"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def attached(name: str, kind: str = PDF, folder: str = "1") -> dict[str, Any]:
    return {
        "type": "file",
        "filename": name,
        "content_type": kind,
        "download_url": f"{IML}/attachments/{folder}/{name}",
    }


WORKSHOP = {
    "title": "Inter-experimental ML workshop", "url": f"{IML}/", "startDate": {"date": "2026-11-09", "time": "09:00:00"},
    "contributions": [
        {
            "title": "Jet   tagging", "url": f"{IML}/contributions/1/", "startDate": {"date": "2027-01-02"},
            "speakers": [{"first_name": "Bob", "last_name": "Roe", "affiliation": " Jozef  Stefan Institute (SI)"}, {"fullName": "Doe, Ann"}],
            "folders": [{"attachments": [
                attached("jets.pdf"), attached("jets.pptx", PPTX), {"type": "link", "link_url": "https://arxiv.org/abs/2401.00001"},
            ]}],
        },
        {
            "title": "Tracking", "url": f"{IML}/contributions/2/", "startDate": None, "speakers": [],
            "primaryauthors": [{"first_name": "Cy", "last_name": "Poe"}],
            "folders": [{"attachments": [attached("tracks.pptx", PPTX, "2"), attached("eff.png", "image/png", "2")]}],
        },
        {"title": "An abstract alone", "url": f"{IML}/contributions/3/", "description": "<p>We do things.</p>", "folders": []},
        {
            "title": "Nothing to read", "url": f"{IML}/contributions/4/", "description": "",
            "folders": [{"attachments": [{"type": "link", "link_url": "https://example.org/talk"}]}],  # a link alone
        },
        {"title": "Quantized nets (CANCELLED)", "folders": [{"attachments": [attached("q.pdf", folder="5")]}]},
        {"title": "[Canceled] Diffusion", "folders": [{"attachments": [attached("d.pdf", folder="6")]}]},
        {
            "title": "Two notes", "url": f"{IML}/contributions/7/",
            "folders": [{"attachments": [attached("a.pdf", folder="7"), attached("b.PDF", "", folder="7")]}],
        },
        {"title": "The same slides", "folders": [{"attachments": [attached("jets.pdf")]}]},
        {
            "title": "Plots alone", "url": f"{IML}/contributions/9/",
            "folders": [{"attachments": [attached("rate.PNG", "", "9"), attached("photo", "image/jpeg", "9")]}],
        },
    ],
}  # fmt: skip


def test_an_events_talks_come_with_their_titles_speakers_and_days():
    items, left = talks_of(WORKSHOP)
    day = {"date": "2026-11-09", "year": "2026"}  # of the event, for a talk without its own
    assert items == [
        {"url": f"{IML}/attachments/1/jets.pdf", "title": "Jet tagging", "authors": ["Bob Roe", "Ann Doe"],
         "affiliations": ["Jozef Stefan Institute (SI)", ""], "date": "2027-01-02", "year": "2027"},
        {"url": f"{IML}/attachments/2/tracks.pptx", "title": "Tracking", "authors": ["Cy Poe"], "affiliations": [""], **day},
        {"url": f"{IML}/contributions/3/", "title": "An abstract alone", "authors": [], "affiliations": [], **day},
        {"url": f"{IML}/attachments/7/a.pdf", "title": "Two notes (a.pdf)", "authors": [], "affiliations": [], **day},
        {"url": f"{IML}/attachments/7/b.PDF", "title": "Two notes (b.PDF)", "authors": [], "affiliations": [], **day},
    ]  # fmt: skip  # its PDFs, else its other files but images, else its page; a file of two talks, once; its speakers' affiliations
    assert left == [
        "Nothing to read: no file and no abstract",
        "Quantized nets (CANCELLED): cancelled",
        "[Canceled] Diffusion: cancelled",
        "Plots alone: no file and no abstract",  # an image alone, a plot or a photo, is no material
    ]
    files, without = talks_of(WORKSHOP, pages=False)  # files alone: a talk's page is no material
    assert files == [item for item in items if item["title"] != "An abstract alone"]
    assert "An abstract alone: no file" in without and "Nothing to read: no file" in without
    for url, number in (
        (f"{IML}/", "1691500"), (IML, "1691500"), ("https://indico.cern.ch/e/1691500", "1691500"),
        (f"{IML}/timetable/#20261110", "1691500"), (f"{IML}/overview", "1691500"), (f"{IML}/contributions/", "1691500"),
        (f"{IML}/contributions/7351110/", None), (f"{IML}/attachments/1/jets.pdf", None),
        ("https://indico.example.org/event/1691500/", None), ("http://indico.cern.ch/event/1691500/", None),
    ):  # fmt: skip
        assert event_of(SETTINGS, url) == number, url


def test_the_address_of_an_event_adds_every_talk_in_the_background(kb, web):  # noqa: F811
    kb.indico = SETTINGS
    export = "https://indico.cern.ch/export/event/1691500.json?detail=contributions&pretty=no"
    web.pages[export] = answer({"count": 1, "results": [WORKSHOP]})
    for item in talks_of(WORKSHOP)[0]:
        name = item["url"].rsplit("/", 2)[-2]
        abstract = "We train a network on simulated jets and compare it with the data of the detector. " * 8
        page = f"<html><title>An abstract alone</title><main><p>{abstract}</p></main></html>".encode()
        web.pages[item["url"]] = (
            Page(item["url"], "text/html", page) if name == "3" else Page(item["url"], PDF, b"%PDF-1.5 slides")
        )
    there = kb.add(f"{IML}/attachments/7/b.PDF", "bob")  # one is there already
    found = kb.add(f"{IML}/timetable/#20261110", "kb-ingester-1", forum="weekly")
    assert found == {
        "import": {
            "event": "1691500", "title": "Inter-experimental ML workshop", "url": f"{IML}/", "talks": 9, "adding": 4,
            "there": 1, "left_out": talks_of(WORKSHOP)[1],
        }
    }  # fmt: skip
    kb.imports["1691500"].join(10)
    kept = {meta["source"]: meta for meta in (kb.get(row[0]) for row in kb._db.execute("SELECT id FROM documents"))}
    jets = kept[f"{IML}/attachments/1/jets.pdf"]
    assert (jets["title"], jets["authors"], jets["date"], jets["year"]) == (
        "Jet tagging", ["Bob Roe", "Ann Doe"], "2027-01-02", "2027"
    )  # fmt: skip
    assert kept[f"{IML}/contributions/3/"]["title"] == "An abstract alone"
    assert kept[f"{IML}/attachments/7/b.PDF"]["id"] == there["id"] and len(kept) == 5  # the one there, not again
    assert web.asked.count(f"{IML}/attachments/7/b.PDF") == 1
    tracks = kept[f"{IML}/attachments/2/tracks.pptx"]
    assert (tracks["title"], tracks["authors"], tracks["date"], tracks["year"]) == (
        "Tracking", ["Cy Poe"], "2026-11-09", "2026"
    )  # fmt: skip
    assert "Adding 4 file(s) of the 9 talks of Inter-experimental ML workshop 1691500 in the background" in (
        knowledge_module.import_said(found["import"])
    )
    said = knowledge_module.import_said(found["import"])
    assert " 1 there already." in said and "Left out: Nothing to read: no file and no abstract; Quantized" in said


def test_a_protected_events_talks_come_through_the_runner_of_whom_they_are_added_for(kb, web):  # noqa: F811
    kb.indico = SETTINGS
    export = "https://indico.cern.ch/export/event/1752432.json?detail=contributions&pretty=no"
    web.pages[export] = answer({"count": 0, "results": []})  # as Indico answers anyone of an event it protects
    sign_in = "https://auth.cern.ch/auth/realms/cern/protocol/openid-connect/auth"
    event = {**WORKSHOP, "title": "A protected meeting", "contributions": WORKSHOP["contributions"][:1]}
    slides = f"{IML}/attachments/1/jets.pdf"
    web.pages[slides] = Page(sign_in, "text/html", b"<html><title>Sign in</title></html>")
    asked: list[tuple[str, str]] = []

    def through(url: str, user: str) -> Page:
        asked.append((url, user))
        return answer({"count": 1, "results": [event]}) if url == export else Page(url, PDF, b"%PDF-1.5 secret")

    with pytest.raises(KnowledgeError, match="Indico shows no event 1752432: it does not exist, or ann may not see"):
        kb.add("https://indico.cern.ch/event/1752432/", "ann")  # no runner to ask
    kb.through_indico = through
    kb.owner_of = lambda forum: {"weekly": "ann"}.get(forum, "")
    found = kb.add("https://indico.cern.ch/event/1752432/", "kb-ingester-1", forum="weekly")
    kb.imports["1752432"].join(10)
    assert found["import"]["title"] == "A protected meeting" and found["import"]["adding"] == 1
    assert asked == [(export, "ann"), (slides, "ann")]  # as the owner of the subforum sees them, with their token

    def refused(url: str, user: str) -> Page:
        raise KnowledgeError(f"Indico protects {url}, and bob has no runner with an Indico API token now.")

    kb.through_indico = refused
    with pytest.raises(KnowledgeError, match=r"Indico shows no event 1752432 to anyone: Indico protects .*, and bob"):
        kb.add("https://indico.cern.ch/event/1752432/", "bob")


def test_an_event_is_added_once_at_a_time_and_the_agents_hear_of_it(kb, web, tmp_path):  # noqa: F811
    kb.indico = SETTINGS
    export = "https://indico.cern.ch/export/event/1691500.json?detail=contributions&pretty=no"
    event = {**WORKSHOP, "contributions": WORKSHOP["contributions"][:1]}
    web.pages[export] = answer({"count": 1, "results": [event]})
    slides = f"{IML}/attachments/1/jets.pdf"
    going, release = threading.Event(), threading.Event()
    fetch = kb.fetch

    def slow(url: str, headers: dict[str, str]) -> Page:
        if url == slides:
            going.set()
            release.wait(10)
            return Page(url, PDF, b"%PDF-1.5 slides")
        return fetch(url, headers)

    kb.fetch = slow
    kb.add(f"{IML}/", "ann")
    assert going.wait(10)
    with pytest.raises(KnowledgeError, match="The talks of event 1691500 are being added already"):
        kb.add(f"{IML}/", "bob")
    release.set()
    kb.imports["1691500"].join(10)
    said = {"event": "1691500", "title": "IML", "talks": 7, "adding": 3, "there": 0, "left_out": []}
    client = SimpleNamespace(post=lambda path, data, timeout=0: {"import": said})
    task = {"id": 1, "kind": "work", "role_kinds": ["work"], "skill_tools": ["knowledge_add"]}
    agent = SwarmTools(tmp_path, "read", ToolsConfig(), client, task)  # a researcher's, whose skill gives it
    assert agent.call("knowledge_add", json.dumps({"source": f"{IML}/"})) == knowledge_module.import_said(said)
    assert knowledge_module.import_said(said).startswith("Adding 3 file(s) of the 7 talks of IML 1691500")
