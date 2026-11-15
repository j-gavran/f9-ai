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

from f9_swarm.agents.runs import Run
from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.cli import daemon as cli_daemon
from f9_swarm.config import load_config
from f9_swarm.indico import INDICO_VARIABLE, IndicoConfig
from f9_swarm.swarm import indico as indico_module
from f9_swarm.swarm import member
from f9_swarm.swarm.board import Board
from f9_swarm.swarm.indico import GUIDE, IndicoError, IndicoTools, indico_tools, whoami
from f9_swarm.swarm.knowledge import KnowledgeError, Page
from f9_swarm.swarm.pool import INDICO, Pool
from f9_swarm.swarm.resources import ResourceTools
from f9_swarm.swarm.tools import SwarmTools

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
    assert (
        cli_daemon.ask_indico(config, lambda question: "", str) == "Indico is not added; `f9-swarm login` asks again."
    )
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


def test_a_process_reads_indico_when_its_owner_added_a_token_with_its_runners_users(tmp_path, monkeypatch):
    monkeypatch.delenv(INDICO_VARIABLE, raising=False)
    (tmp_path / "indico.token").write_text(TOKEN)
    assert indico_tools(SETTINGS, tmp_path) is None  # the owner of its subforum added none, as its pool said
    found = indico_tools(SETTINGS, tmp_path, gate=False)  # your own session, with your own token
    assert found is not None and found.token == TOKEN
    monkeypatch.setenv(INDICO_VARIABLE, "1")
    found = indico_tools(SETTINGS, tmp_path)
    assert found is not None and found.token == TOKEN
    assert indico_tools(SETTINGS, tmp_path / "nobody") is None  # its runner's user added none: nobody else's serves
    board = Board(tmp_path / "board.db")
    pool = Pool({}, board)
    ann = pool.hello("ann", "pc18", {INDICO: None}, None)
    bob = pool.hello("bob", "pc14", {INDICO: "no Indico API token: `f9-swarm login` adds it"}, None)
    pool.start("a", "ann", "t1", "m", [], {}, tmp_path / "log", "", True)
    pool.start("b", "bob", "t2", "m", [], {}, tmp_path / "log", "", True)
    assert ann.jobs[-1]["env"] == {INDICO_VARIABLE: "1"} and bob.jobs[-1]["env"] == {}  # its owner added a token
    status, why, _ = pool.through_indico(SLIDES, "bob", 1.0)
    assert status == "fail" and why == (
        f"Indico protects {SLIDES}, and bob has no runner with an Indico API token now: `f9-swarm login` adds one."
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
    with pytest.raises(KnowledgeError, match="asks for a CERN login, and the knowledge base keeps nothing of it"):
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


def test_the_agents_tools_carry_indicos_when_they_may_read_it(tmp_path, monkeypatch):
    indico = Indico({EXPORT.format(id="1752432"): answer({"count": 1, "results": [EVENT]})})
    monkeypatch.setattr(indico_module, "fetch", indico)
    task = {"id": 1, "kind": "work"}
    agent = SwarmTools(tmp_path, "read", ToolsConfig(), None, task, indico=IndicoTools(SETTINGS, TOKEN))
    names = [schema["function"]["name"] for schema in agent.schemas()]
    assert {"indico_event", "indico_read"} <= set(names) and GUIDE in agent.instructions()
    assert agent.call("indico_event", '{"event": "1752432"}').startswith("Event 1752432: A protected meeting")
    assert agent.call("indico_read", '{"url": "https://example.org/x"}').startswith(
        "Error: https://example.org/x is no"
    )
    without = SwarmTools(tmp_path, "read", ToolsConfig(), None, task)
    assert "indico_event" not in [schema["function"]["name"] for schema in without.schemas()]
    assert GUIDE not in without.instructions()
    sources = ResourceTools(Path(tmp_path), "none", ToolsConfig(), None)
    sources.indico = IndicoTools(SETTINGS, TOKEN)  # your own Claude Code's, with your own token
    assert {"indico_event", "indico_read"} <= {schema["function"]["name"] for schema in sources.schemas()}
    assert GUIDE in sources.instructions() and "Event 1752432" in sources.call("indico_event", '{"event": "1752432"}')


def test_a_claude_agent_gets_indicos_tools_from_its_boards_server_when_it_may(config_file, tmp_path, monkeypatch):
    path = config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""})
    config = load_config(path)
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "indico.token").write_text(TOKEN)
    sessions: list[Any] = []
    servers: list[dict[str, str]] = []

    class Session:
        def __init__(self, claude: Any, model: Any, effort: Any, options: Any, before_turn: Any = None) -> None:
            sessions.append(options)
            servers.append(json.loads(options.mcp_config.read_text())["mcpServers"]["swarm"]["env"])

        def execute(self, run: Any, store: Any) -> str:
            return "Done."

    monkeypatch.setattr(member, "ClaudeSession", Session)
    (tmp_path / "logs").mkdir()
    task = {"id": 3, "kind": "work"}
    client = SimpleNamespace(token="not-a-token", get=lambda path: {})  # noqa: S106  the session never starts
    monkeypatch.delenv(INDICO_VARIABLE, raising=False)
    run = Run.new("Work.", "full", tmp_path, "Work.")
    member.claude_session(config, config.model("claude"), None, tmp_path, client, task, run, None, None, "Work.")
    assert INDICO_VARIABLE not in servers[0] and "mcp__swarm__indico_read" not in sessions[0].mcp_tools  # owner: none
    monkeypatch.setenv(INDICO_VARIABLE, "1")  # its pool says its owner added a token
    member.claude_session(config, config.model("claude"), None, tmp_path, client, task, run, None, None, "Work.")
    assert servers[1][INDICO_VARIABLE] == "1"
    assert {"mcp__swarm__indico_event", "mcp__swarm__indico_read"} <= set(sessions[1].mcp_tools)
    monkeypatch.setenv("F9_SWARM_CONFIG", str(path))  # the server, as Claude Code starts it: with its user's token
    served = indico_module.indico_from_env()
    assert served is not None and served.token == TOKEN


def test_a_runner_without_a_token_sends_nothing_to_indico(config_file, tmp_path, monkeypatch):
    from f9_swarm.swarm import runner as runner_module

    config = load_config(config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""}))
    (tmp_path / "private").mkdir()
    running = runner_module.Runner(config, None, "")  # its link: the stand-in below
    sent: list[tuple[str, Any]] = []
    running.link = SimpleNamespace(call=lambda method, path, token, data: sent.append((path, data)))

    def never(*args: Any) -> Page:
        raise AssertionError("no token: nothing may go to Indico")

    monkeypatch.setattr(runner_module, "indico_get", never)
    running.indico_fetch({"id": "j1", "url": SLIDES})
    why = f"{running.user} has no Indico API token here: `f9-swarm login` adds it."
    assert sent == [("/runner/result", {"id": "j1", "result": ["fail", None, why]})]
