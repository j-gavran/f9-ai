"""CERN's CDS as its users see it, ATLAS's internal notes too, with a Kerberos ticket of their CERN account: the config
and the ticket, the sign-in through CERN's single sign-on and where its cookies go, the agents' tools, who may use
whose ticket, what login keeps, and the restricted records of the knowledge base.
"""

import json
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from test_daemon import ME, swarm  # noqa: F401  the fixture
from test_knowledge import (  # noqa: F401  the fixtures
    kb,
    web,
)

from f9_ai import cds as ticket_module
from f9_ai.agents.tools import ToolsConfig
from f9_ai.cds import CdsConfig
from f9_ai.cern.gateway import GatewayError
from f9_ai.cli import daemon as cli_daemon
from f9_ai.cli import main as cli
from f9_ai.cli import tool_list
from f9_ai.config import load_config
from f9_ai.swarm import cds as cds_module
from f9_ai.swarm import knowledge as knowledge_module
from f9_ai.swarm import mcp as mcp_module
from f9_ai.swarm import member
from f9_ai.swarm import runner as runner_module
from f9_ai.swarm.board import Board
from f9_ai.swarm.cds import GUIDE, SPECS, CdsError, CdsSession, CdsTools, cds_tools, cookies_of
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.knowledge import KnowledgeError, Page
from f9_ai.swarm.mcp import BoardServer
from f9_ai.swarm.pool import CDS, Pool
from f9_ai.swarm.resources import ResourceTools
from f9_ai.swarm.roles import CrewAgent
from f9_ai.swarm.tools import SwarmTools

SETTINGS = CdsConfig()
NOTE = "https://cds.cern.ch/record/2811242"
PDF = "http://cds.cern.ch/record/2811242/files/ATL-COM-PHYS-2022-457.pdf"  # as CDS's records name their files
EXPORT = f"{NOTE}/export/xm?ln=en"
LOGIN_PAGE = "https://auth.cern.ch/auth/realms/cern/protocol/openid-connect/auth?client_id=cds&state=1"
KERBEROS = "/auth/realms/cern/broker/kerberos/login?client_id=cds&amp;tab_id=7"  # as the page writes it
PROXY = "http://f9:proxy-password@127.0.0.1:8888"  # the tunnel's, with its password


def field(tag: str, ind1: str = " ", **codes: str) -> str:
    """Return a field of a record in MARCXML."""
    subfields = "".join(f'<subfield code="{code.strip("_")}">{value}</subfield>' for code, value in codes.items())
    return f'<datafield tag="{tag}" ind1="{ind1}" ind2=" ">{subfields}</datafield>'


def record(number: str, *fields: str) -> str:
    """Return record `number` of CDS in MARCXML, with `fields`."""
    return f'<record><controlfield tag="001">{number}</controlfield>{"".join(fields)}</record>'


def collection(*records: str, total: int | None = None) -> bytes:
    """Return an answer of CDS in MARCXML, of its search, with its count of hits, or of a record's export."""
    count = f"<!-- Search-Engine-Total-Number-Of-Results: {total} -->" if total is not None else ""
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>{count}<collection xmlns="http://www.loc.gov/MARC21/slim">'
        f"{''.join(records)}</collection>"
    ).encode()


NOTE_RECORD = record(
    "2811242",
    field("037", a="ATL-COM-PHYS-2022-457"),
    field("100", a="Doe, Ann"),
    field("245", a="Supporting note: the search for doubly charged Higgs bosons"),
    field("269", c="2022-05-30"),
    field("520", a="The note documents the search."),
    field("700", a="Roe, Bob"),
    field("710", g="ATLAS Collaboration"),
    field("856", "4", u=PDF, s="2400000", y="Main note"),
    field("856", "4", u="http://cds.cern.ch/record/2811242/files/fig_01.png", s="1000"),
    field("856", "4", u="https://twiki.cern.ch/twiki/bin/view/AtlasProtected/DoublyCharged", y="Twiki"),
    field("980", a="ATLAS Communications"),
)
PAPER_RECORD = record(
    "2900001",
    field("037", a="arXiv:2611.00001", _9="arXiv"),
    field("037", a="CERN-EP-2026-101"),
    field("245", a="Search for doubly charged Higgs bosons"),
    field("260", c="2026"),
    field("710", g="ATLAS Collaboration"),
)


class Session:
    """A session of CDS that answers by address, without its query, and keeps the addresses it was asked."""

    def __init__(self, pages: dict[str, Page]) -> None:
        self.pages = pages
        self.asked: list[str] = []

    def get(self, url: str, accept: str = "") -> Page:
        self.asked.append(url)
        found = self.pages.get(url.replace("http://", "https://", 1).split("?")[0])  # as CdsSession does
        if found is None:
            raise CdsError(f"{url} answered HTTP 404.")
        return found


class Curl:
    """curl as a sign-in runs it: CDS's login leads to CERN's single sign-on, whose Kerberos login, with the ticket,
    leads back to CDS, which sets the cookie of its session. Each call: its command and environment.
    """

    def __init__(self, page: str = "", end: str = "200 https://cds.cern.ch/", login: str = f"200 {LOGIN_PAGE}") -> None:
        self.page = page or f'<html><a class="btn" id="social-kerberos" href="{KERBEROS}">Kerberos</a></html>'
        self.end, self.login = end, login
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(self, command: list[str], env: dict[str, str], **kwargs: Any) -> SimpleNamespace:
        self.calls.append((command, env))
        jar = Path(command[command.index("--cookie-jar") + 1])
        body = Path(command[command.index("--output") + 1])
        if "--negotiate" not in command:
            body.write_text(self.page)
            jar.write_text("auth.cern.ch\tFALSE\t/auth/realms/cern/\tTRUE\t0\tAUTH_SESSION_ID\tsso-1\n")
            return SimpleNamespace(returncode=0, stdout=self.login, stderr="")
        body.write_text("<html><title>CDS</title></html>")
        cookies = (
            "# Netscape HTTP Cookie File\n"
            "#HttpOnly_cds.cern.ch\tFALSE\t/\tTRUE\t0\tINVENIOSESSION\tcds-1\n"
            "auth.cern.ch\tFALSE\t/auth/realms/cern/\tTRUE\t0\tKEYCLOAK_IDENTITY\tsso-2\n"
        )
        jar.write_text(jar.read_text() + cookies)
        return SimpleNamespace(returncode=0, stdout=self.end, stderr="")


@pytest.fixture
def ticket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return the file of a ticket that holds, in a private folder of the test's own."""
    path = tmp_path / "private" / "cern.krb5cc"
    path.parent.mkdir()
    path.write_bytes(b"a ticket")
    monkeypatch.setattr(cds_module, "has_ticket", lambda found: Path(found).is_file())
    return path


def test_the_cds_config_keeps_the_ticket_in_the_private_folder(config_file, tmp_path):
    for wrong, match in (
        ({"url": "http://cds.cern.ch"}, "cds.url must be an https URL"),
        ({"sso": "auth.cern.ch/auth"}, "cds.sso is the host of the single sign-on"),
        ({"realm": " "}, "cds.realm must name the Kerberos realm"),
        ({"ticket_file": "tickets/cern.krb5cc"}, "cds.ticket_file must be a file name"),
        ({"renewable": "a week"}, "cds.renewable is a lifetime as kinit -r takes it"),
        ({"timeout": 0}, "cds.timeout must be positive"),
    ):
        with pytest.raises(ValueError, match=match):
            CdsConfig(**wrong)
    assert SETTINGS.host == "cds.cern.ch" and SETTINGS.ticket_path(tmp_path) == tmp_path / "cern.krb5cc"
    assert SETTINGS.owns(NOTE) and not SETTINGS.owns(PDF)  # https alone
    assert not SETTINGS.owns("https://cds.cern.ch.example.org/record/1") and not SETTINGS.owns("https://cern.ch/cds")
    config = load_config(config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""}))
    (tmp_path / "private").mkdir()
    assert config.cds == SETTINGS and cds_tools(config.cds, config.cern) is None  # no ticket: no tools
    (tmp_path / "private" / "cern.krb5cc").write_bytes(b"a ticket")
    found = cds_tools(config.cds, config.cern)
    assert found is not None and found.session.ticket == tmp_path / "private" / "cern.krb5cc"


def test_kinit_keeps_the_ticket_which_is_renewed_and_forgotten(tmp_path, monkeypatch):
    ran: list[list[str]] = []
    listed = "Ticket cache: FILE:/somewhere\nDefault principal: adoe@CERN.CH\n\nValid starting  Expires\n"

    def run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        ran.append(command)
        if command[:2] == ["klist", "-s"]:
            return SimpleNamespace(returncode=1)  # it ended
        if command[0] == "klist":
            return SimpleNamespace(returncode=1, stdout=listed)
        if command[:2] == ["kinit", "-R"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="kinit: Ticket expired while renewing credentials\n")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ticket_module.subprocess, "run", run)
    path = SETTINGS.ticket_path(tmp_path)
    assert not ticket_module.has_ticket(path) and ran == []  # no file: nothing asked
    assert ticket_module.sign_in(SETTINGS, tmp_path, "adoe") is None
    assert ran[-1] == ["kinit", "-r", "7d", "-c", f"FILE:{path}", "adoe@CERN.CH"]  # its password on the terminal
    assert ticket_module.sign_in(SETTINGS, tmp_path, "bob@CERN.CH") is None and ran[-1][-1] == "bob@CERN.CH"
    count = len(ran)  # an email address: no kinit
    said = ticket_module.sign_in(SETTINGS, tmp_path, "ann.doe@cern.ch")
    assert said is not None and said.startswith("ann.doe@cern.ch is not a CERN user name: give the name alone")
    assert said.endswith("not your email") and len(ran) == count  # login ends its sentence
    path.write_bytes(b"a ticket")
    assert not ticket_module.has_ticket(path) and ran[-1] == ["klist", "-s", "-c", f"FILE:{path}"]
    assert ticket_module.principal_of(path) == "adoe@CERN.CH"  # even when it ended
    assert ticket_module.renew(path) == "`kinit -R` failed: kinit: Ticket expired while renewing credentials"
    ticket_module.forget(path)
    assert ran[-1] == ["kdestroy", "-c", f"FILE:{path}"] and not path.exists()
    monkeypatch.setattr(ticket_module.subprocess, "run", lambda command, **kwargs: SimpleNamespace(returncode=1))
    assert ticket_module.sign_in(SETTINGS, tmp_path, "adoe") == "kinit did not sign in adoe@CERN.CH"


def test_a_session_signs_in_through_cerns_single_sign_on_and_keeps_cdss_cookies_alone(ticket, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://elsewhere.example.org:3128")  # never the way: the tunnel's alone
    curl = Curl()
    monkeypatch.setattr(cds_module.subprocess, "run", curl)
    session = CdsSession(SETTINGS, ticket, lambda: PROXY)
    session.sign_in()
    assert session.cookies == {"INVENIOSESSION": "cds-1"} and session.signed  # none of the single sign-on's
    (first, _), (second, _) = curl.calls
    assert first[-1] == "https://cds.cern.ch/youraccount/login?referer=https%3A%2F%2Fcds.cern.ch%2F"
    assert "--negotiate" not in first  # the ticket goes to the single sign-on alone
    assert second[-1] == "https://auth.cern.ch/auth/realms/cern/broker/kerberos/login?client_id=cds&tab_id=7"
    assert second[second.index("--negotiate") :][:3] == ["--negotiate", "--user", ":"]
    for command, env in curl.calls:
        assert env["KRB5CCNAME"] == f"FILE:{ticket}" and env["https_proxy"] == PROXY and "HTTPS_PROXY" not in env
        assert not any("proxy-password" in part for part in command)  # in the environment, which no one else sees
        assert command[command.index("--proto-redir") + 1] == "=https"
    assert not Path(first[first.index("--cookie-jar") + 1]).parent.exists()  # the single sign-on's cookies are gone


@pytest.mark.parametrize(
    ("curl", "why"),
    [
        (Curl(login="200 https://cds.cern.ch/youraccount/login"), "CDS's login led to https://cds.cern.ch/youraccount"),
        (Curl(page="<html>Sign in with your password</html>"), "CERN's single sign-on offers no Kerberos login at"),
        (
            Curl(page='<a id="social-kerberos" href="https://evil.example.org/kerberos">x</a>'),
            "leads to https://evil.example.org/kerberos, which is not its own",
        ),
        (
            Curl(end=f"401 {LOGIN_PAGE}"),
            "CERN's single sign-on did not take your Kerberos ticket: HTTP 401 at auth.cern.ch",
        ),
        (
            Curl(end=f"200 {LOGIN_PAGE}"),  # its form of a password: no way back to CDS
            "CERN's single sign-on did not take your Kerberos ticket: HTTP 200 at auth.cern.ch",
        ),
    ],
)
def test_a_sign_in_that_goes_wrong_says_where(ticket, monkeypatch, curl, why):
    monkeypatch.setattr(cds_module.subprocess, "run", curl)
    session = CdsSession(SETTINGS, ticket, lambda: None)  # at CERN: no tunnel
    with pytest.raises(CdsError, match=why.replace(".", r"\.").replace("?", r"\?")):
        session.sign_in()
    assert not session.cookies and all("--negotiate" not in command for command, _ in curl.calls[:1])
    assert all("https_proxy" not in env for _, env in curl.calls)
    if "evil" in why:
        assert len(curl.calls) == 1  # the ticket went nowhere


def test_a_session_needs_a_ticket_that_holds_and_a_way_to_cern(tmp_path, monkeypatch):
    monkeypatch.setattr(cds_module.subprocess, "run", Curl())
    path = tmp_path / "cern.krb5cc"
    with pytest.raises(CdsError, match=r"No CERN login for CDS here: `f9-ai login` adds it\."):
        CdsSession(SETTINGS, path, lambda: None).sign_in()
    path.write_bytes(b"a ticket")
    monkeypatch.setattr(cds_module, "has_ticket", lambda found: False)
    with pytest.raises(CdsError, match=r"The CERN login for CDS here ended: `f9-ai login` renews it\."):
        CdsSession(SETTINGS, path, lambda: None).sign_in()
    monkeypatch.setattr(cds_module, "has_ticket", lambda found: True)

    def no_tunnel() -> str | None:
        raise GatewayError("The eduVPN session is over: sign in again with `f9-ai cern vpn login`.")

    with pytest.raises(CdsError, match="The eduVPN session is over"):
        CdsSession(SETTINGS, path, no_tunnel).sign_in()
    monkeypatch.setattr(
        cds_module.subprocess, "run", lambda command, **kwargs: SimpleNamespace(returncode=6, stdout="", stderr="no")
    )
    with pytest.raises(CdsError, match="could not be fetched: no"):
        CdsSession(SETTINGS, path, lambda: None).sign_in()


def test_cookies_of_a_jar_are_those_of_the_host_and_of_the_domains_above_it(tmp_path):
    jar = tmp_path / "cookies"
    jar.write_text(
        "# Netscape HTTP Cookie File\n"
        "cds.cern.ch\tFALSE\t/\tTRUE\t0\tone\t1\n"
        "#HttpOnly_.cern.ch\tTRUE\t/\tTRUE\t0\ttwo\t2\n"
        "auth.cern.ch\tFALSE\t/\tTRUE\t0\tthree\t3\n"
        "evilcds.cern.ch\tFALSE\t/\tTRUE\t0\tfour\t4\n"
        "a broken line\n"
    )
    assert cookies_of(jar, "cds.cern.ch") == {"one": "1", "two": "2"}
    assert cookies_of(tmp_path / "none", "cds.cern.ch") == {}


def test_a_session_sends_cdss_cookies_to_cds_alone_and_signs_in_again_when_cds_asks(tmp_path, monkeypatch):
    session = CdsSession(SETTINGS, tmp_path / "cern.krb5cc", lambda: PROXY)
    signed: list[float] = []

    def sign_in() -> None:
        signed.append(time.time())
        session.cookies, session.signed = {"INVENIOSESSION": f"cds-{len(signed)}"}, time.time()

    monkeypatch.setattr(session, "sign_in", sign_in)
    fetched: list[tuple[str, dict[str, str], str | None, tuple[str, ...]]] = []
    failures: list[KnowledgeError] = []

    def fetch(url: str, headers: dict[str, str], proxy: str | None, hosts: tuple[str, ...]) -> Page:
        fetched.append((url, headers, proxy, hosts))
        if failures:
            raise failures.pop(0)
        return Page(url, "text/xml", b"<collection/>")

    monkeypatch.setattr(cds_module, "fetch", fetch)
    session.get(PDF, "application/pdf")
    https = PDF.replace("http:", "https:")
    assert fetched == [
        (https, {"Cookie": "INVENIOSESSION=cds-1", "Accept": "application/pdf"}, PROXY, ("cds.cern.ch",))
    ]  # its cookie to CDS alone, at every redirect too
    session.get(NOTE)
    assert len(signed) == 1  # one session for every call
    failures.append(KnowledgeError(f"{LOGIN_PAGE} is not fetched this way: cds.cern.ch alone is."))
    assert session.get(NOTE).url == NOTE and len(signed) == 2  # CDS ended the session: signed in again, once
    assert fetched[-1][1]["Cookie"] == "INVENIOSESSION=cds-2"
    failures.extend([KnowledgeError(f"{NOTE} answered HTTP 401.")] * 2)
    with pytest.raises(CdsError, match=r"CDS asks for a login at .* after a sign-in: your CERN account may not see it"):
        session.get(NOTE)
    assert len(signed) == 3
    failures.append(KnowledgeError(f"{NOTE} answered HTTP 404."))
    with pytest.raises(CdsError, match="answered HTTP 404"):
        session.get(NOTE)
    assert len(signed) == 3  # not a login: no sign-in
    asked = len(fetched)
    with pytest.raises(CdsError, match=r"is no address of cds\.cern\.ch: the CDS tools read it alone"):
        session.get("https://indico.cern.ch/event/1/")
    assert len(fetched) == asked  # its cookies go nowhere else
    session.signed -= cds_module.SESSION_SECONDS + 1
    session.get(NOTE)
    assert len(signed) == 4  # an old session: signed in again first


def test_cds_search_finds_the_records_their_user_sees_the_newest_first():
    hits = Page(f"{SETTINGS.url}/search", "text/xml", collection(NOTE_RECORD, PAPER_RECORD, total=12))
    session = Session({f"{SETTINGS.url}/search": hits})
    tools = CdsTools(SETTINGS, session)  # a stand-in of a session
    found = tools.call(
        "cds_search",
        {"query": "doubly charged", "collection": "ATLAS Communications", "since": "2022-01-01", "until": "2022-12-31"},
    )
    assert parse_qs(urlsplit(session.asked[-1]).query) == {
        "p": ["doubly charged"], "of": ["xm"], "ot": [cds_module.FIELDS], "rg": ["10"], "jrec": ["1"], "so": ["d"],
        "cc": ["ATLAS Communications"], "d1": ["2022-01-01"], "d2": ["2022-12-31"],
    }  # fmt: skip  # never the list of a paper's authors, a megabyte for one of ATLAS
    lines = found.splitlines()
    assert lines[0] == (
        "CDS: 12 records in ATLAS Communications since 2022-01-01 until 2022-12-31 for 'doubly charged', the newest "
        "first; 1 to 2:"
    )
    assert lines[1:5] == [
        "- 2811242: Supporting note: the search for doubly charged Higgs bosons",
        "  ATL-COM-PHYS-2022-457 | 2022-05-30 | first author Ann Doe | ATLAS Collaboration | 1 PDF",
        "  https://cds.cern.ch/record/2811242",
        "  The note documents the search.",
    ]
    assert lines[5:8] == [
        "- 2900001: Search for doubly charged Higgs bosons",
        "  CERN-EP-2026-101 | 2026 | ATLAS Collaboration | no PDF",  # its arXiv id is no report number
        "  https://cds.cern.ch/record/2900001",
    ]
    assert lines[-1] == "[10 more: page 2]"
    tools.call("cds_search", {"query": "doubly charged", "page": 2})
    assert parse_qs(urlsplit(session.asked[-1]).query)["jrec"] == ["11"]
    session.pages[f"{SETTINGS.url}/search"] = Page("", "text/xml", collection(total=0))
    assert tools.call("cds_search", {"query": "nothing"}) == "CDS has no record for 'nothing' that you may see."
    with pytest.raises(CdsError, match="Give a day as YYYY-MM-DD, not 2022-1-1"):
        tools.call("cds_search", {"query": "x", "since": "2022-1-1"})
    with pytest.raises(CdsError, match="Give the words to search for"):
        tools.call("cds_search", {"query": " "})
    with pytest.raises(CdsError, match="No CDS tool cds_post"):
        tools.call("cds_post", {})


def test_cds_record_reads_a_records_details_and_its_files_but_images():
    many = [field("700", a=f"Author{number}, A.") for number in range(24)]
    long_record = record("7", field("245", a="A long list"), field("100", a="First, F."), *many)
    session = Session({
        f"{NOTE}/export/xm": Page(EXPORT, "text/xml", collection(NOTE_RECORD)),
        "https://cds.cern.ch/record/7/export/xm": Page("", "text/xml", collection(long_record)),
        "https://cds.cern.ch/record/5/export/xm": Page("", "text/xml", collection()),
    })  # fmt: skip
    tools = CdsTools(SETTINGS, session)  # a stand-in of a session
    found = tools.call("cds_record", {"record": NOTE})
    assert session.asked == [EXPORT]
    assert found.splitlines() == [
        "Record 2811242 of CDS: Supporting note: the search for doubly charged Higgs bosons",
        NOTE,
        "Report numbers: ATL-COM-PHYS-2022-457",
        "Date: 2022-05-30",
        "Authors: Ann Doe, Bob Roe",
        "Collaboration: ATLAS Collaboration",
        "Collections: ATLAS Communications",
        "Abstract: The note documents the search.",
        "Files: 1, and 1 image",
        f"- ATL-COM-PHYS-2022-457.pdf, 2.4 MB, Main note: {PDF.replace('http:', 'https:')}",
        "Link: Twiki: https://twiki.cern.ch/twiki/bin/view/AtlasProtected/DoublyCharged",
    ]
    assert tools.call("cds_record", {"record": "2811242"}) == found  # by its number too
    assert "Authors: F. First, A. Author0," in tools.call("cds_record", {"record": "7"})
    assert tools.call("cds_record", {"record": "https://cds.cern.ch/record/7"}).count(" and 5 more") == 1
    with pytest.raises(CdsError, match="CDS has no record 5 that you may see"):
        tools.call("cds_record", {"record": "5"})
    with pytest.raises(CdsError, match="atlas names no record of CDS: give its address or its number"):
        tools.call("cds_record", {"record": "atlas"})
    with pytest.raises(CdsError, match="names no record of CDS"):
        tools.call("cds_record", {"record": "https://cds.cern.ch.example.org/record/7"})


def test_cds_read_reads_a_records_first_pdf_or_a_file_from_an_offset(monkeypatch):
    monkeypatch.setattr(cds_module, "pdf_text", lambda path: "x" * 24_000 + "y" * 1000)
    https = PDF.replace("http:", "https:")
    session = Session({
        f"{NOTE}/export/xm": Page(EXPORT, "text/xml", collection(NOTE_RECORD)),
        https: Page(https, "application/pdf", b"%PDF-1.7 the note"),
        "https://cds.cern.ch/record/2900001/export/xm": Page("", "text/xml", collection(PAPER_RECORD)),
        "https://cds.cern.ch/record/1/files/data.zip": Page("", "application/zip", b"PK" * 600_000),
        "https://cds.cern.ch/record/1/files/notes.html": Page(
            "", "text/html", b"<html><head><title>Notes</title></head><body><main><p>The minutes.</p></main></body>"
        ),
    })  # fmt: skip
    tools = CdsTools(SETTINGS, session)  # a stand-in of a session
    found = tools.call("cds_read", {"url": NOTE})
    assert session.asked == [EXPORT, https]  # its record, then its first PDF
    assert found == f"{https}\n\n{'x' * 20_000}\n\n[5000 more characters: offset 20000 reads on]"
    assert tools.call("cds_read", {"url": PDF, "offset": 20_000}) == f"{https}\n\n{'x' * 4000}{'y' * 1000}"
    assert tools.call("cds_read", {"url": PDF, "offset": 30_000}).endswith(
        "[the text ends before offset 30000: 25000 in all]"
    )
    with pytest.raises(CdsError, match="Record 2900001 of CDS has no PDF: cds_record lists its files"):
        tools.call("cds_read", {"url": "2900001"})
    assert tools.call("cds_read", {"url": "https://cds.cern.ch/record/1/files/data.zip"}) == (
        "https://cds.cern.ch/record/1/files/data.zip is a file of application/zip, 1.2 MB, which cds_read cannot "
        "read: add its record to the knowledge base with knowledge_add."
    )
    assert "The minutes." in tools.call("cds_read", {"url": "https://cds.cern.ch/record/1/files/notes.html"})


def test_the_cds_tools_stay_lean_and_the_guide_names_every_one():
    tools = {name: {"name": name, "description": text, "parameters": schema} for name, (text, schema) in SPECS.items()}
    assert len(json.dumps(tools)) < 2000  # every agent of a user with CDS carries them with each request
    assert all(name in GUIDE for name in SPECS) and all(len(text) < 250 for text, _ in SPECS.values())


def test_cds_is_read_on_the_runner_of_the_user_whose_work_it_is_with_their_ticket(config_file, tmp_path, monkeypatch):
    pool = Pool({}, Board(tmp_path / "board.db"))
    ann = pool.hello("ann", "pc18", {CDS: None}, None)
    pool.hello("bob", "pc14", {CDS: "no CERN login for CDS: `f9-ai login` adds it"}, None)
    assert pool.serves("ann", "cds") and not pool.serves("bob", "cds") and not pool.serves("carol", "cds")
    assert pool.through_tool("bob", "cds", "cds_search", {"query": "x"}, 1.0) == (
        "fail", "bob has no runner with CDS now: their own runner calls it, with their token.",
    )  # fmt: skip  # nobody else's runner, nor its ticket, serves bob's work
    assert pool.through_cds(NOTE, "bob", 1.0) == (
        "fail", f"CDS restricts {NOTE}, and bob has no runner signed in to CDS now: `f9-ai login` adds their CERN login.",
        b"",
    )  # fmt: skip
    fetched: list[tuple[str, str, bytes]] = []
    asking = threading.Thread(target=lambda: fetched.append(pool.through_cds(EXPORT, "ann", 5.0)))
    asking.start()  # ann's runner fetches it signed in as ann, and sends it back in parts, then its result
    for _ in range(500):
        if ann.jobs and ann.jobs[-1]["kind"] == "cds_fetch":
            break
        time.sleep(0.01)
    job = ann.jobs[-1]
    assert (job["kind"], job["url"]) == ("cds_fetch", EXPORT)
    pool.part(ann.token, job["id"], b"<collection")
    pool.part(ann.token, job["id"], b"/>")
    came = json.dumps({"url": EXPORT, "type": "text/xml", "charset": "utf-8"})
    pool.result(ann.token, job["id"], ["done", 0, came])
    asking.join(10)
    assert fetched == [("done", came, b"<collection/>")]
    config = load_config(config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""}))
    (tmp_path / "private").mkdir()
    monkeypatch.setattr(runner_module.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    assert runner_module.readiness(config)[CDS] == "no CERN login for CDS: `f9-ai login` adds it"
    path = config.cds.ticket_path(config.cern.private())
    path.write_bytes(b"a ticket")
    monkeypatch.setattr(runner_module, "has_ticket", lambda found: False)
    assert runner_module.readiness(config)[CDS] == "your CERN login for CDS ended: `f9-ai login` renews it"
    monkeypatch.setattr(runner_module, "has_ticket", lambda found: True)
    assert runner_module.readiness(config)[CDS] is None  # at CERN, with no tunnel

    def no_tunnel(settings: Any) -> str | None:
        raise GatewayError("The eduVPN session is over: sign in again with `f9-ai cern vpn login`.")

    monkeypatch.setattr(runner_module, "proxy_url", no_tunnel)
    assert runner_module.readiness(config)[CDS] == (
        "no way to CERN for CDS: The eduVPN session is over: sign in again with `f9-ai cern vpn login`."
    )
    running = runner_module.Runner(config, None, "")
    renewed: list[Path] = []
    monkeypatch.setattr(runner_module, "renew_ticket", lambda found: renewed.append(found) or None)
    monkeypatch.setattr(runner_module, "renew_login", lambda: None)
    running.renew()
    assert renewed == [path]  # every hour, with the runner's own
    path.unlink()
    running.renew()
    assert renewed == [path]  # none to renew
    with pytest.raises(CdsError, match=r"No CERN login for CDS here: `f9-ai login` adds it\."):
        running.call_service("cds", "cds_search", {"query": "x"})  # no ticket: nothing goes to CDS


def test_the_daemon_gives_cdss_tools_to_the_work_of_a_user_signed_in_and_fetches_cds_alone(swarm):  # noqa: F811
    daemon, _, _ = swarm
    assert daemon.relay_tools(ME, "cds") == {}  # no runner of theirs signed in to CDS
    daemon.pool.hello(ME, "pc18", {CDS: None}, None)
    assert daemon.relay_tools(ME, "cds") == {name: [text, schema] for name, (text, schema) in SPECS.items()}
    assert daemon.relay_tools("bob", "cds") == {}  # nobody's ticket serves someone else
    with pytest.raises(KnowledgeError, match="is no address of CDS: a runner signs in to CDS alone"):
        daemon.through_cds("https://twiki.cern.ch/twiki/bin/view/AtlasProtected/Note", "bob")  # before any runner
    https = PDF.replace("http:", "https:")
    with pytest.raises(KnowledgeError, match=f"CDS restricts {https}, and bob has no runner signed in to CDS"):
        daemon.through_cds(PDF, "bob")  # a file as its record names it: of CDS, by https


def test_the_runner_fetches_a_page_of_cds_signed_in_and_sends_it_back(config_file, tmp_path, monkeypatch):
    config = load_config(config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""}))
    running = runner_module.Runner(config, None, "")
    asked: list[str] = []
    monkeypatch.setattr(running.cds, "get", lambda url, accept="": asked.append(url) or Page(url, "text/xml", b"<a/>"))
    sent: list[Page] = []
    monkeypatch.setattr(running, "send_page", lambda job, page: sent.append(page) or "came")
    posted: list[dict[str, Any]] = []
    running.link = SimpleNamespace(call=lambda method, path, runner, data: posted.append(data))
    running.cds_fetch({"id": "j1", "url": EXPORT})
    assert asked == [EXPORT] and sent[0].body == b"<a/>" and posted == [{"id": "j1", "result": ["done", 0, "came"]}]

    def refused(url: str, accept: str = "") -> Page:
        raise CdsError("CDS asks for a login at it after a sign-in: your CERN account may not see it.")

    monkeypatch.setattr(running.cds, "get", refused)
    running.cds_fetch({"id": "j2", "url": EXPORT})
    assert posted[-1]["result"][:2] == ["fail", None] and "your CERN account may not see it" in posted[-1]["result"][2]


def test_a_record_that_cds_restricts_comes_as_its_adder_sees_it_through_their_runner(kb):  # noqa: F811
    kb.fetch.pages[knowledge_module.CDS_API.format(record="2811242")] = (
        b'<?xml version="1.0"?><OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
        b'<error code="idDoesNotExist">invalid record Identifier</error></OAI-PMH>'
    )  # what OAI-PMH says of a record it restricts
    with pytest.raises(KnowledgeError, match="CDS has no record 2811242"):
        kb.add(NOTE, "ann")  # without a runner to sign in
    asked: list[tuple[str, str]] = []

    def through(url: str, user: str) -> Page:
        asked.append((url, user))
        if url == EXPORT:
            return Page(url, "text/xml", collection(NOTE_RECORD))
        return Page(url, "application/pdf", b"%PDF-1.7 the note")

    kb.through_cds = through
    found = kb.add(NOTE, "ann")
    assert asked == [(EXPORT, "ann"), (PDF, "ann")]  # as ann sees it, on ann's runner
    assert found["title"] == "Supporting note: the search for doubly charged Higgs bosons (ATL-COM-PHYS-2022-457)"
    assert (found["kind"], found["year"], found["authors"], found["url"]) == (
        "pdf",
        "2022",
        ["Ann Doe", "Bob Roe"],
        NOTE,
    )
    assert (kb.documents_dir / found["id"] / "paper.pdf").read_bytes() == b"%PDF-1.7 the note"
    kb.owner_of = lambda forum: {"weekly": "bob"}.get(forum, "")
    kb.add(f"{NOTE}?ln=en", "kb-ingester-1", forum="weekly")
    assert asked[-2:] == [(EXPORT, "bob"), (PDF, "bob")]  # the owner of the subforum's, on their runner
    kb.through_cds = lambda url, user: Page(url, "text/xml", collection())
    with pytest.raises(KnowledgeError, match="CDS has no record 2811242 that carol may see"):
        kb.add(NOTE, "carol")

    def refused(url: str, user: str) -> Page:
        raise KnowledgeError(f"CDS restricts {url}, and {user} has no runner signed in to CDS now.")

    kb.through_cds = refused
    with pytest.raises(KnowledgeError, match="dave has no runner signed in to CDS now"):
        kb.add(NOTE, "dave")


def test_a_cern_account_is_its_user_name_or_its_principal_never_an_email():
    assert ticket_module.principal(SETTINGS, " adoe ") == "adoe@CERN.CH"
    assert ticket_module.principal(SETTINGS, "adoe@CERN.CH") == "adoe@CERN.CH"
    for wrong in ("ann.doe@cern.ch", "adoe@FNAL.GOV", "adoe@", "Ann Doe", "host/adoe"):
        with pytest.raises(ValueError, match=f"^{re.escape(wrong)} is not a CERN user name: give the name alone"):
            ticket_module.principal(SETTINGS, wrong)
    with pytest.raises(ValueError, match=r"^Give your CERN user name, the one you use for lxplus, such as jdoe\.$"):
        ticket_module.principal(SETTINGS, "  ")


def test_login_keeps_a_ticket_of_your_cern_account_for_cds(config_file, tmp_path, monkeypatch, capsys):
    config = load_config(config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""}))
    (tmp_path / "private").mkdir()
    path = tmp_path / "private" / "cern.krb5cc"
    signed: list[str] = []

    def kinit(settings: CdsConfig, private: Path, account: str) -> str | None:
        signed.append(account)
        settings.ticket_path(private).write_bytes(b"a ticket")
        return None

    monkeypatch.setattr(cli_daemon, "kinit", kinit)
    monkeypatch.setattr(cli_daemon, "has_ticket", lambda found: found.is_file())
    monkeypatch.setattr(cli_daemon, "principal_of", lambda found: "adoe@CERN.CH" if found.is_file() else "")
    monkeypatch.setattr(cli_daemon.getpass, "getuser", lambda: "adoe")  # your name here, never offered
    sessions: list[Path] = []
    failure: list[CdsError] = []

    class Session:
        def __init__(self, settings: CdsConfig, ticket: Path, proxy: Any) -> None:
            sessions.append(ticket)

        def sign_in(self) -> None:
            if failure:
                raise failure.pop()

    monkeypatch.setattr(cli_daemon, "CdsSession", Session)
    asked: list[str] = []

    def answering(*answers: str) -> Any:
        found = iter(answers)

        def ask(question: str) -> str:
            asked.append(question)
            return next(found)

        return ask

    assert cli_daemon.ask_cds(config, answering("")) == "CDS is not added; `f9-ai login` asks again." and not signed
    assert asked == ["Add your CERN login, for the CDS records you can see, such as ATLAS's internal notes? [y/N] "]
    said = cli_daemon.ask_cds(config, answering("y", "", "ann.doe@cern.ch", "adoe"))  # no name, an email, a name
    name = "Your CERN user name, the one for lxplus, not your email"
    assert asked[-3:] == [f"{name}: "] * 3 and signed == ["adoe"] and sessions == [path]
    assert said.startswith(f"CDS is added, with a Kerberos ticket of adoe@CERN.CH in {path}. It signs in to CDS.")
    out = capsys.readouterr().out
    assert "kinit asks for its password, which goes to CERN alone" in out
    assert "Give your CERN user name, the one you use for lxplus, such as jdoe." in out
    assert "ann.doe@cern.ch is not a CERN user name: give the name alone" in out
    assert cli_daemon.ask_cds(config, answering("")) == "Your agents and the knowledge base read CDS as you."
    assert asked[-1] == f"Keep your CERN login for CDS, a Kerberos ticket of adoe@CERN.CH in {path}? [Y/n] "
    forgotten: list[Path] = []
    monkeypatch.setattr(cli_daemon, "forget", lambda found: forgotten.append(found) or found.unlink())
    assert cli_daemon.ask_cds(config, answering("n")).startswith("CDS is removed") and forgotten == [path]
    failure.append(CdsError("CERN's single sign-on did not take your Kerberos ticket: HTTP 401 at auth.cern.ch."))
    said = cli_daemon.ask_cds(config, answering("y", "jdoe"))
    assert signed[-1] == "jdoe" and " Signing in to CDS from here failed, which your runner tries again: " in said
    monkeypatch.setattr(cli_daemon, "has_ticket", lambda found: False)  # it ended
    monkeypatch.setattr(cli_daemon, "kinit", lambda settings, private, account: f"kinit did not sign in {account}")
    said = cli_daemon.ask_cds(config, answering("y", ""))
    assert asked[-2] == "Your CERN login for CDS ended: sign in again, for the CDS records you can see? [y/N] "
    assert asked[-1] == f"{name} [adoe]: "  # the user name of your last ticket
    assert said == "CDS is not added: kinit did not sign in adoe."


def test_the_agents_tools_carry_cdss_when_their_user_added_their_cern_login(tmp_path):
    hits = Page(f"{SETTINGS.url}/search", "text/xml", collection(NOTE_RECORD, total=1))
    tools = CdsTools(SETTINGS, Session({f"{SETTINGS.url}/search": hits}))  # a stand-in of a session
    task = {"id": 1, "kind": "work"}
    agent = SwarmTools(tmp_path, "read", ToolsConfig(), None, task, cds=tools)
    names = [schema["function"]["name"] for schema in agent.schemas()]
    assert set(SPECS) <= set(names) and GUIDE in agent.instructions()
    assert agent.call("cds_search", '{"query": "doubly charged"}').startswith("CDS: 1 records for 'doubly charged'")
    assert agent.call("cds_record", '{"record": "atlas"}') == (
        "Error: atlas names no record of CDS: give its address or its number."
    )
    without = SwarmTools(tmp_path, "read", ToolsConfig(), None, task)
    assert "cds_search" not in [schema["function"]["name"] for schema in without.schemas()]
    assert GUIDE not in without.instructions()
    sources = ResourceTools(Path(tmp_path), "none", ToolsConfig(), None)
    sources.cds = tools  # your own Claude Code's, with your own ticket
    assert (
        set(SPECS) <= {schema["function"]["name"] for schema in sources.schemas()} and GUIDE in sources.instructions()
    )
    agent_spec = CrewAgent("worker-1", "worker", "m", None, "work", "read", 10, 1000, 30.0, "")
    actor = {"name": "worker-1", "level": "member", "score": 0.0, "factor": 1.0}
    rule = member.preamble(actor, agent_spec, [], "Digest", cds=list(SPECS))
    assert "You can read CERN's CDS with cds_search, cds_record, cds_read, as the owner of this subforum" in rule
    assert "cds_search" not in member.preamble(actor, agent_spec, [], "Digest")


def test_a_claude_agent_gets_cdss_tools_from_its_boards_server_as_its_owner_sees_them(tmp_path):
    posted: list[tuple[str, dict[str, Any]]] = []
    tools = {name: [text, schema] for name, (text, schema) in SPECS.items()}
    task = {"id": 3, "kind": "review", "title": "Review the note"}
    answers = {"/api/tasks/3": task, "/api/state": {"workdir": str(tmp_path)}, "/api/relay/cds": {"tools": tools}}

    def get(path: str, **params: Any) -> Any:
        return answers.get(path, {"tools": {}})

    def post(path: str, data: dict[str, Any], timeout: float = 0) -> Any:
        posted.append((path, data))
        return {"text": "Record 2811242 of CDS: Supporting note"}

    client = SimpleNamespace(token="not-a-token", get=get, post=post)  # noqa: S106  the agent's, with the daemon
    served = mcp_module.tools_of(tmp_path, ["3"], client)  # the board's server of its Claude session
    assert set(SPECS) <= {schema["function"]["name"] for schema in served.schemas()}
    assert served.call("cds_record", f'{{"record": "{NOTE}"}}') == "Record 2811242 of CDS: Supporting note"
    assert posted == [("/api/relay/cds", {"name": "cds_record", "arguments": {"record": NOTE}})]
    sources = mcp_module.sources_of(client)  # the server of a subagent's Claude session, of its user's work
    assert set(SPECS) <= {schema["function"]["name"] for schema in sources.schemas()}
    assert GUIDE in sources.instructions()


def test_claude_code_sees_cdss_tools_only_when_you_added_your_cern_login(config_file, tmp_path, monkeypatch, capsys):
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
    assert not any(name.startswith("cds_") for name in names) and GUIDE not in instructions
    for command in ("list-all-tools", "list-all-mcp-tools"):  # nor do the listings
        assert cli.main([command, "--config", path]) == 0
        out = capsys.readouterr().out
        assert [line for line in out.splitlines() if "CDS" in line or "cds_" in line] == [
            "  CDS's tools are not listed: you added no CERN login at f9-ai login."
        ]
    (tmp_path / "private" / "cern.krb5cc").write_bytes(b"a ticket")  # login added yours
    assert cli.main(["mcp", "--config", path]) == 0
    names, instructions = served[-1]
    assert set(SPECS) <= names and GUIDE in instructions
    for command in ("list-all-tools", "list-all-mcp-tools"):
        assert cli.main([command, "--config", path]) == 0
        out = capsys.readouterr().out
        assert "CDS's tools are not listed" not in out
        assert all(f"\n    {name} " in out for name in SPECS), command
