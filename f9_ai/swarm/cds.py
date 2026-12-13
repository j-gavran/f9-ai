"""The CDS tools of an agent or a session: a search of CDS, a record with its files, and a file as text, as the user of
the ticket sees them, ATLAS's internal notes too. See `f9_ai.cds`.

A session signs in to CDS as a browser does, through CERN's single sign-on: curl follows CDS's login to the single
sign-on's page, then its Kerberos link with --negotiate, which speaks Kerberos with the user's ticket to that host
alone, and the redirects lead back to CDS, which sets its session's cookies. Of those, CDS's own are kept, and go to
CDS alone, at every redirect; the single sign-on's go with the folder of the sign-in. Every request goes the way to
CERN, the eduVPN tunnel outside CERN, as CDS lets CERN's network alone past its bot check.
"""

import html
import os
import re
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit

from f9_ai.cds import CdsConfig, has_ticket
from f9_ai.cern.gateway import CernConfig, GatewayError, proxy_url
from f9_ai.indico import IMAGE
from f9_ai.swarm.knowledge import (
    MARC,
    USER_AGENT,
    KnowledgeError,
    Page,
    clean_title,
    fetch,
    page_text,
    pdf_text,
    person,
)

READ_CHARS = 20_000  # of a text cds_read gives at once: the rest by offset
LISTED = 10  # records cds_search gives at once
AUTHORS = 20  # authors cds_record names: the others are counted
ABSTRACT_CHARS = 300  # of an abstract, in cds_search
SESSION_SECONDS = 3600.0  # after this long a session signs in again, as CDS may have ended it
REDIRECTS = 20  # that curl follows in a sign-in
# The fields of a record that cds_search asks for: not the list of its authors, a megabyte for a paper of ATLAS.
FIELDS = "001,037,088,100,245,260,269,520,710,856"
PROXIES = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")  # of curl's environment: the way to CERN is set here
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
TOTAL = re.compile(r"Search-Engine-Total-Number-Of-Results: (\d+)")  # in the answer of CDS's search
KERBEROS = re.compile(r'<a\b[^>]*\bid="social-kerberos"[^>]*>')  # the single sign-on's link to its Kerberos login
HREF = re.compile(r'\bhref="([^"]+)"')
GUIDE = (
    "CERN's CDS as your user sees it, ATLAS's internal notes too: cds_search finds records by words or by CDS's "
    "syntax, such as reportnumber:ATL-COM-PHYS-2022-457; cds_record gives a record's details and its files; cds_read "
    "reads a file, such as a note's PDF, as text. knowledge_add, or `f9-ai knowledge add ADDRESS` in a shell, keeps a "
    "record, with its PDF, in the knowledge base."
)
SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    "cds_search": (
        'Search CDS by words or its syntax, such as reportnumber:ATL-COM-PHYS-2022-457 or author:"Doe, Ann": 10 '
        "records a page, the newest first; within a collection, such as ATLAS Communications, the internal notes, "
        "and the days the records came.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "collection": {"type": "string"},
                "since": {"type": "string", "description": "YYYY-MM-DD"},
                "until": {"type": "string", "description": "YYYY-MM-DD"},
                "page": {"type": "integer"},
            },
            "required": ["query"],
        },
    ),
    "cds_record": (
        "Read a CDS record, by its address or number: title, report numbers, date, authors, abstract, collections, "
        "links and files.",
        {"type": "object", "properties": {"record": {"type": "string"}}, "required": ["record"]},
    ),
    "cds_read": (
        "Read a CDS file as text, such as a note's PDF, by its address, or a record's first PDF by the record's: "
        f"{READ_CHARS} characters at a time, from offset.",
        {
            "type": "object",
            "properties": {"url": {"type": "string"}, "offset": {"type": "integer"}},
            "required": ["url"],
        },
    ),
}

Fields = dict[str, list[dict[str, str]]]  # a record's fields by tag, each with its codes: the first of each code


class CdsError(RuntimeError):
    """CDS did not give what a tool asked for, with why."""


def cds_tools(settings: CdsConfig, cern: CernConfig) -> "CdsTools | None":
    """Return the CDS tools with the ticket of the user this runs as, for their own session: None when they added
    none. Their requests go the way to CERN of this machine.
    """
    path = settings.ticket_path(cern.private())
    if not os.path.isfile(path):
        return None
    return CdsTools(settings, CdsSession(settings, path, lambda: proxy_url(cern)))


def host_of(url: str) -> str:
    """Return the host of `url`, in lowercase."""
    return (urlsplit(url).hostname or "").lower()


def cookies_of(path: Path, host: str) -> dict[str, str]:
    """Return the cookies that curl kept in `path`, of the cookie file's format, for `host`, by name: those of its
    domain or of a domain above it.
    """
    found: dict[str, str] = {}
    for line in path.read_text().splitlines() if path.is_file() else []:
        if line.startswith("#HttpOnly_"):  # a cookie that scripts may not read: one all the same
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        domain = parts[0].lstrip(".").lower()
        if host == domain or host.endswith(f".{domain}"):
            found[parts[5]] = parts[6]
    return found


def records_of(xml: bytes) -> list[Fields]:
    """Return the records of an answer of CDS in MARCXML, of its search or of a record's export: each its fields."""
    try:
        root = ET.fromstring(xml)  # noqa: S314  the answer of CDS itself
    except ET.ParseError as e:
        raise CdsError(f"CDS answered with no records: {e}.") from e
    found = []
    for record in root.iter(f"{MARC}record"):
        fields: Fields = {}
        for control in record.findall(f"{MARC}controlfield"):
            fields.setdefault(str(control.get("tag")), []).append({"": (control.text or "").strip()})
        for field in record.findall(f"{MARC}datafield"):
            codes: dict[str, str] = {}
            for sub in field.findall(f"{MARC}subfield"):
                codes.setdefault(str(sub.get("code")), " ".join((sub.text or "").split()))
            fields.setdefault(str(field.get("tag")), []).append(codes)
        found.append(fields)
    return found


def first(fields: Fields, tag: str, code: str = "a") -> str:
    """Return the first value of `code` in the fields `tag` of a record: "" for none."""
    for codes in fields.get(tag, []):
        if codes.get(code):
            return codes[code]
    return ""


def title_of(fields: Fields) -> str:
    """Return the title of a record, with its subtitle."""
    subtitle = first(fields, "245", "b")
    return clean_title(first(fields, "245") + (f": {subtitle}" if subtitle else "")) or "(no title)"


def reports_of(fields: Fields) -> list[str]:
    """Return the report numbers of a record, such as ATL-COM-PHYS-2022-457, without its arXiv id."""
    found = []
    for tag in ("037", "088"):
        for codes in fields.get(tag, []):
            if codes.get("a") and not codes.get("9", "").lower().startswith("arxiv") and codes["a"] not in found:
                found.append(codes["a"])
    return found


def arxiv_of(fields: Fields) -> str:
    """Return the arXiv id of a record: "" for none."""
    for codes in fields.get("037", []):
        if codes.get("9", "").lower() == "arxiv" and codes.get("a"):
            return codes["a"]
    return ""


def files_of(fields: Fields, settings: CdsConfig) -> list[tuple[str, int, str]]:
    """Return the files of a record in CDS: the address, size in bytes (0 when unknown) and description of each. CDS
    names them by http addresses, each of which is the https one.
    """
    found = []
    for codes in fields.get("856", []):
        url = codes.get("u", "")
        if url.startswith("http://"):
            url = f"https://{url[len('http://') :]}"
        if settings.owns(url) and "/files/" in urlsplit(url).path:
            size = codes.get("s", "")
            found.append((url, int(size) if size.isdigit() else 0, codes.get("y", "")))
    return found


def file_line(url: str, size: int, description: str) -> str:
    """Return a file of a record in a line: its name, size, description and address."""
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    facts = [name, *([f"{size / 1e6:.1f} MB"] if size else []), *([description] if description else [])]
    return f"- {', '.join(facts)}: {url}"


def hit_text(fields: Fields, settings: CdsConfig) -> str:
    """Return a record that cds_search found, in a few lines: its number and title; its report numbers, date, first
    author, collaboration and PDFs; its address and the start of its abstract.
    """
    number = first(fields, "001", "")
    pdfs = sum(1 for url, _, _ in files_of(fields, settings) if url.lower().endswith(".pdf"))
    author = first(fields, "100")
    facts = [
        ", ".join(reports_of(fields)),
        first(fields, "269", "c") or first(fields, "260", "c"),
        f"first author {person(author)}" if author else "",
        first(fields, "710", "g"),
        f"{pdfs} PDF{'s' if pdfs != 1 else ''}" if pdfs else "no PDF",
    ]
    lines = [f"- {number}: {title_of(fields)}", f"  {' | '.join(fact for fact in facts if fact)}"]
    lines.append(f"  {settings.url}/record/{number}")
    abstract = first(fields, "520")
    if abstract:
        lines.append(f"  {abstract[:ABSTRACT_CHARS]}{'...' if len(abstract) > ABSTRACT_CHARS else ''}")
    return "\n".join(lines)


def record_text(fields: Fields, settings: CdsConfig) -> str:
    """Return a record of CDS whole, as cds_record gives it: its details, and its files but images, which are
    counted.
    """
    number = first(fields, "001", "")
    lines = [f"Record {number} of CDS: {title_of(fields)}", f"{settings.url}/record/{number}"]
    reports = reports_of(fields)
    if reports:
        lines.append(f"Report numbers: {', '.join(reports)}")
    date = first(fields, "269", "c") or first(fields, "260", "c")
    if date:
        lines.append(f"Date: {date}")
    authors = [person(codes["a"]) for tag in ("100", "700") for codes in fields.get(tag, []) if codes.get("a")]
    if authors:
        more = f" and {len(authors) - AUTHORS} more" if len(authors) > AUTHORS else ""
        lines.append(f"Authors: {', '.join(authors[:AUTHORS])}{more}")
    collaborations = [codes["g"] for codes in fields.get("710", []) if codes.get("g")]
    if collaborations:
        lines.append(f"Collaboration: {', '.join(collaborations)}")
    collections = [codes["a"] for codes in fields.get("980", []) if codes.get("a")]
    if collections:
        lines.append(f"Collections: {', '.join(collections)}")
    arxiv = arxiv_of(fields)
    doi = next((codes["a"] for codes in fields.get("024", []) if codes.get("2", "").upper() == "DOI"), "")
    if arxiv or doi:
        lines.append(
            "; ".join(part for part in (f"arXiv: {arxiv}" if arxiv else "", f"DOI: {doi}" if doi else "") if part)
        )
    abstract = first(fields, "520")
    if abstract:
        lines.append(f"Abstract: {abstract}")
    files = files_of(fields, settings)
    shown = [found for found in files if not IMAGE.search(urlsplit(found[0]).path)]
    images = len(files) - len(shown)
    lines.append(f"Files: {len(shown)}" + (f", and {images} image{'s' if images != 1 else ''}" if images else ""))
    lines.extend(file_line(*found) for found in shown)
    links = [codes for codes in fields.get("856", []) if codes.get("u") and "/files/" not in codes["u"]]
    for codes in links:
        lines.append(f"Link: {codes.get('y') or codes.get('z') or 'see'}: {codes['u']}")
    return "\n".join(lines)


class CdsSession:
    """The session of CDS of the user of the ticket in `ticket`, signed in through CERN's single sign-on with it, and
    reached the way to CERN that `proxy` gives: the tunnel's proxy, or None at CERN.
    """

    def __init__(self, settings: CdsConfig, ticket: Path, proxy: Callable[[], str | None]) -> None:
        self.settings = settings
        self.ticket = ticket
        self.proxy = proxy
        self.cookies: dict[str, str] = {}  # CDS's own, by name
        self.signed = 0.0  # when it last signed in
        self._lock = threading.Lock()  # one sign-in at a time

    def way(self) -> str | None:
        """Return the proxy of the way to CERN, None at CERN: a CdsError when this machine has none."""
        try:
            return self.proxy()
        except GatewayError as e:
            raise CdsError(str(e)) from None

    def curl(self, url: str, folder: Path, negotiate: bool = False) -> tuple[int, str, str]:
        """Return the status, the address and the text of what `url` gave at the end of its redirects, by curl, with
        the cookies kept in `folder`: with `negotiate`, signed in with the ticket by Kerberos, to the host of `url`
        alone, as curl sends it to no host a redirect leads to.
        """
        jar, body = folder / "cookies", folder / "body"
        command = [
            "curl", "--silent", "--show-error", "--location", "--max-redirs", str(REDIRECTS), "--proto", "=https",
            "--proto-redir", "=https", "--max-time", f"{self.settings.timeout:g}", "--user-agent", USER_AGENT,
            "--cookie", str(jar), "--cookie-jar", str(jar), "--output", str(body),
            "--write-out", "%{http_code} %{url_effective}",
        ]  # fmt: skip
        if negotiate:
            command += ["--negotiate", "--user", ":"]
        environment = {key: value for key, value in os.environ.items() if key.lower() not in PROXIES}
        environment["KRB5CCNAME"] = f"FILE:{self.ticket}"
        way = self.way()
        if way:  # in the environment, which no other user sees, unlike the command line
            environment["https_proxy"] = way
        try:
            done = subprocess.run(
                [*command, url], env=environment, capture_output=True, text=True,
                timeout=self.settings.timeout + 10, check=False,
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            raise CdsError(f"{url} gave nothing in {self.settings.timeout:g} s.") from None
        except OSError as e:
            raise CdsError(f"curl could not run: {e}.") from None
        if done.returncode != 0:
            said = done.stderr.strip().splitlines()
            raise CdsError(f"{url} could not be fetched: {said[-1] if said else f'curl ended with {done.returncode}'}.")
        code, _, final = done.stdout.strip().partition(" ")
        text = body.read_text(errors="replace") if body.is_file() else ""
        return int(code) if code.isdigit() else 0, final, text

    def sign_in(self) -> None:
        """Sign in to CDS with the ticket, through CERN's single sign-on, and keep CDS's cookies: a CdsError says why
        not.
        """
        if not os.path.isfile(self.ticket):
            raise CdsError("No CERN login for CDS here: `f9-ai login` adds it.")
        if not has_ticket(self.ticket):
            raise CdsError("The CERN login for CDS here ended: `f9-ai login` renews it.")
        start = f"{self.settings.url}/youraccount/login?{urlencode({'referer': f'{self.settings.url}/'})}"
        with tempfile.TemporaryDirectory(prefix="f9-ai-cds-") as name:  # yours alone, gone with what it kept
            folder = Path(name)
            status, url, text = self.curl(start, folder)
            if host_of(url) != self.settings.sso:
                raise CdsError(f"CDS's login led to {url} with HTTP {status}, not to CERN's single sign-on.")
            tag = KERBEROS.search(text)
            link = HREF.search(tag.group(0)) if tag else None
            if link is None:
                raise CdsError(f"CERN's single sign-on offers no Kerberos login at {url}.")
            kerberos = urljoin(url, html.unescape(link.group(1)))
            if host_of(kerberos) != self.settings.sso:
                raise CdsError(
                    f"The Kerberos login of CERN's single sign-on leads to {kerberos}, which is not its own."
                )
            status, url, text = self.curl(kerberos, folder, negotiate=True)
            if host_of(url) != self.settings.host or status >= 400:
                title = page_text(text)[0] if text else ""
                raise CdsError(
                    f"CERN's single sign-on did not take your Kerberos ticket: HTTP {status} at {host_of(url)}"
                    + (f", {title!r}" if title else "")
                    + "; `f9-ai login` signs you in again."
                )
            cookies = cookies_of(folder / "cookies", self.settings.host)
        if not cookies:
            raise CdsError("CDS set no cookie of a session at the end of the single sign-on.")
        self.cookies, self.signed = cookies, time.time()

    def get(self, url: str, accept: str = "") -> Page:
        """Return `url`, an address of CDS, as the user sees it: signed in first when it is not, or has been for
        SESSION_SECONDS, and once again when CDS asks for a login all the same. Its cookies go to CDS alone, at every
        redirect.
        """
        if url.startswith("http://"):  # as CDS's records name their files
            url = f"https://{url[len('http://') :]}"
        if not self.settings.owns(url):
            raise CdsError(f"{url} is no address of {self.settings.host}: the CDS tools read it alone.")
        for again in (False, True):
            with self._lock:
                if again or not self.cookies or time.time() - self.signed > SESSION_SECONDS:
                    self.sign_in()
                cookie = "; ".join(f"{name}={value}" for name, value in self.cookies.items())
            headers = {"Cookie": cookie, **({"Accept": accept} if accept else {})}
            try:
                return fetch(url, headers, self.way(), (self.settings.host,))
            except KnowledgeError as e:  # a login asked for, such as when CDS ended the session: once again
                said = str(e)
                if not any(mark in said for mark in (self.settings.sso, "/youraccount/login", "HTTP 401")):
                    raise CdsError(said) from None
        raise CdsError(f"CDS asks for a login at {url} after a sign-in: your CERN account may not see it.")


class CdsTools:
    """The CDS tools, in the session of a user: what they see of CDS, nothing they could change."""

    specs = SPECS

    def __init__(self, settings: CdsConfig, session: CdsSession) -> None:
        self.settings = settings
        self.session = session
        self.record_address = re.compile(rf"(?:https?://{re.escape(settings.host)})?/?(?:record/)?(\d+)/?(?:[?#].*)?")

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Run tool `name` with `arguments`; a CdsError says what CDS did not give."""
        if name == "cds_search":
            return self.search(
                str(arguments.get("query") or ""), str(arguments.get("collection") or ""),
                str(arguments.get("since") or ""), str(arguments.get("until") or ""), int(arguments.get("page") or 1),
            )  # fmt: skip
        if name == "cds_record":
            return record_text(self.fields(str(arguments.get("record") or "")), self.settings)
        if name == "cds_read":
            return self.read(str(arguments.get("url") or ""), int(arguments.get("offset") or 0))
        raise CdsError(f"No CDS tool {name}.")

    def number(self, record: str) -> str | None:
        """Return the number of the record that `record` names, by its address or number: None for another address."""
        found = self.record_address.fullmatch(record.strip())
        return found.group(1) if found else None

    def fields(self, record: str) -> Fields:
        """Return the fields of record `record`, its address or number, as the user sees it."""
        number = self.number(record)
        if number is None:
            raise CdsError(f"{record or 'Nothing'} names no record of CDS: give its address or its number.")
        found = records_of(self.session.get(f"{self.settings.url}/record/{number}/export/xm?ln=en", "text/xml").body)
        if not found:
            raise CdsError(f"CDS has no record {number} that you may see.")
        return found[0]

    def search(self, query: str, collection: str = "", since: str = "", until: str = "", page: int = 1) -> str:
        """Return the hits of `query` in CDS, as its search box finds them: within `collection`, of the records that
        came between the days `since` and `until`, page `page` of them, the newest first.
        """
        query, collection = query.strip(), collection.strip()
        if not query:
            raise CdsError("Give the words to search for.")
        for day in (since, until):
            if day and not DAY.fullmatch(day):
                raise CdsError(f"Give a day as YYYY-MM-DD, not {day}.")
        start = 1 + (max(1, page) - 1) * LISTED
        params: dict[str, Any] = {"p": query, "of": "xm", "ot": FIELDS, "rg": LISTED, "jrec": start, "so": "d"}
        if collection:
            params["cc"] = collection
        if since:
            params["d1"] = since
        if until:
            params["d2"] = until
        answer = self.session.get(f"{self.settings.url}/search?{urlencode(params)}", "text/xml")
        records = records_of(answer.body)
        counted = TOTAL.search(answer.text())
        total = int(counted.group(1)) if counted else start - 1 + len(records)
        where = (f" in {collection}" if collection else "") + (f" since {since}" if since else "")
        where += f" until {until}" if until else ""
        if not records:
            beyond = f" on page {max(1, page)}, of {total} in all" if total else ""
            return f"CDS has no record{where} for {query!r} that you may see{beyond}."
        last = start + len(records) - 1
        lines = [f"CDS: {total} records{where} for {query!r}, the newest first; {start} to {last}:"]
        lines.extend(hit_text(fields, self.settings) for fields in records)
        if total > last:
            lines.append(f"[{total - last} more: page {max(1, page) + 1}]")
        return "\n".join(lines)

    def read(self, url: str, offset: int = 0) -> str:
        """Return the text of `url`, a file of CDS, or of the first PDF of the record it names, from character
        `offset`.
        """
        url = url.strip()
        if self.number(url) is not None:
            fields = self.fields(url)
            pdfs = [found for found, _, _ in files_of(fields, self.settings) if found.lower().endswith(".pdf")]
            if not pdfs:
                raise CdsError(f"Record {self.number(url)} of CDS has no PDF: cds_record lists its files.")
            url = pdfs[0]
        page = self.session.get(url)
        url = page.url or url  # where it ended: https, after its redirects
        title, text = "", ""
        if page.body[:5] == b"%PDF-":
            with tempfile.NamedTemporaryFile(suffix=".pdf") as file:
                file.write(page.body)
                file.flush()
                text = pdf_text(Path(file.name))
        elif page.type in ("text/html", "application/xhtml+xml"):
            title, text = page_text(page.text())
        elif page.type.startswith("text/") or page.type in ("application/json", "application/xml"):
            text = page.text()
        else:
            return (
                f"{url} is a file of {page.type or 'no media type'}, {len(page.body) / 1e6:.1f} MB, which cds_read "
                "cannot read: add its record to the knowledge base with knowledge_add."
            )
        text = text.strip()
        if not text:
            return f"{url} has no text to read, such as a PDF of images alone."
        head = f"{title}\n{url}\n\n" if title else f"{url}\n\n"
        part = text[offset : offset + READ_CHARS]
        rest = len(text) - offset - len(part)
        more = f"\n\n[{rest} more characters: offset {offset + len(part)} reads on]" if rest > 0 else ""
        return f"{head}{part}{more}" if part else f"{head}[the text ends before offset {offset}: {len(text)} in all]"
