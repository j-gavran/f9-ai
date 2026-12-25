"""The knowledge base of F9 AI: documents and web pages of any source, where every user reads them.

External sources only: arXiv papers with their TeX, PDFs, web pages such as forum threads, DOIs, and the files
people add, each in a folder of its own, on ceph. What the agents find themselves stays on the board, where every agent
searches and reads it. The daemon alone writes there, as the one user that may, and keeps an index on its own disk,
rebuilt from the folder whenever they differ, that finds the documents by their words and by their meaning, and
knows how they connect: what cites what, what a summary names, what is close in meaning, and the topics they share.
"""

import base64
import datetime as dt
import filecmp
import gzip
import hashlib
import html
import html.parser
import io
import ipaddress
import json
import os
import queue
import re
import shutil
import socket
import sqlite3
import subprocess
import tarfile
import threading
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx

from f9_ai.compute import docling
from f9_ai.indico import ACCESS_KEY, SSO_HOSTS, IndicoConfig, event_of, talks_of
from f9_ai.log import logger
from f9_ai.swarm import layout
from f9_ai.swarm.watched import WatchedRLock

ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_SOURCE = "https://arxiv.org/e-print/{id}"
ARXIV_PDF = "https://arxiv.org/pdf/{id}"
# INSPIRE's API, as its website shows a record with JavaScript alone: the fields a document takes of a record.
INSPIRE_API = "https://inspirehep.net/api/literature?q={query}&fields={fields}"
INSPIRE_FIELDS = (
    "titles,authors.full_name,collaborations.value,earliest_date,publication_info.year,abstracts.value,"
    "arxiv_eprints.value,dois.value,report_numbers.value,documents.url,external_system_identifiers"
)
# CDS's interface for programs, OAI-PMH: its website and its files are behind a bot check, its records are not.
CDS_API = "https://cds.cern.ch/oai2d?verb=GetRecord&metadataPrefix=marcxml&identifier=oai:cds.cern.ch:{record}"
CDS_TRIES = 3  # times a busy OAI-PMH, which answers HTTP 503 to say "later", is asked
CDS_HOSTS = ("cds.cern.ch",)  # what a runner fetches through its tunnel to CERN: CDS's files, nothing else of CERN
CDS_WAIT = 2.0  # seconds between them
ARCHIVE_API = "https://archive.org/metadata/{item}/metadata"  # the record of an item of the Internet Archive
USER_AGENT = "f9-ai"  # a generic name, as arXiv asks of the clients of its API
ARXIV_GAP = 3.0  # seconds between the starts of two requests to arXiv, one at a time, as its terms ask
# Seconds that no request goes to arXiv after it answers that it is busy, HTTP 429 or 503, one after the other: or as
# long as its Retry-After asks, up to the last of them. Then the request fails.
ARXIV_WAITS = (15.0, 60.0, 180.0)
FETCH_SECONDS = 60.0
REDIRECTS = 5
MAX_BYTES = 150_000_000  # of a document: a download, a file that a person adds, and a TeX source unpacked
TEXT_CHARS = 2_000_000  # of a document's text that the index reads
UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')  # what a file name of a laptop may not hold
NAME_CHARS = 120  # of a title, as the name of a file downloaded
KINDS = ("arxiv", "web", "doi", "pdf", "file")  # of the documents the base adds, by their sources
# The index's summarized of a document whose summary is of an earlier version of it, which came again with another
# text: 0 for none, 1 for one of now.
OLD_SUMMARY = 2
# What the base writes around a summary itself, which an agent that rewrote one it read sends back: its heading, the
# section of its conclusions, which knowledge_summarize takes on their own, and the line that says by whom.
SUMMARY_HEADING = re.compile(r"\A\s*#\s+Summary\s*$", re.MULTILINE | re.IGNORECASE)
CONCLUSIONS_HEADING = re.compile(r"^##\s+Conclusions?\s*$", re.MULTILINE | re.IGNORECASE)
NEXT_HEADING = re.compile(r"^##?\s", re.MULTILINE)
BY_LINE = re.compile(r"^_By .+, \d{4}-\d{2}-\d{2} \d{2}:\d{2}\._\s*$", re.MULTILINE)
HAND_WRITTEN = (
    "Written in the folder by hand, not added by the knowledge base: it keeps external sources only, which "
    "knowledge_add brings; what the agents write goes on the board."
)
READ_TRIES = 3  # times Docling tries to read a PDF, after which it keeps pdftotext's text for good
KEPT = (".tex", ".bib", ".bbl", ".bst", ".sty", ".cls", ".txt", ".md")  # the text of a TeX source
FIGURES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".pdf", ".eps", ".ps")  # and its figures
RASTERS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")  # images that a browser shows and a vision model reads
FIGURE_BYTES = 40_000_000  # of the figures of a TeX source; the rest stay out, its text never
IMAGE_BYTES = 4000  # images of a PDF or a web page smaller than this, such as logos and icons, stay out
IMAGE_MAX = 5_000_000  # bytes of one image of a web page, at most
PAGE_IMAGES = 20  # images of a web page, at most
IMAGES_SECONDS = 60.0  # spent on the images of a web page in all: a slow site's images stay out, not the add
PAGES = 1000  # pages of a PDF rendered as images, at most: its plots are mostly drawn, not images
PAGE_DPI = 100
RENDER_PAGES = 50  # pages of a PDF that one pdftoppm renders, a part of them
RENDERERS = 4  # pdftoppm at once, each rendering a part of the pages of one PDF
CHUNK_CHARS = 1500  # a passage of the index, about 400 tokens
CHUNKS = 600  # at most, of a document
HITS = 60  # passages each way, by words and by meaning, before they are put together
PASSAGES_PER_DOC = 5  # passages each way for each document a search asks for, as some documents have many
FUSION = 60  # the constant of reciprocal rank fusion
NEAREST = 4096  # passages the vector index gives at most: the nearest of the whole base, of which a topic keeps its own
EXACT_DOCS = 30  # a topic of at most this many documents has each of its passages measured against the query
FIND = 5  # passages of one document that a find gives
INDEX_WAIT = 30.0  # seconds from a change of the documents to the write of INDEX.md, for all changes meanwhile
RERANK_DOCS = 20  # documents a search finds whose passages the reranking model scores, the best of the two ways first
SEARCH_KINDS = (*KINDS, "talk")  # of the documents a search keeps: a talk is one of an Indico, of any kind
SEARCH_SORTS = ("relevance", "newest", "added")  # how a search orders the documents it gives
INDICO_URL = re.compile(r"^https?://indico\.")  # indico.cern.ch, indico.global and the others
ARXIV_MONTH = re.compile(r"^arxiv-(?:[A-Za-z.-]+_)?(\d{2})(\d{2})")  # of 2403.07053, or hep-ph/0503172 before 2007
READ_CHARS = 20_000  # of a file, per read
AROUND_LINES = 2  # lines a find in a file shows on each side of a line that matches
STORE_ROWS = 64  # vectors stored in one transaction, in one hold of the lock: a search goes between two of them
STORE_PAUSE = 0.002  # seconds the lock is free between two, so that whoever waits for it gets it
SIMILAR = 0.5  # documents this close in meaning are connected in the graph: almost every document's five nearest
NEIGHBOURS = 5  # at most, for each document: the graph lays the documents out by them, as a map of meaning
TOP_CITES = 3  # citations of each document that the graph keeps: of the documents of the base cited most
PARTS_KEPT = 64  # maps of a part of the base that it keeps, the latest asked for: see `part_places`
PART_MOST = 2000  # documents of a part laid out alone, at most: a bigger part shows where it lies on the whole map
HEAD_CHARS = 4000  # of the head of a document, which stands for it: the whole of it in 99 documents of 100
# What the index embeds, which the base indexes anew by when it changes: see head_of, without_names and embedded_text.
EMBED_RULE = f"head: title, abstract, summary, {HEAD_CHARS}; names by words alone"
RECORDS = 100  # arXiv records asked for at once, ahead of a list of papers
RECORDS_KEPT = 5000  # arXiv records kept from searches and prefetches for the adds that follow, the newest
SEARCH_SECONDS = 3600.0  # an arXiv search asked again within this takes its last answer
SEARCHES_KEPT = 500  # arXiv searches kept for that, the newest
TOPICS = 10  # of a document, at most, and as few as fit it, none at the least
ALIASES = "aliases.json"  # in the folder: the topics merged into others, old -> kept, which no index rebuilds
FEWEST_TOPICS = 3  # of a document that is well found: what your Claude Code gives one it adds, and todo counts
FEW_DOCUMENTS = 2  # of a topic, at most, that todo counts as small: one that may merge into a broader topic
TOPIC_CHARS = 64  # of a topic, cut after a whole word
WALL_CHARS = 3000  # of text, at most, of a page that checks whether a person asks: a document's page has more
EMPTY_CHARS = 100  # of text, at least, of a page of a document: one with less is filled by JavaScript, or empty
TITLE_HEADINGS = 3  # of the first headings of a text, of which the first that is a title names an untitled document
EDITABLE = ("title", "authors", "year", "date")  # what an edit sets: such as a title its source gave wrong
# A document's date, when it came out or took place: a day such as a meeting's 2026-11-19, a month, or a year.
DATE = re.compile(r"(1\d{3}|20\d\d)(-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?)?")
# How the list of documents sorts, by each column: the newest first, then titles, kinds and users A to Z.
SORTS = {
    "date": ("year = '', year {0}, date {0}, added DESC", "desc"),  # in a year, its days before the year alone
    "added": ("added {}", "desc"),
    "title": ("title COLLATE NOCASE {}, added DESC", "asc"),
    "kind": ("kind {}, year DESC, date DESC, added DESC", "asc"),
    "user": ("user = '', user COLLATE NOCASE {}, added DESC", "asc"),
}
MAIN_CHARS = 500  # of text in a page's <main>, from which that alone is its text, without the menus around it
# Words too common to find anything by: a search by words leaves them out, unless it has no others.
STOPWORDS = frozenset(
    "a an and are as at be but by can do does for from had has have how i if in into is it its may might my no not "
    "of on or our so such than that the their them then there these they this those to was we were what when where "
    "which while who why will with would you your".split()
)
ID = re.compile(r"^[a-z0-9][a-z0-9._-]{1,150}$")
NEW_ARXIV = re.compile(r"^(?:arxiv:\s*)?(\d{4}\.\d{4,5})(v\d+)?$", re.IGNORECASE)
OLD_ARXIV = re.compile(r"^(?:arxiv:\s*)?([a-z][a-z.-]*/\d{7})(v\d+)?$", re.IGNORECASE)
ARXIV_LINK = re.compile(
    r"^(?:https?://)?(?:www\.|export\.)?arxiv\.org/(?:abs|pdf|e-print|html)/([^?#\s]+?)(?:\.pdf)?/?(?:[?#].*)?$",
    re.IGNORECASE,
)
# A web address written without its scheme, such as link.springer.com/article/...: a host with a dot, then a path.
BARE_ADDRESS = re.compile(r"^(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?::\d+)?/\S*$", re.IGNORECASE)
DOI = re.compile(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/\S+)$", re.IGNORECASE)
ARXIV_DOI = re.compile(r"^10\.48550/arxiv\.(.+)$", re.IGNORECASE)
# The records of sites that show them with JavaScript alone, or behind a bot check: they come by their APIs.
INSPIRE_LINK = re.compile(r"^https?://(?:www\.)?inspirehep\.net/(?:api/)?literature/(\d+)/?(?:[?#].*)?$", re.I)
CDS_LINK = re.compile(r"^https?://cds\.cern\.ch/record/(\d+)(?:[/?#].*)?$", re.I)
ARCHIVE_LINK = re.compile(r"^https?://(?:www\.)?archive\.org/details/([^/?#]+)", re.I)
MARC = "{http://www.loc.gov/MARC21/slim}"
# What sites give a program instead of the document: a check whether a person asks, by a mark of its markup. A mark
# counts on a page of little text alone, as the page of a document may load the script of a check too.
WALLS = (
    ("Cloudflare's bot check", re.compile(
        r"<title>\s*(?:just a moment|attention required)|cf-browser-verification|cf_chl_opt|cf-turnstile", re.I
    )),
    ("Anubis's bot check", re.compile(r"\banubis\b|\bnot a bot\b", re.I)),
    ("an Incapsula block", re.compile(r"incapsula|_incap_", re.I)),
    ("an AWS WAF bot check", re.compile(r"awswaf|aws-waf", re.I)),
    ("Radware's bot check", re.compile(r"perfdrive|radware", re.I)),
    ("DDoS-Guard's bot check", re.compile(r"ddos-guard", re.I)),
    ("a CAPTCHA", re.compile(
        r"captcha|human verification|verify (?:that )?you are (?:a )?human|are you a robot|\bnot a robot\b", re.I
    )),
)  # fmt: skip
# The markup a title may hold, such as <i>EM</i> in a journal's record: its words stay.
TITLE_TAGS = re.compile(
    r"</?(?:i|b|u|em|strong|sub|sup|scp|span|small|tt|font|br|a|mml:[a-z]+|jats:[a-z-]+)(?:\s[^<>]*)?/?>", re.I
)
# A number in front of a title: an article's of an old journal, such as LIII. or I.—, or a section's of a manual's
# page, such as 8.8.3.
NUMBERED = re.compile(r"^(?:[IVXLC]{2,}\.\s+|[IVXLC]+\.\s*[\u2013\u2014]\s*|\d+(?:\.\d+)*\.\s+)")
SITE_SEPARATORS = (
    " | ",
    " - ",
    " \u2013 ",
    " \u2014 ",
    " \u00b7 ",
    " :: ",
    " : ",
)  # between a page's title and its site's name
# What is not a document's title, as the metadata of a PDF or the first headings of its text may give: a section,
# a file's name, a draft's or a template's words.
NOT_TITLE = re.compile(
    r"^(?:abstract|contents|table of contents|introduction|preface|foreword|acknowledge?ments?|references|"
    r"bibliography|summary|untitled|no title|title|document\s*\d*|draft|.*\bdraft|preprint typeset .*|"
    r"powerpoint presentation|slide \d+|microsoft (?:word|powerpoint|excel) - .*|"
    r".*\.(?:pdf|docx?|tex|dvi|ps|eps|pptx?|indd|qxd|rtf|txt))$",
    re.I,
)
NOT_TITLE_START = re.compile(r"^(?:\d+(?:\.\d+)*\.?|[IVX]+\.|©|\(c\)|copyright)\s", re.I)  # a section, a copyright
# What a text cites: arXiv papers in their usual spellings, DOIs, links, and [[id]], a summary's link to a document.
ARXIV_REF = re.compile(
    r"(?:arxiv[:\s]\s*|arxiv\.org/(?:abs|pdf)/|eprint\s*=\s*[{\"]\s*|\\eprint\{)(\d{4}\.\d{4,5}|[a-z][a-z.-]*/\d{7})",
    re.IGNORECASE,
)
DOI_REF = re.compile(r"\b(10\.\d{4,9}/[^\s\"'{}<>\[\],;]+)")
URL_REF = re.compile(r"https?://[^\s\"'<>()\[\]{}]+")
WIKI_REF = re.compile(r"\[\[([a-z0-9][a-z0-9._-]{1,150})\]\]")
TEX_SECTION = re.compile(r"\\(?:sub)*section\*?\{([^}]*)\}")
MD_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV_NS = "{http://arxiv.org/schemas/atom}"
TEXT_TYPES = ("text/plain", "text/markdown", "text/x-tex", "application/x-tex", "application/json", "text/csv")
HTML_TYPES = ("text/html", "application/xhtml+xml")
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, authors TEXT NOT NULL DEFAULT '',
    year TEXT NOT NULL DEFAULT '', date TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    doi TEXT NOT NULL DEFAULT '', added REAL NOT NULL, added_by TEXT NOT NULL DEFAULT '',
    line TEXT NOT NULL DEFAULT '', summarized INTEGER NOT NULL DEFAULT 0, topics TEXT NOT NULL DEFAULT '[]',
    head INTEGER, stamp TEXT NOT NULL DEFAULT '', user TEXT NOT NULL DEFAULT ''
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(doc UNINDEXED, part UNINDEXED, section, text,
    tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS pending (chunk INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS refs (doc TEXT NOT NULL, ref TEXT NOT NULL, kind TEXT NOT NULL, PRIMARY KEY (doc, ref, kind));
CREATE TABLE IF NOT EXISTS similar (a TEXT NOT NULL, b TEXT NOT NULL, score REAL NOT NULL, PRIMARY KEY (a, b));
CREATE TABLE IF NOT EXISTS reading (doc TEXT PRIMARY KEY, queued REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS places (doc TEXT PRIMARY KEY, x REAL NOT NULL, y REAL NOT NULL);
"""


class KnowledgeError(ValueError):
    """What the knowledge base cannot do, said for the agent or the person who asked."""


class Busy(KnowledgeError):
    """A site's answer that it is busy, HTTP 429 or 503: ask again later, after `wait` seconds when it says."""

    def __init__(self, message: str, wait: float) -> None:
        super().__init__(message)
        self.wait = wait


def check_date(text: str) -> str:
    """Return `text`, the date of a document, checked: a day such as 2026-11-19, a month such as 2026-11 or a year
    such as 2026, or "" for none.
    """
    text = text.strip()
    if text and not DATE.fullmatch(text):
        raise KnowledgeError(f"A date is a day, a month or a year, such as 2026-11-19, 2026-11 or 2026: not {text}.")
    if len(text) == 10:
        try:
            dt.date.fromisoformat(text)
        except ValueError:
            raise KnowledgeError(f"{text} is no day of the calendar.") from None
    return text


@dataclass
class Page:
    """What a web address gave: the address it ended at, its media type and its bytes."""

    url: str
    type: str  # the media type, lowercase, without its parameters
    body: bytes
    charset: str = "utf-8"

    def text(self) -> str:
        """Return the body as text, in its charset."""
        try:
            return self.body.decode(self.charset or "utf-8", errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


Fetch = Callable[[str, dict[str, str]], Page]


def public(url: str) -> None:
    """Refuse `url` unless it is a web address of the public internet: never the daemon's own machine, nor the
    pcs of the group, which an agent could otherwise reach through it.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise KnowledgeError(f"{url} is not a web address.")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        found = socket.getaddrinfo(parts.hostname, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as e:
        raise KnowledgeError(f"{parts.hostname} is not found: {e}.") from e
    for info in found:
        if not ipaddress.ip_address(str(info[4][0]).split("%")[0]).is_global:
            raise KnowledgeError(f"{parts.hostname} is not on the public internet: only public pages are fetched.")


def fetch(
    url: str, headers: dict[str, str] | None = None, proxy: str | None = None, hosts: tuple[str, ...] = ()
) -> Page:
    """Return what `url` gives, following its redirects, each of them to the public internet; at most MAX_BYTES. A
    site that cannot be reached, such as one whose TLS handshake fails, or that times out, is a KnowledgeError, which
    says why to the agent or person who added it. Through `proxy` if given, such as the tunnel to CERN of a runner,
    and then to the hosts of `hosts` alone, at every redirect: nothing else of the network it leads into.
    """
    agent = {"User-Agent": USER_AGENT, **(headers or {})}
    with httpx.Client(timeout=FETCH_SECONDS, headers=agent, proxy=proxy) as client:
        for _ in range(REDIRECTS + 1):
            public(url)
            if hosts and (urlsplit(url).hostname or "").lower() not in hosts:
                raise KnowledgeError(f"{url} is not fetched this way: {', '.join(hosts)} alone is.")
            try:
                with client.stream("GET", url) as response:
                    if response.is_redirect and "location" in response.headers:
                        url = urljoin(url, response.headers["location"])
                        continue
                    if response.status_code in (429, 503):  # too many requests, or later
                        wait = response.headers.get("retry-after", "").strip()
                        raise Busy(
                            f"{url} answered HTTP {response.status_code}.", float(wait) if wait.isdigit() else 0.0
                        )
                    if response.status_code >= 400:
                        raise KnowledgeError(f"{url} answered HTTP {response.status_code}.")
                    body = bytearray()
                    for piece in response.iter_bytes():
                        body += piece
                        if len(body) > MAX_BYTES:
                            raise KnowledgeError(f"{url} is larger than {MAX_BYTES // 1_000_000} MB.")
                    kind, _, rest = response.headers.get("content-type", "").partition(";")
                    charset = re.search(r"charset=([\w.-]+)", rest)
                    return Page(
                        str(response.url), kind.strip().lower(), bytes(body), charset.group(1) if charset else "utf-8"
                    )
            except httpx.HTTPError as e:
                raise KnowledgeError(f"{url} could not be fetched: {type(e).__name__}: {e}.") from e
    raise KnowledgeError(f"{url} redirects more than {REDIRECTS} times.")


class _Reader(html.parser.HTMLParser):
    """The readable text of a web page: its headings, paragraphs, lists and code, without its scripts, styles,
    navigation and forms. What a page shows without JavaScript stays, such as the posts of a Discourse forum.
    """

    SKIP = frozenset({"script", "style", "svg", "template", "iframe", "nav", "footer", "form", "button", "select"})
    BLOCK = frozenset({
        "p", "div", "br", "tr", "pre", "blockquote", "section", "article", "table", "ul", "ol", "dd", "dt", "hr",
        "main", "aside", "figcaption", "details", "summary",
    })  # fmt: skip

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.main: list[str] = []  # the text inside <main>
        self.meta: dict[str, list[str]] = {}  # the meta tags, by name or property, lowercase
        self.images: list[str] = []  # the addresses of its images, in their order
        self.title = ""
        self._skip = 0
        self._pre = 0
        self._main = 0
        self._in_title = False

    def _add(self, text: str) -> None:
        self.parts.append(text)
        if self._main:
            self.main.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "meta":
            found = dict(attrs)
            content = " ".join(str(found.get("content") or "").split())
            names = {str(found.get(key) or "").lower() for key in ("name", "property")} - {""}
            for name in sorted(names) if content else []:  # such as name="title" property="og:title": both
                self.meta.setdefault(name, []).append(content)
            return
        if tag == "main":
            self._main += 1
        if tag == "img" and not self._skip:
            found = dict(attrs)
            source = str(found.get("src") or found.get("data-src") or "")
            if source and not source.startswith("data:") and source not in self.images:
                self.images.append(source)
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif re.fullmatch(r"h[1-6]", tag):
            self._add("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "li":
            self._add("\n- ")
        elif tag == "pre":
            self._pre += 1
            self._add("\n```\n")
        elif tag in self.BLOCK:
            self._add("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "main":
            self._main = max(0, self._main - 1)
        if tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._in_title = False
        elif tag == "pre":
            self._pre = max(0, self._pre - 1)
            self._add("\n```\n")
        elif tag in self.BLOCK or re.fullmatch(r"h[1-6]", tag):
            self._add("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skip:
            self._add(data if self._pre else re.sub(r"\s+", " ", data))


def _tidy(text: str) -> str:
    """Return `text` without trailing spaces and runs of blank lines."""
    lines = [line.rstrip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def page_info(markup: str) -> tuple[str, str, dict[str, list[str]]]:
    """Return the title, the readable text and the meta tags of web page `markup`: the text of its <main> when that
    holds MAIN_CHARS of it, without the menus around it, else all of it.
    """
    reader = _read(markup)
    main = _tidy("".join(reader.main))
    text = main if len(main) >= MAIN_CHARS else _tidy("".join(reader.parts))
    return " ".join(html.unescape(reader.title).split()), text, reader.meta


def _read(markup: str) -> _Reader:
    reader = _Reader()
    reader.feed(markup)
    reader.close()
    return reader


def page_images(markup: str, base: str) -> list[str]:
    """Return the addresses of the images of web page `markup` at `base`, at most PAGE_IMAGES, each once."""
    found: list[str] = []
    for source in _read(markup).images:
        address = urljoin(base, source)
        if address.startswith(("http://", "https://")) and address not in found:
            found.append(address)
    return found[:PAGE_IMAGES]


def _run(command: list[str], seconds: float = 300) -> None:
    """Run `command`, a tool of poppler; one that is missing, fails or takes too long leaves no images, no error."""
    try:
        subprocess.run(command, capture_output=True, timeout=seconds, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


def pdf_images(pdf: Path, folder: Path) -> None:
    """Extract the images that PDF `pdf` holds into `folder`, as PNG named by page, with pdfimages; the small go."""
    _folder(folder)
    _run(["pdfimages", "-png", "-p", str(pdf), str(folder / "image")])
    for path in folder.glob("image-*"):
        if path.stat().st_size < IMAGE_BYTES:
            path.unlink()


def pdf_pages(pdf: Path, folder: Path) -> None:
    """Render the first PAGES pages of PDF `pdf` into `folder` as PNG, with pdftoppm: its drawn plots too. RENDERERS
    pdftoppm render them at once, RENDER_PAGES each, so that a long PDF's pages do not hold up its add; their files
    are named as one pdftoppm names them, page-001.png and on.
    """
    _folder(folder)
    render = ["pdftoppm", "-png", "-r", str(PAGE_DPI)]
    pages = min(pdf_page_count(pdf), PAGES)
    if not pages:  # pdfinfo cannot say: one pdftoppm, which renders what it can
        _run([*render, "-l", str(PAGES), str(pdf), str(folder / "page")])
        return
    parts = [(first, min(first + RENDER_PAGES - 1, pages)) for first in range(1, pages + 1, RENDER_PAGES)]
    with ThreadPoolExecutor(min(RENDERERS, len(parts))) as pool:
        list(
            pool.map(
                lambda part: _run([*render, "-f", str(part[0]), "-l", str(part[1]), str(pdf), str(folder / "page")]),
                parts,
            )
        )


def pdf_page_count(pdf: Path) -> int:
    """Return how many pages PDF `pdf` has, as pdfinfo says: 0 when it cannot say."""
    try:
        found = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, timeout=60, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return 0
    pages = re.search(r"^Pages:\s+(\d+)\s*$", found.stdout, re.MULTILINE)
    return int(pages.group(1)) if pages else 0


def figure_preview(figure: Path, target: Path) -> None:
    """Render PDF figure `figure` of a TeX source as PNG at `target`, for a browser and a vision model."""
    _run(["pdftoppm", "-png", "-r", "150", "-singlefile", "-f", "1", str(figure), str(target.with_suffix(""))], 60)


def page_text(markup: str) -> tuple[str, str]:
    """Return the title and the readable text of web page `markup`."""
    title, text, _ = page_info(markup)
    return title, text


def signs_in(page: Page) -> bool:
    """Return whether `page` is what Indico gives in place of what it protects: CERN's sign-in, where it sends who it
    does not know, or the form for the key of an event that has one.
    """
    if (urlsplit(page.url).hostname or "").lower() in SSO_HOSTS:
        return True
    return page.type == "text/html" and ACCESS_KEY.search(page.text()) is not None


def wall_of(markup: str) -> str:
    """Return what web page `markup` is when a site gave it instead of the document: a bot check, such as
    Cloudflare's or Anubis's, or a page without text or images, which JavaScript alone fills; "" for the page of a
    document, such as a forum's post of a line and a plot.
    """
    _, text, tags = page_info(markup)
    if scholarly(tags).get("title"):
        return ""  # the record of a work, which no bot check has
    if len(text) < WALL_CHARS:
        for name, mark in WALLS:
            if mark.search(markup):
                return name
    if len(text) < EMPTY_CHARS and not _read(markup).images:
        return "a page without text, which JavaScript alone fills, or an empty one"
    return ""


def site_of(tags: dict[str, list[str]]) -> str:
    """Return the name of the site of a page by its meta tags, such as GitHub: "" when they do not say."""
    return next((tags[name][0] for name in ("og:site_name", "application-name") if tags.get(name)), "")


def clean_title(text: str, site: str = "") -> str:
    """Return title `text` of a record or a page without its markup and entities, such as <i>EM</i>, without the
    number in front of it, such as LIII. or 8.8.3., and without the name of its site `site` before or after it, such
    as "| Wiley" or "GitHub - ".
    """
    title = " ".join(html.unescape(TITLE_TAGS.sub("", text)).split())
    names = {site, re.sub(r"\.(?:com|org|net|edu|gov|io)$", "", site, flags=re.I)} - {""}
    for name in sorted(names, key=len, reverse=True):
        for separator in SITE_SEPARATORS:
            if title.lower().endswith((separator + name).lower()):
                title = title[: -len(separator + name)]
            elif title.lower().startswith((name + separator).lower()):
                title = title[len(name + separator) :]
    return NUMBERED.sub("", title, count=1).strip() or " ".join(text.split())


def a_title(text: str) -> bool:
    """Return whether `text` may be the title of a document: words, and not a section such as Abstract or 1.
    Introduction, a copyright, a file's name or a draft's word, as the metadata of a PDF or its first headings may
    give.
    """
    words = text.split()
    return 2 <= len(words) <= 40 and len(text) >= 10 and not NOT_TITLE.match(text) and not NOT_TITLE_START.match(text)


def pdf_title(path: Path) -> str:
    """Return the title that PDF `path` gives in its metadata, cleaned, or "" when it gives none, or what is not one,
    such as a file's name or "ATLAS draft".
    """
    try:
        done = subprocess.run(["pdfinfo", "-enc", "UTF-8", str(path)], capture_output=True, timeout=60, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    found = re.search(r"^Title:[ \t]*(.*)$", done.stdout.decode("utf-8", errors="replace"), re.MULTILINE)
    title = clean_title(found.group(1)) if found else ""
    return title if a_title(title) else ""


def title_in(text: str) -> str:
    """Return the title that Markdown `text` of a document starts with: the first of its first TITLE_HEADINGS
    headings that may be one, such as Docling writes of a PDF; "" when none may.
    """
    for mark in list(MD_HEADING.finditer(text))[:TITLE_HEADINGS]:
        heading = clean_title(mark.group(1).strip("*_ "))
        if a_title(heading):
            return heading
    return ""


def person(name: str) -> str:
    """Return the name of a person as one writes it: "Cowan, Glen" is Glen Cowan, and "Bellman, Richard, 1920-1984"
    of a library's record Richard Bellman.
    """
    name = re.sub(r",\s*(?:\d{4}\s*-\s*(?:\d{4})?|-\s*\d{4})\.?$", "", " ".join(name.split()))
    return " ".join(reversed(name.split(", ", 1))) if ", " in name else name


def retitled(text: str, old: dict[str, Any], new: dict[str, Any]) -> str:
    """Return `text`, the text of a document whose head document_text wrote of meta `old`, with the head of meta
    `new` in its place: its title and its authors, then the rest as it was.
    """
    rest = text
    heading = f"# {old.get('title')}\n" if old.get("title") else ""
    if heading and rest.startswith(heading):
        rest = rest[len(heading) :].lstrip("\n")
        authors = ", ".join(old.get("authors") or [])
        if authors and rest.startswith(f"{authors}\n"):
            rest = rest[len(authors) :].lstrip("\n")
    head = [f"# {new['title']}"] if new.get("title") else []
    if new.get("authors"):
        head.append(", ".join(new["authors"]))
    return "\n\n".join([*head, rest.strip()]).strip() + "\n"


def scholarly(tags: dict[str, list[str]]) -> dict[str, Any]:
    """Return what the meta tags of a page say of the work it shows: title, authors, year, DOI, journal, abstract and
    the address of its PDF, from the tags that Google Scholar reads, then those of Dublin Core and Open Graph.
    """

    def first(*names: str) -> str:
        return next((tags[name][0] for name in names if tags.get(name)), "")

    found: dict[str, Any] = {}
    title = clean_title(first("citation_title", "dc.title", "og:title"), site_of(tags))
    if title:
        found["title"] = title
    authors = tags.get("citation_author") or tags.get("dc.creator") or []
    if authors:  # "Cowan, Glen" is Glen Cowan
        found["authors"] = [person(name) for name in authors]
    year = re.search(
        r"\b(1[89]\d\d|20\d\d)\b",
        first(
            "citation_publication_date", "citation_date", "citation_online_date", "dc.date", "article:published_time"
        ),
    )
    if year:
        found["year"] = year.group(1)
    doi = doi_of(first("citation_doi", "prism.doi")) or doi_of(first("dc.identifier"))
    if doi:
        found["doi"] = doi
    journal = first("citation_journal_title", "citation_conference_title", "prism.publicationname")
    if journal:
        found["journal"] = journal
    abstract = first("citation_abstract", "dc.description", "og:description", "description")
    if abstract:
        found["abstract"] = page_text(abstract)[1] if "<" in abstract else abstract
    pdf = first("citation_pdf_url")
    if pdf.startswith(("http://", "https://")):
        found["pdf_url"] = pdf
    return found


def document_text(meta: dict[str, Any], title: str, body: str) -> str:
    """Return the text of a document: its title, from `meta` or `title`, its authors and its abstract, then `body`."""
    head = [f"# {meta.get('title') or title}"] if meta.get("title") or title else []
    if meta.get("authors"):
        head.append(", ".join(meta["authors"]))
    if meta.get("abstract"):
        head.append(f"## Abstract\n\n{meta['abstract']}")
    return "\n\n".join([*head, body.strip()]).strip() + "\n"


def tex_of(files: Iterable[str]) -> bool:
    """Return whether `files`, the names of those of a document, hold a TeX source."""
    return any(name.startswith("source/") for name in files)


def added_here(doc: str, meta: dict[str, Any] | None) -> bool:
    """Return whether document `doc` of `meta` is one the knowledge base added, from an external source, as it names
    and files them: not one written in its folder by hand, such as a summary an agent wrote, which goes on the board.
    """
    kind = str((meta or {}).get("kind") or "")
    return kind in KINDS and doc.startswith(f"{kind}-") and isinstance((meta or {}).get("files"), list)


def original_of(files: Iterable[str]) -> str:
    """Return the file of a document of `files`, the names of its files, of which Docling writes its text in
    Markdown: its PDF, its other document, such as a DOCX or an image, or its web page; empty for one that has a TeX
    source or a text of its own, or none of those.
    """
    names = set(files)
    if "text.md" in names or tex_of(names):
        return ""
    others = sorted(name for name in names if name.startswith("document."))
    return next((name for name in ["paper.pdf", *others, "page.html"] if name in names), "")


def download_name(meta: dict[str, Any], file: str) -> str:
    """Return the name to save file `file` of document `meta` under: a file's own name, else its title."""
    own = Path(str(meta.get("source") or ""))
    suffix = ".md" if file == "text.md" else Path(file).suffix
    if meta.get("kind") == "file" and own.stem and (file == "text.md" or own.suffix.lower() == suffix.lower()):
        name = own.stem
    else:
        name = str(meta.get("title") or "")
    name = " ".join(UNSAFE_NAME.sub(" ", name).split())[:NAME_CHARS].rstrip(" .")
    return f"{name or meta.get('id') or 'document'}{suffix}"


def pdf_text(path: Path) -> str:
    """Return the text of PDF `path`, with pdftotext."""
    try:
        done = subprocess.run(
            ["pdftotext", "-enc", "UTF-8", "-q", str(path), "-"], capture_output=True, timeout=120, check=False
        )
    except FileNotFoundError as e:
        raise KnowledgeError("pdftotext is missing on the daemon's machine: install poppler.") from e
    except subprocess.TimeoutExpired as e:
        raise KnowledgeError(f"{path.name} took too long to read.") from e
    return done.stdout.decode("utf-8", errors="replace")


def tex_text(text: str, main: bool) -> str:
    """Return TeX `text` without its comments, and if `main`, from its \\begin{document} on."""
    lines = [re.sub(r"(?<!\\)%.*", "", line) for line in text.splitlines()]
    text = "\n".join(lines)
    start = text.find("\\begin{document}")
    return text[start:] if main and start >= 0 else text


def arxiv_id(source: str) -> tuple[str, str] | None:
    """Return the arXiv id of `source` without its version, and its version (or ""), or None for another source."""
    source = source.strip()
    link = ARXIV_LINK.match(source)
    if link:
        source = link.group(1)
    for pattern in (NEW_ARXIV, OLD_ARXIV):
        found = pattern.match(source)
        if found:
            return found.group(1).lower() if pattern is OLD_ARXIV else found.group(1), found.group(2) or ""
    return None


def doi_of(source: str) -> str | None:
    """Return the DOI of `source`, lowercase, or None for another source."""
    found = DOI.match(source.strip())
    return found.group(1).rstrip(".)").lower() if found else None


def slug(text: str, chars: int = 60) -> str:
    """Return `text` as a part of a document's id: lowercase letters, digits, dots and dashes."""
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9.]+", "-", text.lower())).strip("-.")[:chars].strip("-.")


def short_hash(text: str | bytes) -> str:
    """Return 8 hex digits of the SHA-256 of `text`."""
    data = text.encode() if isinstance(text, str) else text
    return hashlib.sha256(data).hexdigest()[:8]


def refs_of(text: str) -> set[str]:
    """Return what `text` cites, as keys: arxiv:ID, doi:DOI, url:URL and doc:ID."""
    found = {f"arxiv:{match.group(1).lower()}" for match in ARXIV_REF.finditer(text)}
    found |= {f"doi:{match.group(1).rstrip('.)').lower()}" for match in DOI_REF.finditer(text)}
    found |= {f"url:{match.group(0).rstrip('.,);')}" for match in URL_REF.finditer(text)}
    found |= {f"doc:{match.group(1)}" for match in WIKI_REF.finditer(text)}
    return found


def when_of(row: sqlite3.Row | dict[str, Any]) -> str:
    """Return when the document of `row` came out or took place, as closely as it is known: its date, else the month
    of its arXiv number, else its year; "" when none is known.
    """
    if row["date"]:
        return str(row["date"])
    found = ARXIV_MONTH.match(str(row["id"])) if row["kind"] == "arxiv" else None
    if found:
        return f"{'19' if int(found[1]) >= 91 else '20'}{found[1]}-{found[2]}"  # arXiv began in 1991
    return str(row["year"])


def _match(query: str) -> list[str]:
    """Return the FTS5 queries of the words of `query`, the closest match first: the whole of it as a phrase, then
    every word of it that tells documents apart, then any of them, each word a prefix; all of its words when none
    tells them apart. A search takes the passages of each in turn, so a phrase is not lost among passages with one
    of its common words.
    """
    terms = [word for word in ("".join(c for c in part if c.isalnum()) for part in query.split()) if word]
    telling = [term for term in terms if term.lower() not in STOPWORDS] or terms
    queries = []
    if len(terms) > 1:
        queries.append('"' + " ".join(terms) + '"*')
    if len(telling) > 1:
        queries.append(" AND ".join(f'"{word}"*' for word in telling))
    if telling:
        queries.append(" OR ".join(f'"{word}"*' for word in telling))
    return queries


def passages(text: str, tex: bool) -> list[tuple[str, str]]:
    """Return `text` cut into passages of about CHUNK_CHARS, at its sections and paragraphs, each with its section."""
    marks = list((TEX_SECTION if tex else MD_HEADING).finditer(text))
    pieces = []
    start, section = 0, ""
    for mark in marks:
        pieces.append((section, text[start : mark.start()]))
        section, start = mark.group(1).strip()[:200], mark.end()
    pieces.append((section, text[start:]))
    found: list[tuple[str, str]] = []
    for section, body in pieces:
        current = ""
        for paragraph in (part.strip() for part in re.split(r"\n\s*\n", body)):
            while len(paragraph) > CHUNK_CHARS:
                cut = paragraph.rfind(" ", 0, CHUNK_CHARS)
                cut = cut if cut > CHUNK_CHARS // 2 else CHUNK_CHARS
                if current:
                    found.append((section, current))
                    current = ""
                found.append((section, paragraph[:cut].strip()))
                paragraph = paragraph[cut:].strip()
            if not paragraph:
                continue
            if current and len(current) + len(paragraph) > CHUNK_CHARS:
                found.append((section, current))
                current = ""
            current = f"{current}\n\n{paragraph}" if current else paragraph
        if current:
            found.append((section, current))
    return found[:CHUNKS]


def head_of(doc: str, meta: dict[str, Any], summary: str, text: str = "") -> str:
    """Return the head of document `doc` of `meta`, `summary` and `text`, the passage that stands for the whole of
    it, whose vector finds the documents close in meaning: its title, always, then its abstract and its summary, those
    it has, at most HEAD_CHARS. With neither an abstract nor a summary, the beginning of its text after its title,
    until the librarian summarizes it. Never its authors: names mean little to the model, and would draw the documents
    of the same people together, whatever they are about. The index finds a name by its words, see names_of.
    """
    abstract, summed = str(meta.get("abstract") or ""), _strip_heading(summary)
    parts = [str(meta.get("title") or doc), abstract, summed]
    if not abstract and not summed:
        parts.append(_strip_heading(without_names(text, meta)))
    return "\n\n".join(part for part in parts if part)[:HEAD_CHARS]


def names_of(meta: dict[str, Any]) -> str:
    """Return the authors of a document of `meta`, every one, as the index finds them by their words: a passage of
    its own, which is never embedded.
    """
    return ", ".join(str(name) for name in meta.get("authors") or [] if str(name).strip())


def without_names(text: str, meta: dict[str, Any]) -> str:
    """Return `text`, the text of a document of `meta`, without the line of its authors that document_text wrote at
    its head, for its passages that are embedded: a collaboration's thousands of names would be passages of names.
    """
    names = names_of(meta)
    paragraphs = text.split("\n\n")
    for index, paragraph in enumerate(paragraphs[:3] if names else []):
        if paragraph.strip() == names:
            return "\n\n".join(paragraphs[:index] + paragraphs[index + 1 :])
    return text


def embedded_text(part: str, section: str, text: str, title: str) -> str:
    """Return what the embedding model reads of a passage of a document of `title`: its head as it is, any other
    passage with the title and its section before it.
    """
    if part == "head":
        return text
    context = f"{title}: {section}" if section else title
    return f"{context}\n\n{text}"


def arxiv_entries(feed: bytes) -> list[dict[str, Any]]:
    """Return the papers of an Atom feed of the arXiv API: id, version, title, authors, abstract, dates,
    categories, DOI and journal.
    """
    try:
        root = ET.fromstring(feed)  # noqa: S314  the feed of arXiv's own API
    except ET.ParseError as e:
        raise KnowledgeError(f"arXiv answered with no feed: {e}.") from e
    found = []
    for entry in root.findall(f"{ATOM}entry"):
        link = (entry.findtext(f"{ATOM}id") or "").strip()
        parsed = arxiv_id(link)
        if parsed is None:
            continue  # an error entry, such as that of a malformed id
        published = (entry.findtext(f"{ATOM}published") or "").strip()
        found.append(
            {
                "id": parsed[0],
                "version": parsed[1],
                "title": " ".join((entry.findtext(f"{ATOM}title") or "").split()),
                "authors": [
                    " ".join((author.findtext(f"{ATOM}name") or "").split())
                    for author in entry.findall(f"{ATOM}author")
                ],
                "abstract": " ".join((entry.findtext(f"{ATOM}summary") or "").split()),
                "published": published,
                "updated": (entry.findtext(f"{ATOM}updated") or "").strip(),
                "year": published[:4],
                "categories": [str(tag.get("term")) for tag in entry.findall(f"{ATOM}category") if tag.get("term")],
                "doi": (entry.findtext(f"{ARXIV_NS}doi") or "").strip().lower(),
                "journal": " ".join((entry.findtext(f"{ARXIV_NS}journal_ref") or "").split()),
                "url": f"https://arxiv.org/abs/{parsed[0]}",
            }
        )
    return found


def inspire_record(found: dict[str, Any]) -> dict[str, Any]:
    """Return what a record of INSPIRE's API, its metadata, says of a work: title, authors (else its collaborations),
    year, abstract, report number, arXiv id, DOI, the addresses of the PDFs INSPIRE keeps, and its record in CDS.
    """

    def items(key: str) -> list[dict[str, Any]]:
        return [item for item in found.get(key) or [] if isinstance(item, dict)]

    def first(key: str, field: str = "value") -> str:
        return next((str(item[field]) for item in items(key) if item.get(field)), "")

    names = [person(str(author["full_name"])) for author in items("authors") if author.get("full_name")]
    teams = [f"{team['value']} Collaboration" for team in items("collaborations") if team.get("value")]
    year = first("publication_info", "year") or str(found.get("earliest_date") or "")[:4]
    abstract = first("abstracts")
    return {
        "title": clean_title(first("titles", "title")), "authors": names or teams,
        "year": year if re.fullmatch(r"\d{4}", year) else "",
        "abstract": page_text(abstract)[1] if "<" in abstract else " ".join(abstract.split()),
        "report": first("report_numbers"), "arxiv": first("arxiv_eprints"), "doi": first("dois").lower(),
        "pdfs": [str(item["url"]) for item in items("documents") if item.get("url")],
        "cds": next((str(item["value"]) for item in items("external_system_identifiers")
                     if item.get("schema") == "CDS" and item.get("value")), ""),
    }  # fmt: skip


def cds_record(xml: bytes) -> dict[str, Any]:
    """Return what a record of CDS in MARCXML, as its OAI-PMH gives it, says of a work: title, authors (else its
    collaborations), year, abstract, report number, arXiv id, DOI and the addresses of its PDFs. An answer without a
    record, such as OAI-PMH's error for an id it has not, says nothing: its title is "".
    """
    try:
        root = ET.fromstring(xml)  # noqa: S314  the answer of CDS's own interface
    except ET.ParseError as e:
        raise KnowledgeError(f"CDS answered with no record: {e}.") from e
    fields: dict[str, list[dict[str, str]]] = {}
    for field in root.iter(f"{MARC}datafield"):
        codes: dict[str, str] = {}
        for sub in field.findall(f"{MARC}subfield"):
            codes.setdefault(str(sub.get("code")), " ".join((sub.text or "").split()))
        fields.setdefault(str(field.get("tag")), []).append(codes)

    def first(tag: str, code: str = "a") -> str:
        return next((codes[code] for codes in fields.get(tag, []) if codes.get(code)), "")

    numbers = [codes for codes in fields.get("037", []) if codes.get("a")]  # report numbers, and arXiv's
    subtitle = first("245", "b")
    year = re.search(r"\b(1[89]\d\d|20\d\d)\b", first("260", "c") or first("269", "c"))
    return {
        "title": clean_title(first("245") + (f": {subtitle}" if subtitle else "")),
        "authors": [person(codes["a"]) for tag in ("100", "700") for codes in fields.get(tag, []) if codes.get("a")]
        or [codes["g"] for codes in fields.get("710", []) if codes.get("g")],
        "year": year.group(1) if year else "", "abstract": first("520"),
        "report": next((codes["a"] for codes in numbers if codes.get("9", "").lower() != "arxiv"), ""),
        "arxiv": next((codes["a"] for codes in numbers if codes.get("9", "").lower() == "arxiv"), ""),
        "doi": next((codes["a"] for codes in fields.get("024", []) if codes.get("2", "").upper() == "DOI"
                     and codes.get("a")), "").lower(),
        "pdfs": [codes["u"] for codes in fields.get("856", []) if codes.get("u", "").lower().endswith(".pdf")],
    }  # fmt: skip


def _write(path: Path, text: str | bytes) -> None:
    """Write `path` whole, readable by everyone: through a file beside it, so no reader sees half of it."""
    temporary = path.with_name(f".{path.name}.tmp")
    if isinstance(text, bytes):
        temporary.write_bytes(text)
    else:
        temporary.write_text(text)
    temporary.chmod(0o644)
    os.replace(temporary, path)


def _folder(path: Path) -> Path:
    """Make folder `path`, readable by everyone, and return it."""
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o2755)
    return path


class Knowledge:
    """The knowledge base in `folder`, with its index in `index`, the daemon's alone."""

    def __init__(
        self,
        folder: Path,
        index: Path,
        fetcher: Fetch | None = None,
        owner_of: Callable[[str], str] | None = None,
        uses_docling: bool = False,
        through_cern: Callable[[str], Page] | None = None,
        through_indico: Callable[[str, str], Page] | None = None,
        through_cds: Callable[[str, str], Page] | None = None,
        indico: IndicoConfig | None = None,
    ) -> None:
        self.folder = _folder(folder)
        self.documents_dir = _folder(folder / "documents")
        self.trash = _folder(folder / ".trash")
        aliases = self.folder / ALIASES
        # Each topic merged into another, by its old name: a write of the old name files under the kept one.
        self._aliases: dict[str, str] = json.loads(aliases.read_text()) if aliases.is_file() else {}
        self.fetch = fetcher or (lambda url, headers: fetch(url, headers))
        # A file of CDS, fetched through a runner's tunnel to CERN, whose network CDS lets in without its bot check.
        self.through_cern = through_cern
        # A page or a file that Indico protects, fetched on the runner of the user who adds it, with their token.
        self.through_indico = through_indico
        # A record of CDS that CDS restricts, such as an internal note of ATLAS, and its files, fetched on the runner of
        # the user who adds it, signed in to CDS with their CERN login.
        self.through_cds = through_cds
        self.indico = indico  # the Indico whose events' addresses add every talk of them
        self.imports: dict[str, threading.Thread] = {}  # the events of Indico whose talks are being added, by number
        self._lock = WatchedRLock("the knowledge base")  # the log names a long hold of it, or a long wait
        self._arxiv_turn = threading.Condition()  # one request to arXiv at a time, see _arxiv_get
        self._arxiv_busy = False  # a request to arXiv holds the turn
        self._arxiv_searches = 0  # searches of arXiv that wait for the turn: they go before the other requests
        self._arxiv_next = 0.0
        self._graph: tuple[int, dict[str, Any]] | None = None
        self._parts: dict[tuple[str, tuple[str, ...]], dict[str, list[float]]] = {}  # by map and documents
        self._parts_lock = threading.Lock()  # one part drawn at a time
        # arXiv records a search or a prefetch brought, by id: an add of one of them asks arXiv for its files alone.
        self._records: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._searches: OrderedDict[tuple[str, int], tuple[float, list[dict[str, Any]]]] = OrderedDict()  # by query
        self.owner_of = owner_of  # the user who owns a subforum: what its agents add, they add for that user
        self.uses_docling = uses_docling  # whether Docling writes the text of the documents without a TeX source
        self.version = 0
        self._path = index
        self._db = sqlite3.connect(index, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        index.chmod(0o600)
        # Connections that only read, for the search of the whole base by meaning, which takes seconds: it runs
        # beside the writes and the other reads, without the lock, as the index keeps a log of its writes (WAL).
        self._readers: queue.SimpleQueue[sqlite3.Connection] = queue.SimpleQueue()
        self._index_stale = False  # INDEX.md lags the index: its writer writes it, out of the lock
        self._index_writer: threading.Thread | None = None
        self._index_file_lock = threading.Lock()  # one write of INDEX.md at a time
        self._closed = threading.Event()  # wakes the writer of INDEX.md, to end
        with self._lock:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.executescript(SCHEMA)
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(documents)")}
            if "user" not in columns:  # an index from before the users were kept: fill_users names them
                self._db.execute("ALTER TABLE documents ADD COLUMN user TEXT NOT NULL DEFAULT ''")
            if "date" not in columns:  # an index from before the dates, when no document had one
                self._db.execute("ALTER TABLE documents ADD COLUMN date TEXT NOT NULL DEFAULT ''")
            if self._db.execute("SELECT 1 FROM documents LIMIT 1").fetchone() is None:  # a new base: of the rule of now
                self._db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('head_rule', ?)", (EMBED_RULE,))
        self.vectors = self._load_vectors()

    def _load_vectors(self) -> bool:
        """Load sqlite-vec, and return whether it loaded: without it, the index finds by words alone."""
        try:
            import sqlite_vec  # here: without it, the index works on, by words

            with self._lock:
                self._db.enable_load_extension(True)
                sqlite_vec.load(self._db)
                self._db.enable_load_extension(False)
        except (ImportError, AttributeError, sqlite3.Error):
            return False
        return True

    def close(self) -> None:
        """Write INDEX.md if it lags, and close the index."""
        self._closed.set()
        self.flush_index()
        with self._lock:
            while True:
                try:
                    self._readers.get_nowait().close()
                except queue.Empty:
                    break
            self._db.close()

    @contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        """Lend a connection that only reads the index, with its vectors, to one thread: one that waits, or a new one."""
        try:
            db = self._readers.get_nowait()
        except queue.Empty:
            db = sqlite3.connect(f"file:{self._path}?mode=ro", uri=True, check_same_thread=False)
            db.row_factory = sqlite3.Row
            if self.vectors:
                import sqlite_vec  # loaded already: the index has its vectors

                db.enable_load_extension(True)
                sqlite_vec.load(db)
                db.enable_load_extension(False)
        try:
            yield db
        finally:
            self._readers.put(db)

    # Adding, summarizing and removing: the folder first, then the index, and the log of who did what.

    def add(
        self, source: str, who: str, forum: str = "", title: str = "", content: str = "", filename: str = "",
        topics: list[str] | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        """Add the document of `source` for `who` of subforum `forum`, or fetch it again when it is there, and return
        what it holds. A source is an arXiv id or link, a DOI, or a web address: of a page, such as a forum thread,
        or of a PDF; or `content`, a file in base64 named `filename`, such as a PDF a person has, under `title` if
        given; with a DOI as its source, the file is the paper of that DOI, whose document it becomes, such as one
        that its site keeps behind a bot check, and with a web address, where the document links. A file that `who`
        adds again under its name replaces its document, which keeps its summary and topics, as a page added again
        does. The document is filed under `topics` too, besides those it has. The base keeps external sources
        only: what the agents write themselves stays on the board. The address of an event of Indico adds every talk of
        it, in the background, and what it adds is returned: see add_event.
        """
        source = " ".join(source.split())
        if BARE_ADDRESS.match(source) and arxiv_id(source) is None and doi_of(source) is None:
            source = f"https://{source}"  # a site without its scheme; a bare DOI, such as 10.1016/x, stays a DOI
        doi = doi_of(source)
        if content and doi is not None and not ARXIV_DOI.match(doi):
            found = self._doi_file(doi, filename or "paper.pdf", base64.b64decode(content, validate=False), title)
        elif content:
            meta, files = self._file(filename or source or "file", base64.b64decode(content, validate=False), title)
            with self._lock:  # its own file of that name again, changed maybe: in its place, as a page added again
                rows = self._db.execute(
                    "SELECT id FROM documents WHERE kind = 'file' AND source = ? AND added_by = ? ORDER BY added DESC",
                    (meta["source"], who),
                ).fetchall()
            for row in rows:
                if str((self._meta(str(row[0])) or {}).get("added_in") or "") == forum:
                    meta["id"] = str(row[0])
                    break
            if source.startswith(("http://", "https://")):
                meta["url"] = source  # where a copy of it is, such as in a repository
            found = meta, files
        elif (paper := arxiv_id(source)) is not None:
            found = self._arxiv(*paper)
        elif (doi := doi_of(source)) is not None:
            arxiv = ARXIV_DOI.match(doi)
            found = self._arxiv(*(arxiv_id(arxiv.group(1)) or (arxiv.group(1), ""))) if arxiv else self._doi(doi)
        elif (record := INSPIRE_LINK.match(source)) is not None:
            found = self._inspire(record.group(1))
        elif (record := CDS_LINK.match(source)) is not None:
            found = self._cds(record.group(1), (self.owner_of(forum) if forum and self.owner_of else "") or who)
        elif self.indico is not None and (event := event_of(self.indico, source)) is not None:
            return self.add_event(event, who, forum, topics or [])
        elif source.startswith(("http://", "https://")):
            found = self._url(source, (self.owner_of(forum) if forum and self.owner_of else "") or who)
        else:
            raise KnowledgeError(
                "Name a source: an arXiv id or link, a DOI, or the address of a web page or of a PDF. The base keeps "
                "external sources only: what you found goes on the board."
            )
        meta, files = found
        return self._store(meta, files, who, forum, topics or [])

    def add_event(
        self, event: str, who: str, forum: str, topics: list[str], day: str = "", pages: bool = True
    ) -> dict[str, Any]:
        """Add every talk of event `event` of Indico, by its number, for `who` of subforum `forum`, under `topics`, in
        the background: its PDFs, else its other files but images, else, with `pages`, its page when it has an
        abstract, each with the talk's title, speakers and year; a talk that is there already, or cancelled, is left
        out, and with `day`, such as 2026-12-08, a talk of another day. What Indico protects comes through the runner
        of whom it is added for, with their Indico API token. Return what it adds.
        """
        user = (self.owner_of(forum) if forum and self.owner_of else "") or who
        found = self._event(event, user)
        items, left = talks_of(found, pages)
        if day:
            items = [item for item in items if item["date"] == day]
        adding = [item for item in items if not self._has(item["url"])]
        with self._lock:
            running = self.imports.get(event)
            if running is not None and running.is_alive():
                raise KnowledgeError(f"The talks of event {event} are being added already.")
            thread = threading.Thread(
                target=self._add_talks,
                args=(event, adding, user, who, forum, topics),
                daemon=True,
                name=f"indico-{event}",
            )
            self.imports[event] = thread
        thread.start()
        talks = [talk for talk in found.get("contributions") or [] if isinstance(talk, dict)]
        return {
            "import": {
                "event": event, "title": str(found.get("title") or ""), "url": str(found.get("url") or ""),
                "talks": len(talks), "adding": len(adding), "there": len(items) - len(adding), "left_out": left,
            }
        }  # fmt: skip

    def _event(self, event: str, user: str) -> dict[str, Any]:
        """Return event `event` of Indico with its contributions, as its export gives it: as anyone sees it, or else as
        `user` sees it, through their runner with their Indico API token.
        """
        assert self.indico is not None  # noqa: S101  an event's address is known by its Indico
        url = f"{self.indico.url}/export/event/{event}.json?detail=contributions&pretty=no"
        try:
            found = event_in(self.fetch(url, {"Accept": "application/json"}))
        except KnowledgeError:
            found = None
        if found is None and self.through_indico is not None:  # a protected one, as its user sees it
            try:
                found = event_in(self.through_indico(url, user))
            except KnowledgeError as e:
                raise KnowledgeError(f"Indico shows no event {event} to anyone: {e}") from None
        if found is None:
            raise KnowledgeError(f"Indico shows no event {event}: it does not exist, or {user} may not see it.")
        return found

    def ids_of(self, urls: list[str]) -> dict[str, str]:
        """Return the ids of the documents of addresses `urls`, by address: of those the base has."""
        found = {}
        with self._lock:
            for url in urls:
                row = self._db.execute("SELECT id FROM documents WHERE source = ? OR url = ? LIMIT 1", (url, url))
                kept = row.fetchone()
                if kept is not None:
                    found[url] = str(kept["id"])
        return found

    def _has(self, url: str) -> bool:
        """Return whether a document of address `url` is in the base."""
        with self._lock:
            found = self._db.execute("SELECT 1 FROM documents WHERE source = ? OR url = ? LIMIT 1", (url, url))
            return found.fetchone() is not None

    def _add_talks(
        self, event: str, items: list[dict[str, Any]], user: str, who: str, forum: str, topics: list[str]
    ) -> None:
        """Add `items`, the talks of event `event`, one after the other, each with its title, speakers and day."""
        added, failed = 0, []
        for item in items:
            try:
                meta, files = self._url(item["url"], user)
                meta.update({key: item[key] for key in ("title", "authors", "year", "date") if item[key]})
                self._store(meta, files, who, forum, topics)
                added += 1
            except (KnowledgeError, OSError, sqlite3.Error) as e:
                failed.append(f"{item['url']}: {e}")
        logger.info(
            f"The knowledge base added {added} of {len(items)} talks of Indico event {event} for {who}"
            + (f"; failed: {'; '.join(failed[:10])}" if failed else "")
        )

    def _arxiv(self, paper: str, version: str) -> tuple[dict[str, Any], dict[str, bytes]]:
        """Return the meta and the files of arXiv paper `paper`: its TeX source, or its PDF when it has none, or one
        too large to keep.
        """
        known = self._records.pop(paper, None) if not version else None
        entries = (
            [known] if known else arxiv_entries(self._arxiv_get(f"{ARXIV_API}?id_list={quote(paper + version)}").body)
        )
        if not entries:
            raise KnowledgeError(f"arXiv has no paper {paper}.")
        meta = {**entries[0], "kind": "arxiv", "id": f"arxiv-{paper.replace('/', '_')}", "arxiv": paper}
        meta["source"] = f"arXiv:{paper}{version}"
        try:
            files = unpack(self._arxiv_get(ARXIV_SOURCE.format(id=paper + version)).body)
        except Busy:
            raise  # arXiv, still busy after its waits, is not asked for the PDF besides
        except KnowledgeError as e:  # no source, or one larger than MAX_BYTES: its PDF, as of a paper without TeX
            try:
                pdf = self._arxiv_get(ARXIV_PDF.format(id=paper + version)).body
            except KnowledgeError:
                raise e from None
            files = {"paper.pdf": pdf} if pdf[:5] == b"%PDF-" else {}
        if not files:
            raise KnowledgeError(f"arXiv:{paper} has neither a TeX source nor a PDF.")
        return meta, files

    def prefetch(self, papers: list[str]) -> int:
        """Ask arXiv for the records of `papers`, by their ids, RECORDS at a time, for the adds that follow: one
        request for many, rather than one for each. Return how many records came.
        """
        wanted = []
        for paper in papers:
            parsed = arxiv_id(str(paper))
            if parsed is not None and parsed[0] not in self._records and parsed[0] not in wanted:
                wanted.append(parsed[0])
        came = 0
        for start in range(0, len(wanted), RECORDS):
            batch = wanted[start : start + RECORDS]
            url = f"{ARXIV_API}?id_list={quote(','.join(batch))}&max_results={len(batch)}"
            found = arxiv_entries(self._arxiv_get(url).body)
            self._keep_records(found)
            came += len(found)
        return came

    def _keep_records(self, entries: list[dict[str, Any]]) -> None:
        """Keep the arXiv records of `entries` for the adds that follow, the newest RECORDS_KEPT of them."""
        for entry in entries:
            self._records[entry["id"]] = dict(entry)
            self._records.move_to_end(entry["id"])
        while len(self._records) > RECORDS_KEPT:
            self._records.popitem(last=False)

    def _arxiv_get(self, url: str, search: bool = False) -> Page:
        """Return what arXiv gives at `url`: one request at a time, their starts ARXIV_GAP seconds apart, as its terms
        ask, a `search` before the other requests that wait, as an agent waits for its answer, and the files of an add
        can wait. When arXiv answers that it is busy, no request goes to it for the next of ARXIV_WAITS, and then this
        one is asked again.
        """
        with self._arxiv_turn:
            if search:
                self._arxiv_searches += 1
            while self._arxiv_busy or (not search and self._arxiv_searches):
                self._arxiv_turn.wait()
            if search:
                self._arxiv_searches -= 1
            self._arxiv_busy = True
        try:
            waits = list(ARXIV_WAITS)
            while True:
                time.sleep(max(0.0, self._arxiv_next - time.monotonic()))
                self._arxiv_next = time.monotonic() + ARXIV_GAP  # from its start: a download takes its own time
                try:
                    return self.fetch(url, {})
                except Busy as e:
                    if not waits:
                        self._arxiv_next = time.monotonic() + ARXIV_GAP
                        raise
                    pause = min(max(waits.pop(0), e.wait), ARXIV_WAITS[-1])
                    self._arxiv_next = time.monotonic() + pause  # from its answer
                    logger.warning(f"{e} arXiv is asked again in {pause:.0f} s.")
        finally:
            with self._arxiv_turn:
                self._arxiv_busy = False
                self._arxiv_turn.notify_all()

    def _record(self, doi: str) -> dict[str, Any]:
        """Return the meta of DOI `doi`, its id and its record from doi.org: title, authors, year, journal and
        abstract, as far as it has them.
        """
        meta: dict[str, Any] = {"kind": "doi", "id": f"doi-{slug(doi, 80)}-{short_hash(doi)}", "doi": doi}
        try:
            url = f"https://doi.org/{doi}"
            record = json.loads(self.fetch(url, {"Accept": "application/vnd.citationstyles.csl+json"}).text())
        except (KnowledgeError, ValueError):
            record = {}
        if isinstance(record, dict) and record:
            meta["title"] = clean_title(str(record.get("title") or ""))  # such as LIII. <i>On lines and planes</i>
            meta["authors"] = [
                " ".join(f"{author.get('given', '')} {author.get('family', '')}".split())
                for author in record.get("author") or []
                if isinstance(author, dict)
            ]
            parts = ((record.get("issued") or {}).get("date-parts") or [[None]])[0]
            meta["year"] = str(parts[0]) if parts and parts[0] else ""
            meta["journal"] = " ".join(str(record.get("container-title") or "").split())
            meta["abstract"] = page_text(str(record.get("abstract") or ""))[1]
        return {key: value for key, value in meta.items() if value}

    def _doi(self, doi: str) -> tuple[dict[str, Any], dict[str, bytes]]:
        """Return the meta and the files of DOI `doi`: its record, and the page or PDF it leads to when public."""
        meta = {**self._record(doi), "source": f"doi:{doi}", "url": f"https://doi.org/{doi}"}
        files: dict[str, bytes] = {}
        wall = ""
        try:
            page = self.fetch(meta["url"], {"Accept": "text/html,application/pdf"})
            files = page_files(page, self.uses_docling)
            wall = wall_of(files["page.html"].decode("utf-8", errors="replace")) if "page.html" in files else ""
            if wall:
                files = {}  # a bot check, not the article: its record stays, as behind a paywall
            else:
                files, found = self._scholarly(files)
                meta["url"] = page.url
                meta.update({key: value for key, value in found.items() if value and not meta.get(key)})
        except KnowledgeError:
            pass  # behind a paywall or a login: the record stays, and the abstract when it has one
        if not files and not meta.get("title"):
            raise KnowledgeError(
                f"Nothing was found for DOI {doi}{f': its site answered with {wall}' if wall else ''}."
            )
        return meta, files

    def _doi_file(self, doi: str, filename: str, data: bytes, title: str) -> tuple[dict[str, Any], dict[str, bytes]]:
        """Return the meta of DOI `doi`, its id and record, with the files of `data`, its paper as a person has it,
        named `filename`: of a paper whose site keeps the base out, by a bot check, a login or a paywall.
        """
        meta, files = self._file(filename, data, title)
        record = {**self._record(doi), "source": f"doi:{doi}", "url": f"https://doi.org/{doi}"}
        if meta.get("title") and not record.get("title"):
            record["title"] = meta["title"]
        return record, files

    def _url(self, url: str, user: str = "") -> tuple[dict[str, Any], dict[str, bytes]]:
        """Return the meta and the files of the page or PDF at `url`: never a page that a site gives a program instead
        of the document, such as a bot check, CERN's sign-in or the form for an event's access key. What Indico
        protects comes through the runner of `user`, who adds it, with their Indico API token.
        """
        page = self.fetch(url, {})
        if signs_in(page):  # a protected page: never CERN's sign-in, nor the form for an event's access key
            if self.through_indico is None:
                raise KnowledgeError(
                    f"{url} asks for a CERN login or an access key, and the knowledge base keeps nothing of it."
                )
            page = self.through_indico(url, user)
            if signs_in(page):
                raise KnowledgeError(
                    f"Indico protects {url} from {user} too, and the knowledge base keeps nothing of it."
                )
        files = page_files(page, self.uses_docling)
        if not files:
            raise KnowledgeError(f"{url} is {page.type or 'of no media type'}, which the knowledge base cannot read.")
        wall = wall_of(files["page.html"].decode("utf-8", errors="replace")) if "page.html" in files else ""
        if wall:
            raise KnowledgeError(
                f"{url} answered with {wall}, not the document, and the base keeps nothing of it. Add the document by "
                "its arXiv id, DOI, INSPIRE or CDS record, or another copy of it, such as its PDF."
            )
        files, found = self._scholarly(files)
        item = ARCHIVE_LINK.match(page.url) or ARCHIVE_LINK.match(url)
        if item is not None and "page.html" in files:  # its page's title has the site's words around it
            found.update(self._archive(item.group(1)))
        meta: dict[str, Any] = {**found, "source": url, "url": page.url}
        if found.get("doi"):  # a journal's page: the same document as its DOI's
            meta.update(kind="doi", id=f"doi-{slug(found['doi'], 80)}-{short_hash(found['doi'])}")
            return meta, files
        named = DOI_REF.search(urlsplit(page.url).path) or DOI_REF.search(urlsplit(url).path)
        if "page.html" not in files and named is not None:  # a PDF whose address names its DOI, as journals' do
            doi = named.group(1).removesuffix(".pdf").rstrip(".)").lower()
            return {**self._record(doi), "source": url, "url": page.url}, files
        parts = urlsplit(url)
        kind = "web" if "page.html" in files else "pdf" if "paper.pdf" in files else "file"
        meta.update(kind=kind, id=f"{kind}-{slug((parts.hostname or '') + parts.path)}-{short_hash(url)}")
        if "page.html" in files:
            files = {**files, **self._images(files["page.html"], page.url)}
        return meta, files

    def _inspire(self, record: str) -> tuple[dict[str, Any], dict[str, bytes]]:
        """Return the meta and the files of INSPIRE record `record`, by INSPIRE's API, as its website shows a record
        with JavaScript alone: its arXiv paper, with its TeX, when it names one; else its DOI's document; else the
        record, with the PDF that INSPIRE keeps, or CDS's.
        """
        url = INSPIRE_API.format(query=quote(f"control_number:{record}"), fields=INSPIRE_FIELDS)
        try:
            hits = json.loads(self.fetch(url, {"Accept": "application/json"}).text())["hits"]["hits"]
        except (ValueError, KeyError, TypeError) as e:
            raise KnowledgeError(f"INSPIRE answered with no record {record}: {e}.") from e
        if not hits:
            raise KnowledgeError(f"INSPIRE has no record {record}.")
        found = inspire_record(hits[0].get("metadata") or {})
        link = f"https://inspirehep.net/literature/{record}"
        return self._paper_of(found, link, lambda: self._first_pdf(found["pdfs"]) or self._cds_pdf(found["cds"]))

    def _cds(self, record: str, user: str = "") -> tuple[dict[str, Any], dict[str, bytes]]:
        """Return the meta and the files of CDS record `record`, by CDS's OAI-PMH, as its website and its files are
        behind a bot check: its arXiv paper, with its TeX, when it names one; else its DOI's document; else the
        record, with its PDF from INSPIRE's copy, or from CDS through a runner's tunnel to CERN. A record that CDS
        restricts, which OAI-PMH does not know, such as an internal note of ATLAS, comes as `user` sees it, with its
        PDF, through their runner, signed in to CDS with their CERN login.
        """
        link = f"https://cds.cern.ch/record/{record}"
        try:
            found = self._cds_record(record)
        except KnowledgeError as e:
            if self.through_cds is None or not str(e).startswith("CDS has no record"):
                raise
            found = cds_record(self.through_cds(f"{link}/export/xm?ln=en", user).body)
            if not found["title"]:
                raise KnowledgeError(f"CDS has no record {record} that {user or 'its user'} may see.") from None
            return self._paper_of(found, link, lambda: self._restricted_pdf(found["pdfs"], user))
        return self._paper_of(found, link, lambda: self._inspire_pdf(found["report"]) or self._cds_pdf(record, found))

    def _restricted_pdf(self, urls: list[str], user: str) -> bytes | None:
        """Return the first PDF of `urls`, files of a record that CDS restricts, as `user` sees them, through their
        runner: None when none is a PDF they may read.
        """
        if self.through_cds is None:
            return None
        for url in urls:
            try:
                page = self.through_cds(url, user)
            except KnowledgeError:
                continue
            if page.body[:5] == b"%PDF-":
                return page.body
        return None

    def _cds_record(self, record: str) -> dict[str, Any]:
        """Return what CDS record `record` says of its work, see `cds_record`: a busy OAI-PMH, which answers HTTP 503
        to say "later", is asked CDS_TRIES times.
        """
        url = CDS_API.format(record=record)
        for tries in range(1, CDS_TRIES + 1):
            try:
                found = cds_record(self.fetch(url, {"Accept": "text/xml"}).body)
                break
            except KnowledgeError as e:
                if "HTTP 503" not in str(e) or tries == CDS_TRIES:
                    raise
                time.sleep(CDS_WAIT)
        if not found["title"]:
            raise KnowledgeError(f"CDS has no record {record}.")
        return found

    def _paper_of(
        self, record: dict[str, Any], link: str, pdf: Callable[[], bytes | None]
    ) -> tuple[dict[str, Any], dict[str, bytes]]:
        """Return the meta and the files of the work of `record`, of INSPIRE or CDS at `link`: its arXiv paper, with
        its TeX, when it names one; else its DOI's document, with what the record says besides; else the record, with
        the PDF that `pdf` brings, its title with its report number, such as ATLAS-CONF-2016-051.
        """
        paper = arxiv_id(record["arxiv"]) if record.get("arxiv") else None
        if paper is not None:
            return self._arxiv(*paper)
        if record.get("doi"):
            try:
                meta, files = self._doi(record["doi"])
            except KnowledgeError:
                pass  # nothing at its DOI: the record's own
            else:
                for key in ("title", "authors", "year", "abstract"):
                    if record.get(key) and not meta.get(key):
                        meta[key] = record[key]
                return meta, files
        body = pdf()
        files = {"paper.pdf": body} if body else {}
        if not files and not record.get("abstract"):
            raise KnowledgeError(f"{link} has neither a PDF nor an abstract that the base could fetch.")
        title, report = str(record["title"]), str(record.get("report") or "")
        kind = "pdf" if files else "web"
        parts = urlsplit(link)
        meta = {
            **{key: record[key] for key in ("authors", "year", "abstract") if record.get(key)},
            "title": f"{title} ({report})" if report and report not in title else title,
            "kind": kind, "id": f"{kind}-{slug((parts.hostname or '') + parts.path)}-{short_hash(link)}",
            "source": link, "url": link,
        }  # fmt: skip
        return meta, files

    def _first_pdf(self, urls: list[str]) -> bytes | None:
        """Return the first PDF that `urls` give, None when none does."""
        for url in urls:
            try:
                page = self.fetch(url, {"Accept": "application/pdf"})
            except KnowledgeError:
                continue
            if page.body[:5] == b"%PDF-":
                return page.body
        return None

    def _inspire_pdf(self, report: str) -> bytes | None:
        """Return the PDF that INSPIRE keeps of the work of report number `report`, such as a conference note of
        ATLAS or CMS: None when it keeps none, or does not answer.
        """
        if not report:
            return None
        url = INSPIRE_API.format(query=quote(f'r "{report}"'), fields="documents.url")
        try:
            hits = json.loads(self.fetch(url, {"Accept": "application/json"}).text())["hits"]["hits"]
            urls = [
                str(item["url"]) for item in (hits[0].get("metadata") or {}).get("documents") or [] if item.get("url")
            ]
        except (KnowledgeError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            return None
        return self._first_pdf(urls)

    def _cds_pdf(self, record: str, found: dict[str, Any] | None = None) -> bytes | None:
        """Return the PDF of CDS record `record`, whose record `found` names its files: fetched through a runner's
        tunnel to CERN, as CDS lets CERN's network in without its bot check. None without a tunnel, or a PDF.
        """
        if not record or self.through_cern is None:
            return None
        try:
            urls = (found or self._cds_record(record))["pdfs"]
        except KnowledgeError:
            return None
        for url in urls:
            try:
                page = self.through_cern(url)
            except KnowledgeError:
                continue
            if page.body[:5] == b"%PDF-":
                return page.body
        return None

    def _archive(self, item: str) -> dict[str, Any]:
        """Return the title, authors and year of item `item` of the Internet Archive, from its record, whose page's
        title has the site's words too: nothing when it does not answer.
        """
        try:
            found = json.loads(self.fetch(ARCHIVE_API.format(item=quote(item)), {"Accept": "application/json"}).text())
        except (KnowledgeError, ValueError):
            return {}
        result = found.get("result") if isinstance(found, dict) else None
        if not isinstance(result, dict):
            return {}

        def listed(value: Any) -> list[str]:
            return [str(item) for item in (value if isinstance(value, list) else [value]) if item]

        year = re.search(r"\b(1[5-9]\d\d|20\d\d)\b", str(result.get("date") or result.get("year") or ""))
        record = {
            "title": clean_title(next(iter(listed(result.get("title"))), "")),
            "authors": [person(name) for name in listed(result.get("creator"))],
            "year": year.group(1) if year else "",
        }
        return {key: value for key, value in record.items() if value}

    def _images(self, markup: bytes, base: str) -> dict[str, bytes]:
        """Return the images of web page `markup` at `base`, as files under figures/: those that are public, between
        IMAGE_BYTES and IMAGE_MAX, and at most PAGE_IMAGES, fetched within IMAGES_SECONDS in all.
        """
        found: dict[str, bytes] = {}
        deadline = time.monotonic() + IMAGES_SECONDS
        for address in page_images(markup.decode("utf-8", errors="replace"), base):
            if time.monotonic() > deadline:
                break
            try:
                image = self.fetch(address, {"Accept": "image/*"})
            except KnowledgeError:
                continue
            suffix = Path(urlsplit(image.url).path).suffix.lower()
            if not image.type.startswith("image/") or not IMAGE_BYTES <= len(image.body) <= IMAGE_MAX:
                continue
            if suffix not in RASTERS:
                suffix = "." + image.type.removeprefix("image/").split("+")[0].replace("jpeg", "jpg")
            found[f"figures/web-{len(found) + 1:02d}{suffix}"] = image.body
        return found

    def _scholarly(self, files: dict[str, bytes]) -> tuple[dict[str, bytes], dict[str, Any]]:
        """Return the files of a fetched page, with the PDF its scholarly tags name when it is public, for the whole
        text where the page shows the abstract alone; and what its tags say of the work.
        """
        if "page.html" not in files:
            return files, {}
        found = scholarly(page_info(files["page.html"].decode("utf-8", errors="replace"))[2])
        if found.get("pdf_url"):
            try:
                pdf = self.fetch(found["pdf_url"], {"Accept": "application/pdf"})
                if pdf.type == "application/pdf" or pdf.body[:5] == b"%PDF-":
                    files = {"paper.pdf": pdf.body}  # the paper is the document; its page gave its record
            except KnowledgeError:
                pass  # behind a paywall or a login: the page and its abstract stay
        return files, found

    def _file(self, filename: str, data: bytes, title: str) -> tuple[dict[str, Any], dict[str, bytes]]:
        """Return the meta and the files of file `filename` of a person: a PDF, a web page, TeX or text, or with
        Docling an office document, an OpenDocument, CSV or AsciiDoc file, or an image.
        """
        suffix = Path(filename).suffix.lower()
        if len(data) > MAX_BYTES:
            raise KnowledgeError(f"{filename} is larger than {MAX_BYTES // 1_000_000} MB.")
        page = Page(filename, "application/pdf" if data[:5] == b"%PDF-" else _type_of(suffix, data), data)
        files = page_files(page, self.uses_docling)
        if not files:
            others = ", nor a file Docling reads" if self.uses_docling else ""
            raise KnowledgeError(f"{filename} is not a PDF, a web page, TeX or text{others}.")
        meta = {"kind": "file", "id": f"file-{slug(Path(filename).stem)}-{short_hash(data)}", "source": filename}
        if title.strip():
            meta["title"] = " ".join(title.split())
        return meta, files

    def _store(
        self, meta: dict[str, Any], files: dict[str, bytes], who: str, forum: str, topics: list[str]
    ) -> dict[str, Any]:
        """Write document `meta` with `files` in its folder, keeping a summary and the topics it has, with `topics`
        besides, index it, and return it. A summary it keeps of another text than its new one, or of another PDF or
        image, is marked as of an earlier version (summary_old), for the librarian to write anew.
        """
        doc = str(meta["id"])
        if not ID.match(doc):
            raise KnowledgeError(f"{doc} is no name for a document.")
        # The files, their text and their images first, in a folder of this call: the slow part, without the lock.
        fresh = self.documents_dir / f".{doc}.new-{time.time_ns()}"
        try:
            _folder(fresh)
            for name, data in files.items():
                path = fresh / name
                _folder(path.parent)
                _write(path, data)
            title, readable, by = self._text_of(fresh, meta, files)
            images = extract_images(fresh)
            # The PDF or image of which the model writes the text later, pdftotext's or none until then: whether
            # the document has it already, for its summary.
            original = original_of(files)
            later = self.uses_docling and docling.by_model(original)
            had = self.documents_dir / doc / original
            same_file = later and had.is_file() and filecmp.cmp(had, fresh / original, shallow=False)
        except BaseException:
            shutil.rmtree(fresh, ignore_errors=True)
            raise
        with self._lock:
            folder = self.documents_dir / doc
            twin = self._twin(doc, str(meta.get("doi") or ""), meta.get("kind") == "arxiv")
            if twin is not None and meta.get("kind") != "arxiv":
                shutil.rmtree(fresh, ignore_errors=True)  # the paper is here already, with its TeX
                if topics:
                    self.tag(twin, topics, who, forum)
                return self.get(twin)
            old = self._meta(doc) or (self._meta(twin) if twin is not None else None)
            written = {"title": meta.get("title") or title, "authors": meta.get("authors")}  # its text's head
            if not meta.get("title"):
                # Added again, with a text that names none: the title it was given stays.
                given = str(old.get("title") or "") if old is not None and not old.get("untitled") else ""
                meta["title"] = title or given or Path(str(meta.get("source") or doc)).name
                if not title and not given:
                    meta["untitled"] = True  # named by its address, until its text names it, see keep_reading
            edited = [key for key in (old or {}).get("edited") or [] if key in EDITABLE]
            for key in edited:  # what a person or an agent corrected stays, whatever its source says now
                if old is not None and key in old:
                    meta[key] = old[key]
                else:
                    meta.pop(key, None)
            if edited:
                meta["edited"] = edited
                if "title" in edited:
                    meta.pop("untitled", None)
                readable = retitled(readable, written, meta)
            _write(fresh / "text.md", readable[:TEXT_CHARS])
            kept = folder if (folder / "summary.md").is_file() else self.documents_dir / str(twin)
            if old is not None and (kept / "summary.md").is_file() and "summary.md" not in files:
                shutil.copy2(kept / "summary.md", fresh / "summary.md")
                if later:
                    same = same_file
                else:
                    before = folder / "text.md"
                    same = before.is_file() and before.read_text(errors="replace") == readable[:TEXT_CHARS]
                if kept == folder and not same:  # of what it held before: the librarian summarizes it again
                    meta["summary_old"] = True
            now = time.time()
            carried = (
                "added_at",
                "added_by",
                "added_in",
                "user",
                "topics",
                "summarized_by",
                "summarized_at",
                "summary_old",
            )
            meta = {
                **{key: old[key] for key in carried if old is not None and key in old},
                **meta,
                "files": sorted(name for name in files if name not in ("text.md", "summary.md")),
                "images": images,
                **({"text_by": by} if by else {}),
            }
            meta.setdefault("added_at", now)
            meta.setdefault("added_by", who)
            meta.setdefault("added_in", forum)
            user = self._user_of(meta)
            if user:
                meta["user"] = user
            meta["updated_at"] = now
            merged = self.kept_topics([*(meta.get("topics") or []), *topics])
            if merged:
                meta["topics"] = merged
            _write(fresh / "meta.json", json.dumps(meta, indent=1, sort_keys=True))
            if folder.exists():
                gone = self.trash / f".replaced-{doc}-{time.time_ns()}"
                os.replace(folder, gone)
                shutil.rmtree(gone, ignore_errors=True)
            os.replace(fresh, folder)
            self._log("update" if old is not None and twin is None else "add", doc, who, forum)
            if twin is not None:  # its journal's document, which the arXiv paper with its TeX replaces
                os.replace(self.documents_dir / twin, self._trash_of(twin))
                self._log("remove", twin, who, forum, f"The same paper as {doc}, which has its TeX.")
                self._drop(twin)
            self._index(doc)
            if later:  # the model reads its PDF or image, in the background: its text is pdftotext's or none until then
                self._db.execute(
                    "INSERT OR REPLACE INTO reading (doc, queued, tries) VALUES (?, ?, 0)", (doc, time.time())
                )
            else:
                self._db.execute("DELETE FROM reading WHERE doc = ?", (doc,))  # such as one that has its TeX now
            self._index_changed()
            return self.get(doc)

    # Docling, of which the daemon has a runner use the model on the PDFs and images without a TeX source.

    def queue_unread(self) -> int:
        """Queue for Docling's model the PDFs and images without a TeX source or a text of their own of the
        documents from before it read them, which it has not tried, and return how many.
        """
        if not self.uses_docling:
            return 0
        with self._lock:
            docs = [
                str(row[0])
                for row in self._db.execute("SELECT id FROM documents WHERE id NOT IN (SELECT doc FROM reading)")
            ]
        found = []
        for doc in docs:  # without the lock: thousands of files
            meta = self._meta(doc)
            if meta is not None and not meta.get("text_by") and docling.by_model(original_of(meta.get("files") or [])):
                found.append(doc)
        with self._lock:
            now = time.time()
            for doc in found:
                self._db.execute("INSERT OR IGNORE INTO reading (doc, queued) VALUES (?, ?)", (doc, now))
        return len(found)

    def reread_pages(self) -> int:
        """Write anew in Markdown with Docling the text of the web pages from before it wrote them, and return how
        many it wrote: a page in which it finds no text, such as one that shows its text with JavaScript alone, keeps
        the text it has, for good.
        """
        if not self.uses_docling:
            return 0
        with self._lock:
            docs = [str(row[0]) for row in self._db.execute("SELECT id FROM documents")]
        written = 0
        for doc in docs:  # without the lock: thousands of files
            meta = self._meta(doc)
            if meta is None or meta.get("text_by") or original_of(meta.get("files") or []) != "page.html":
                continue
            markup = (self.documents_dir / doc / "page.html").read_text(errors="replace")
            try:
                body = docling.page_markdown(markup, MAIN_CHARS, _Reader.SKIP)
            except RuntimeError:
                body = ""
            with self._lock:
                if self._meta(doc) != meta:
                    continue  # added again meanwhile, with its text of now
                if body:
                    self._rewrite(doc, meta, document_text(meta, page_text(markup)[0], body))
                    written += 1
                else:
                    self._settle(doc, meta, "page")
        if written:
            self._index_changed()
        return written

    def original(self, doc: str) -> Path | None:
        """Return the file of document `doc` of which Docling writes its text, None when it has none."""
        meta = self._meta(doc)
        name = original_of(meta.get("files") or []) if meta is not None else ""
        return self.documents_dir / doc / name if name else None

    def unread(self, skip: Collection[str] = ()) -> tuple[str, float] | None:
        """Return the document whose PDF or image waits for Docling the longest, but those of `skip`, which are read
        now, with when it was queued; None when none waits.
        """
        marks = ", ".join("?" * len(skip))  # placeholders alone
        query = f"SELECT doc, queued FROM reading WHERE doc NOT IN ({marks}) ORDER BY queued LIMIT 1"  # noqa: S608
        with self._lock:
            row = self._db.execute(query, tuple(skip)).fetchone()
        return (str(row[0]), float(row[1])) if row is not None else None

    def waiting_to_read(self, docs: list[str]) -> list[str]:
        """Return those of documents `docs` whose PDF or image waits for Docling."""
        with self._lock:
            waiting = {str(row[0]) for row in self._db.execute("SELECT doc FROM reading")}
        return [doc for doc in docs if doc in waiting]

    def keep_reading(self, doc: str, queued: float, body: str) -> bool:
        """Keep `body`, Docling's text of the PDF or image of document `doc` queued at `queued`, as its text after
        its title, authors and abstract, and index it anew. Return whether it was kept: not for a document gone, or
        added again meanwhile, whose new file waits its turn.
        """
        with self._lock:
            row = self._db.execute("SELECT queued FROM reading WHERE doc = ?", (doc,)).fetchone()
            if row is None or float(row[0]) != queued:
                return False
            self._db.execute("DELETE FROM reading WHERE doc = ?", (doc,))
            meta = self._meta(doc)
            if meta is None:
                return False
            named = title_in(body) if meta.get("untitled") else ""
            if named:  # a document named by its address has the title its text starts with
                meta["title"] = named
                del meta["untitled"]
            self._rewrite(doc, meta, document_text({**meta, "title": ""} if meta.get("untitled") else meta, "", body))
            self._index_changed()
            self._log("read", doc, "docling", "", "Docling read it: its text has its tables and formulas now.")
            return True

    def _rewrite(self, doc: str, meta: dict[str, Any], text: str) -> None:
        """Keep `text`, Docling's, as the text of document `doc` of `meta`, and index it anew."""
        folder = self.documents_dir / doc
        _write(folder / "text.md", text[:TEXT_CHARS])
        meta["text_by"] = "docling"
        _write(folder / "meta.json", json.dumps(meta, indent=1, sort_keys=True))
        self._index(doc)

    def _settle(self, doc: str, meta: dict[str, Any], by: str) -> None:
        """Say in the meta of document `doc` that its text stays the one of `by`, for good: Docling did not write it."""
        folder = self.documents_dir / doc
        meta["text_by"] = by
        _write(folder / "meta.json", json.dumps(meta, indent=1, sort_keys=True))
        self._db.execute("UPDATE documents SET stamp = ? WHERE id = ?", (_stamp(folder), doc))

    def missed_reading(self, doc: str, queued: float, why: str) -> bool:
        """Count a try of Docling that could not read the PDF or image of document `doc`, queued at `queued`, for
        `why`: it tries again after the others that wait, and after READ_TRIES the document keeps pdftotext's text,
        or none, for good. Return whether it gave up.
        """
        with self._lock:
            row = self._db.execute("SELECT queued, tries FROM reading WHERE doc = ?", (doc,)).fetchone()
            if row is None or float(row[0]) != queued:
                return False
            if int(row[1]) + 1 < READ_TRIES:
                self._db.execute("UPDATE reading SET queued = ?, tries = tries + 1 WHERE doc = ?", (time.time(), doc))
                return False
            self._db.execute("DELETE FROM reading WHERE doc = ?", (doc,))
            meta = self._meta(doc)
            if meta is None:
                return True
            pdf = original_of(meta.get("files") or []) == "paper.pdf"
            self._settle(doc, meta, "pdftotext" if pdf else "none")  # not tried again, unless it is added again
            kept = "pdftotext's text" if pdf else "no text but its title and abstract"
            self._log("unread", doc, "docling", "", f"Docling could not read it, which keeps {kept}: {why}")
            return True

    def _twin(self, doc: str, doi: str, arxiv: bool) -> str | None:
        """Return the other document of the same paper as document `doc`, by DOI `doi`: of an arXiv paper, its
        journal's; of a journal's, the arXiv paper. Two arXiv papers are two papers, whatever their DOIs.
        """
        if not doi:
            return None
        other = "kind != 'arxiv'" if arxiv else "kind = 'arxiv'"
        row = self._db.execute(
            f"SELECT id FROM documents WHERE doi = ? AND id != ? AND {other}",  # noqa: S608  one of two fixed texts
            (doi.lower(), doc),
        ).fetchone()
        return str(row[0]) if row is not None else None

    def _text_of(self, folder: Path, meta: dict[str, Any], files: dict[str, bytes]) -> tuple[str, str, str]:
        """Return the title found in the files of a document in `folder`, its readable text after its title,
        authors and abstract, and "docling" when Docling wrote it in Markdown. The text is its TeX, or the text it
        was given; with Docling, of its web page or other document, such as a DOCX, at once, and of its PDF or
        image once the model has read it, pdftotext's or none until then; without Docling, of its PDF or web page.
        """
        title, by = "", ""
        original = original_of(files)
        if "text.md" in files:
            body = files["text.md"].decode("utf-8", errors="replace")
        elif tex_of(files):
            body = source_text(folder / "source")
        else:
            body = pdf_text(folder / "paper.pdf") if "paper.pdf" in files else ""
            if "paper.pdf" in files and "page.html" not in files and not meta.get("title"):
                title = pdf_title(folder / "paper.pdf")  # what it names itself, not the last part of its address
            if "page.html" in files:
                markup = files["page.html"].decode("utf-8", errors="replace")
                named, page, tags = page_info(markup)
                title = clean_title(named, site_of(tags)) if named else ""
                if not body.strip():  # no PDF, or one without text, such as a scan: the page's
                    try:
                        written = docling.page_markdown(markup, MAIN_CHARS, _Reader.SKIP) if self.uses_docling else ""
                    except RuntimeError:
                        written = ""  # the page's text of its own
                    body, by = (written, "docling") if written else (page, "")
            elif self.uses_docling and original.startswith("document.") and not docling.by_model(original):
                try:
                    body, by = docling.document_markdown(folder / original), "docling"
                except RuntimeError as e:
                    raise KnowledgeError(f"{meta.get('source') or original}: {e}") from e
        return title, document_text(meta, title, body), by

    def summarize(
        self, doc: str, summary: str, conclusions: str, who: str, forum: str = "", topics: list[str] | None = None
    ) -> dict[str, Any]:
        """Keep the summary and the conclusions that `who` wrote of document `doc`, and file it under `topics` too,
        besides those it has: TOPICS in all at most.
        """
        summary, conclusions = own_words(summary), own_words(conclusions, conclusions=True)
        if not summary or not conclusions:
            raise KnowledgeError("Give both a summary and the conclusions.")
        with self._lock:
            folder = self._folder_of(doc)
            meta = self._meta(doc) or {}
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime())
            where = f" in {forum}" if forum else ""
            text = f"# Summary\n\n{summary}\n\n## Conclusions\n\n{conclusions}\n\n_By {who}{where}, {stamp}._\n"
            _write(folder / "summary.md", text)
            meta["topics"] = self.kept_topics([*(meta.get("topics") or []), *(topics or [])])
            meta["summarized_by"] = who
            meta.pop("summary_old", None)
            meta["summarized_at"] = time.time()
            _write(folder / "meta.json", json.dumps(meta, indent=1, sort_keys=True))
            self._log("summarize", doc, who, forum)
            self._index(doc)
            self._index_changed()
            return self.get(doc)

    def tag(
        self,
        doc: str,
        topics: list[str],
        who: str,
        forum: str = "",
        replace: bool = False,
        drop: list[str] | None = None,
    ) -> list[str]:
        """File document `doc` under `topics` too, besides those it has, or under those alone if `replace`, and under
        none of `drop`; return its topics. A merge of one topic into another changes nothing else of a list that
        another writer may have changed since it was read. Its passages stay as they are, and so do their vectors.
        """
        gone = {topic_name(str(topic)) for topic in drop or []}
        with self._lock:
            folder = self._folder_of(doc)
            meta = self._meta(doc) or {}
            given = [*([] if replace else meta.get("topics") or []), *topics]
            merged = self.kept_topics([topic for topic in given if topic_name(str(topic)) not in gone])
            if merged != meta.get("topics", []):
                meta["topics"] = merged
                _write(folder / "meta.json", json.dumps(meta, indent=1, sort_keys=True))
                self._db.execute(
                    "UPDATE documents SET topics = ?, stamp = ? WHERE id = ?", (json.dumps(merged), _stamp(folder), doc)
                )
                self.version += 1
                self._log("topics", doc, who, forum, ", ".join(merged))
            return merged

    def edit(self, doc: str, changes: dict[str, Any], reason: str, who: str, forum: str = "") -> dict[str, Any]:
        """Set the title, the authors, the year or the date of document `doc` to those of `changes`, for `reason`,
        such as a title its source gave wrong, and return it. A date sets its year too, and a year of another date
        drops that date. They stay when it is fetched again; the head of its text says them too, and it is indexed
        anew, as its passages are embedded with its title. The log keeps what they were.
        """
        if not reason.strip():
            raise KnowledgeError("Say why, such as where the right title comes from.")
        unknown = sorted(set(changes) - set(EDITABLE))
        if unknown or not changes:
            raise KnowledgeError(f"Give the {', '.join(EDITABLE)} to set: no {', '.join(unknown) or 'change'}.")
        new: dict[str, Any] = {}
        if "title" in changes:
            new["title"] = " ".join(str(changes["title"] or "").split())
            if not new["title"]:
                raise KnowledgeError("A document has a title.")
        if "authors" in changes:
            authors = changes["authors"]
            if not isinstance(authors, list):
                raise KnowledgeError("Give the authors as a list of names, each as First Last.")
            new["authors"] = [" ".join(str(name).split()) for name in authors if str(name).strip()]
        if "year" in changes:
            new["year"] = str(changes["year"] or "").strip()
            if new["year"] and not re.fullmatch(r"1\d{3}|20\d\d", new["year"]):
                raise KnowledgeError(f"A year is four digits, such as 2012: not {new['year']}.")
        if "date" in changes:
            new["date"] = check_date(str(changes["date"] or ""))
            new["year"] = new["date"][:4]  # its year follows its date: none without one
        with self._lock:
            folder = self._folder_of(doc)
            meta = self._meta(doc) or {}
            if "year" in new and "date" not in new and str(meta.get("date") or "")[:4] != new["year"]:
                new["date"] = ""  # a day of another year, or of none, is no longer its day
            done = {key: [meta.get(key) or None, value or None] for key, value in new.items()}
            done = {key: values for key, values in done.items() if values[0] != values[1]}
            if not done:
                return self.get(doc)
            edited = {**meta, **{key: value for key, value in new.items() if value}}
            for key in (key for key, value in new.items() if not value):
                edited.pop(key, None)  # no authors, or no date, said
            edited["edited"] = sorted({*(meta.get("edited") or []), *done})
            if "title" in done:
                edited.pop("untitled", None)
            text = folder / "text.md"
            if text.is_file():
                _write(text, retitled(text.read_text(errors="replace"), meta, edited))
            _write(folder / "meta.json", json.dumps(edited, indent=1, sort_keys=True))
            self._log("edit", doc, who, forum, reason.strip(), done)
            self._index(doc)
            self._index_changed()
            return self.get(doc)

    def remove(self, doc: str, reason: str, who: str, forum: str = "") -> str:
        """Move document `doc` to the trash, for `reason`, and return where it went."""
        if not reason.strip():
            raise KnowledgeError("Say why the document goes.")
        with self._lock:
            folder = self._folder_of(doc)
            gone = self._trash_of(doc)
            os.replace(folder, gone)
            self._log("remove", doc, who, forum, reason.strip())
            self._drop(doc)
            self._index_changed()
            return f"{doc} went to {gone.relative_to(self.folder)}, where it can be taken back by hand."

    def user_of(self, doc: str) -> str:
        """Return the user who added document `doc`, as `_user_of` tells; a KnowledgeError when the base has none."""
        self._folder_of(doc)
        return self._user_of(self._meta(doc) or {})

    def _trash_of(self, doc: str) -> Path:
        """Return a new place in the trash for document `doc`, named by when it went: one of its own, should the same
        document go twice within a second.
        """
        gone = self.trash / f"{doc}-{time.strftime('%Y%m%d-%H%M%S')}"
        return self.trash / f"{gone.name}-{time.time_ns()}" if gone.exists() else gone

    def _folder_of(self, doc: str) -> Path:
        """Return the folder of document `doc`, which must be there, added by the knowledge base."""
        if not ID.match(doc) or not added_here(doc, self._meta(doc)):
            raise KnowledgeError(f"The knowledge base has no document {doc}.")
        return self.documents_dir / doc

    def _text_path(self, doc: str) -> str:
        """Return the path of the whole text of document `doc`, its text.md, which a client that reads files reads
        there at once; "" when it has none yet.
        """
        path = self.documents_dir / doc / "text.md"
        return str(path) if path.is_file() else ""

    def _meta(self, doc: str) -> dict[str, Any] | None:
        """Return the meta of document `doc`, or None when there is none."""
        path = self.documents_dir / doc / "meta.json"
        try:
            found = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        return found if isinstance(found, dict) else None

    def _user_of(self, meta: dict[str, Any]) -> str:
        """Return the user who added a document, by its meta: the one it names; else, of a document an agent or an
        Admin added, the owner of their subforum; else whoever added it, a user; "" when nobody can tell.
        """
        if meta.get("user"):
            return str(meta["user"])
        forum = str(meta.get("added_in") or "")
        if not forum:
            return str(meta.get("added_by") or "")
        return str(self.owner_of(forum) or "") if self.owner_of is not None else ""

    def fill_users(self) -> int:
        """Name the user who added each document that does not say, from before the users were kept, in its meta
        and in the index, and return how many were named. Its passages stay as they are, and so do their vectors.
        """
        named = 0
        with self._lock:
            docs = [str(row[0]) for row in self._db.execute("SELECT id FROM documents WHERE user = ''")]
        for doc in docs:
            with self._lock:
                meta = self._meta(doc)
                user = self._user_of(meta) if meta is not None else ""
                if meta is None or not user:
                    continue
                folder = self.documents_dir / doc
                meta["user"] = user
                _write(folder / "meta.json", json.dumps(meta, indent=1, sort_keys=True))
                self._db.execute("UPDATE documents SET user = ?, stamp = ? WHERE id = ?", (user, _stamp(folder), doc))
                named += 1
        if named:
            with self._lock:
                self.version += 1
        return named

    def _log(
        self, action: str, doc: str, who: str, forum: str, reason: str = "", changes: dict[str, Any] | None = None
    ) -> None:
        """Add a line to the log of the knowledge base: who did what, when, from which subforum, and why; of an edit,
        what it changed, each as it was and as it is.
        """
        line: dict[str, Any] = {"time": time.time(), "action": action, "document": doc, "by": who, "in": forum}
        if reason:
            line["reason"] = reason
        if changes:
            line["changes"] = changes
        path = self.folder / "log.jsonl"
        with path.open("a") as log:
            log.write(json.dumps(line) + "\n")
        path.chmod(0o644)

    # Reading.

    def get(self, doc: str) -> dict[str, Any]:
        """Return document `doc`: its meta, summary, files and what it connects to."""
        folder = self._folder_of(doc)
        meta = self._meta(doc) or {}
        summary = (folder / "summary.md").read_text() if (folder / "summary.md").is_file() else ""
        files = []
        for path in sorted(folder.rglob("*")):
            name = str(path.relative_to(folder))
            if path.is_file() and not path.name.startswith(".") and not _is_image(name):
                files.append({"path": name, "bytes": path.stat().st_size})
        images = images_of(folder)
        kept = self._as_it_came(folder, meta)
        return {
            **meta, "summary": summary, "folder": str(folder), "files": files, "images": images,
            "links": self.links(doc), "download": kept[1] if kept is not None else "",
        }  # fmt: skip

    def download(self, doc: str) -> tuple[Path, str]:
        """Return the file of document `doc` as it came, for a person to keep, and the name to save it under."""
        meta = self._meta(doc) or {}
        kept = self._as_it_came(self._folder_of(doc), meta)
        if kept is None:
            raise KnowledgeError(f"{doc} keeps no file as it came, such as an arXiv paper, kept as its TeX source.")
        return kept

    def _as_it_came(self, folder: Path, meta: dict[str, Any]) -> tuple[Path, str] | None:
        """Return the file of the document of `folder` and `meta` as it came, and the name to save it under: its PDF,
        its other document, such as a DOCX, or its web page, or the text of a note added as text; None for none.
        """
        names = set(meta.get("files") or [])
        others = sorted(name for name in names if name.startswith("document."))
        file = next((name for name in ["paper.pdf", *others, "page.html"] if name in names), "")
        if not file and meta.get("kind") == "file":
            file = "text.md"  # a note added as text: its text is it
        if not file or not (folder / file).is_file():
            return None
        return folder / file, download_name(meta, file)

    def raw(self, doc: str, path: str) -> tuple[bytes, str]:
        """Return image `path` of document `doc`, a figure or a page, and its media type: for a browser."""
        folder = self._folder_of(doc)
        target = (folder / path).resolve()
        if not target.is_relative_to(folder.resolve()) or not target.is_file() or not _is_image(path):
            raise KnowledgeError(f"{doc} has no image {path}.")
        kinds = {".svg": "image/svg+xml", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
        return target.read_bytes(), kinds.get(target.suffix.lower(), f"image/{target.suffix.lower().lstrip('.')}")

    def read(self, doc: str, path: str = "", offset: int = 0) -> str:
        """Return file `path` of document `doc` from character `offset` on, READ_CHARS of it: by default its
        summary, or its text when it has none.
        """
        if not path:
            path = "summary.md" if (self._folder_of(doc) / "summary.md").is_file() else "text.md"
        text = self._text_file(doc, path).read_text(errors="replace")
        if offset > 0 and offset >= len(text):
            raise KnowledgeError(f"{path} has {len(text)} characters: offset {offset} is past its end.")
        piece = text[max(0, offset) : max(0, offset) + READ_CHARS]
        rest = len(text) - max(0, offset) - len(piece)
        more = f"\n\n[{rest} more characters: read on with offset {max(0, offset) + len(piece)}]" if rest > 0 else ""
        return piece + more

    def _text_file(self, doc: str, path: str) -> Path:
        """Return text file `path` of document `doc`, raising for one outside its folder, missing, or no text."""
        folder = self._folder_of(doc)
        target = (folder / path).resolve()
        if not target.is_relative_to(folder.resolve()) or not target.is_file():
            raise KnowledgeError(f"{doc} has no file {path}: knowledge_read without a file lists them.")
        if target.suffix.lower() == ".pdf":
            raise KnowledgeError(f"{path} is a PDF: read text.md, its text.")
        if target.suffix.lower() in FIGURES + docling.IMAGES:
            raise KnowledgeError(f"{path} is an image: a Claude agent reads it with Read, in the document's folder.")
        if target.name.startswith("document."):
            raise KnowledgeError(f"{path} is the document as it came: read text.md, its text.")
        return target

    def find_in(self, doc: str, path: str, query: str, k: int = FIND) -> list[dict[str, Any]]:
        """Return the `k` lines of text file `path` of document `doc` with the most of the words of `query`, in any
        case, the best first, then in the file's order: each with the lines around it, where they start in the file,
        to read on from there, and its line's number as its section.
        """
        target = self._text_file(doc, path)
        words = set(query.lower().split())
        if not words:
            raise KnowledgeError("Say what to find in it: words.")
        lines = target.read_text(errors="replace").split("\n")
        starts = []
        at = 0
        for line in lines:
            starts.append(at)
            at += len(line) + 1
        matching = []
        for number, line in enumerate(lines):
            lower = line.lower()
            count = 0
            for word in words:
                if word in lower:
                    count += 1
            if count:
                matching.append((-count, number))
        found = []
        for count, number in sorted(matching)[: max(1, k)]:
            first = max(0, number - AROUND_LINES)
            text = "\n".join(lines[first : number + AROUND_LINES + 1])
            found.append(
                {
                    "section": f"line {number + 1}", "snippet": " ".join(lines[number].split())[:320], "text": text,
                    "offset": starts[first], "score": round(-count / len(words), 4), "path": str(target),
                }
            )  # fmt: skip
        return found

    def documents(
        self, sort: str = "added", order: str = "", topic: str = "", page: int = 1, per: int = 0
    ) -> dict[str, Any]:
        """Return page `page` of the documents, `per` on a page or every one if 0, what lists show of each: sorted by
        `sort`, a key of SORTS, in `order`, asc or desc, by default the newest first and titles and kinds A to Z; of
        topic `topic` alone if given. With them, how many there are, and on how many pages.
        """
        if sort not in SORTS:
            raise KnowledgeError(f"Sort by {', '.join(SORTS)}.")
        order = order or SORTS[sort][1]
        if order not in ("asc", "desc"):
            raise KnowledgeError("The order is asc or desc.")
        where, args = ("WHERE EXISTS (SELECT 1 FROM json_each(topics) WHERE value = ?)", [topic]) if topic else ("", [])
        with self._lock:
            total = self._db.execute(f"SELECT COUNT(*) FROM documents {where}", args).fetchone()[0]  # noqa: S608  fixed texts
            pages = max(1, -(-total // per)) if per > 0 else 1
            page = min(max(1, page), pages)
            limit, offset = (per, (page - 1) * per) if per > 0 else (-1, 0)
            rows = self._db.execute(
                "SELECT id, kind, title, authors, year, date, url, doi, added, added_by, user, line, summarized, topics"  # noqa: S608  fixed texts
                f" FROM documents {where} ORDER BY {SORTS[sort][0].format(order.upper())} LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
        documents = [
            {
                **dict(row),
                "topics": json.loads(row["topics"]),
                "summarized": bool(row["summarized"]),
                "summary_old": row["summarized"] == OLD_SUMMARY,
            }
            for row in rows
        ]
        return {
            "documents": documents, "total": total, "page": page, "pages": pages, "per": per, "sort": sort,
            "order": order, "topic": topic,
        }  # fmt: skip

    def topics(self) -> list[dict[str, Any]]:
        """Return the topics of the documents, the most used first, with how many documents each has."""
        with self._lock:
            rows = self._db.execute(
                "SELECT t.value AS topic, COUNT(*) AS documents FROM documents d, json_each(d.topics) t"
                " GROUP BY t.value ORDER BY documents DESC, topic"
            ).fetchall()
        return [dict(row) for row in rows]

    def aliases(self) -> dict[str, str]:
        """Return the topics merged into others, each old name with the topic it was merged into."""
        with self._lock:
            return dict(self._aliases)

    def kept_topics(self, topics: Any) -> list[str]:
        """Return `topics` as `clean_topics` makes them, each topic merged into another as the one it was merged into."""
        names = []
        for topic in topics if isinstance(topics, list) else []:
            name = topic_name(str(topic))
            names.append(self._aliases.get(name, name))
        return clean_topics(names)

    def merge_topic(self, old: str, kept: str, who: str, forum: str, reason: str) -> dict[str, Any]:
        """Merge topic `old` into topic `kept`, for `reason`: file every document of `old` under `kept` instead, and
        from now on every write of `old` too, so that no list read before brings it back. Return the two names, the
        documents moved, and those of them left with fewer than FEWEST_TOPICS topics.
        """
        if not reason.strip():
            raise KnowledgeError("Say why the two topics are one.")
        old, kept = topic_name(old), topic_name(kept)
        if not old or not kept:
            raise KnowledgeError("Name the topic to merge and the topic it goes into.")
        with self._lock:
            if old in self._aliases:
                raise KnowledgeError(f"{old} was merged into {self._aliases[old]} already.")
            kept = self._aliases.get(kept, kept)
            if old == kept:
                raise KnowledgeError(f"{old} and {kept} are one topic already.")
            moved = self._of_topic(old)
            if not moved:
                raise KnowledgeError(f"No document has topic {old}: knowledge_topics lists them.")
            short = []
            for doc in moved:
                if len(self.tag(doc, [kept], who, forum, drop=[old])) < FEWEST_TOPICS:
                    short.append(doc)
            for name, target in self._aliases.items():
                if target == old:
                    self._aliases[name] = kept  # merged into it before: now into the topic it went into
            self._aliases[old] = kept
            _write(self.folder / ALIASES, json.dumps(self._aliases, indent=1, sort_keys=True))
            self._log("merge", "", who, forum, reason, {"topic": [old, kept]})
            self.version += 1
        return {"old": old, "kept": kept, "moved": moved, "short": short}

    # The index: kept from the folder, which it follows.

    def sync(self) -> int:
        """Index the documents of the folder that the index lacks or that changed, drop those that are gone, and
        return how many changed: the folder is the truth, its documents edited by hand or not. One that the knowledge
        base did not add, written in its folder by hand, such as a summary an agent wrote, goes to the trash.
        """
        with self._lock:
            known = {row["id"]: row["stamp"] for row in self._db.execute("SELECT id, stamp FROM documents")}
        # The walk reads every folder, minutes on ceph when its cache is cold: outside the lock, which every search
        # and read waits for. What it finds is looked at again under the lock, as an addition may change it meanwhile.
        here, hand, stale = set(), [], []
        for folder in sorted(self.documents_dir.iterdir()):
            if folder.name.startswith(".") or not (folder / "meta.json").is_file():
                continue
            if not added_here(folder.name, self._meta(folder.name)):
                hand.append(folder.name)
            else:
                here.add(folder.name)
                if known.get(folder.name) != _stamp(folder):
                    stale.append(folder.name)
        changed = 0
        with self._lock:
            indexed = {row["id"]: row["stamp"] for row in self._db.execute("SELECT id, stamp FROM documents")}
            for doc in hand:
                folder = self.documents_dir / doc
                if (folder / "meta.json").is_file() and not added_here(doc, self._meta(doc)):
                    os.replace(folder, self._trash_of(doc))
                    self._log("remove", doc, "knowledge base", "", HAND_WRITTEN)
            for doc in stale:
                folder = self.documents_dir / doc
                if (folder / "meta.json").is_file() and indexed.get(doc) != _stamp(folder):
                    self._index(doc)
                    changed += 1
            for doc in set(known) - here:  # gone, unless added again meanwhile
                if doc in indexed and not added_here(doc, self._meta(doc)):
                    self._drop(doc)
                    changed += 1
            if changed:
                self._index_changed()
        return changed

    def _index(self, doc: str, ids: list[int] | None = None) -> None:
        """Index document `doc` anew from its folder: its passages, its head, its authors, what it cites and its
        topics; `ids`, its passages in the index now, when known. A passage that the model reads the same as before
        keeps its vector; the others embed again, and its authors never.
        """
        folder = self.documents_dir / doc
        meta = self._meta(doc) or {}
        text = (folder / "text.md").read_text(errors="replace") if (folder / "text.md").is_file() else ""
        summary = (folder / "summary.md").read_text(errors="replace") if (folder / "summary.md").is_file() else ""
        title = str(meta.get("title") or doc)
        authors = ", ".join(meta.get("authors") or [])
        line = _first_sentence(_strip_heading(summary) or str(meta.get("abstract") or "") or _strip_heading(text))
        topics = clean_topics(meta.get("topics") or [])
        head = head_of(doc, meta, summary, text)
        names = names_of(meta)
        tex = any(str(name).startswith("source/") for name in meta.get("files") or [])
        user = self._user_of(meta)
        with self._lock:
            ids = self._chunks_of(doc) if ids is None else ids
            kept = self._vectors_of(ids, doc)  # by what the model read of each passage
            self._drop(doc, keep_document=True, ids=ids)
            db = self._db
            db.execute("BEGIN")
            reused: bytes | None = None  # the vector its head kept, if it did
            try:
                head_id = db.execute(
                    "INSERT INTO chunks (doc, part, section, text) VALUES (?, 'head', ?, ?)", (doc, title, head)
                ).lastrowid
                if names:  # found by its words alone: never embedded
                    db.execute(
                        "INSERT INTO chunks (doc, part, section, text) VALUES (?, 'authors', 'Authors', ?)",
                        (doc, names),
                    )
                rows = [("summary", "Summary", piece) for _, piece in passages(summary, False)]
                rows += [("text", section, piece) for section, piece in passages(without_names(text, meta), tex)]
                made = [(head_id, "head", title, head)]
                for part, section, piece in rows:
                    chunk = db.execute(
                        "INSERT INTO chunks (doc, part, section, text) VALUES (?, ?, ?, ?)", (doc, part, section, piece)
                    ).lastrowid
                    made.append((chunk, part, section, piece))
                for chunk, part, section, piece in made:
                    vector = kept.get(embedded_text(part, section, piece, title))
                    if vector is None:
                        db.execute("INSERT OR IGNORE INTO pending (chunk) VALUES (?)", (chunk,))
                        continue
                    db.execute("INSERT INTO vec_chunks (rowid, embedding) VALUES (?, ?)", (chunk, vector))
                    if part == "head":
                        db.execute("INSERT INTO vec_heads (rowid, embedding) VALUES (?, ?)", (chunk, vector))
                        reused = vector
                cited = refs_of(text) | _source_refs(folder)
                named = refs_of(summary)
                for ref in cited - {f"doc:{doc}"}:
                    db.execute("INSERT OR IGNORE INTO refs (doc, ref, kind) VALUES (?, ?, 'cites')", (doc, ref))
                for ref in named - {f"doc:{doc}"}:
                    db.execute("INSERT OR IGNORE INTO refs (doc, ref, kind) VALUES (?, ?, 'links')", (doc, ref))
                db.execute(
                    "INSERT OR REPLACE INTO documents (id, kind, title, authors, year, date, source, url, doi, added,"
                    " added_by, line, summarized, topics, head, stamp, user)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        doc, str(meta.get("kind") or ""), title, authors, str(meta.get("year") or ""),
                        str(meta.get("date") or ""),
                        str(meta.get("source") or ""), str(meta.get("url") or ""), str(meta.get("doi") or "").lower(),
                        float(meta.get("added_at") or time.time()), str(meta.get("added_by") or ""), line,
                        OLD_SUMMARY if summary and meta.get("summary_old") else int(bool(summary)), json.dumps(topics),
                        head_id, _stamp(folder), user,
                    ),
                )  # fmt: skip
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            if reused is not None:  # the documents close in meaning, which the drop forgot, by the head it kept
                self._near(doc, reused)
            self.version += 1

    def _head(self, doc: str, meta: dict[str, Any]) -> str:
        """Return the head of document `doc` of `meta`, by the rule of now, from its folder."""
        folder = self.documents_dir / doc
        summary = (folder / "summary.md").read_text(errors="replace") if (folder / "summary.md").is_file() else ""
        text = ""
        if not meta.get("abstract") and not summary.strip() and (folder / "text.md").is_file():
            text = (folder / "text.md").read_text(errors="replace")[: HEAD_CHARS * 4]  # its beginning is all it takes
        return head_of(doc, meta, summary, text)

    def _chunks_of(self, doc: str) -> list[int]:
        """Return the passages of document `doc` in the index, under the lock: a look over every passage."""
        return [row[0] for row in self._db.execute("SELECT rowid FROM chunks WHERE doc = ?", (doc,))]

    def _vectors_of(self, ids: list[int], doc: str) -> dict[str, bytes]:
        """Return the vectors that passages `ids` of document `doc` have now, by what the model read of each, under
        the lock: none while the index has no vectors.
        """
        if not ids or not self._has_vectors():
            return {}
        row = self._db.execute("SELECT title FROM documents WHERE id = ?", (doc,)).fetchone()
        title = str(row[0]) if row is not None else ""
        found = {}
        marks = ",".join("?" * len(ids))
        vectors = dict(self._db.execute(f"SELECT rowid, embedding FROM vec_chunks WHERE rowid IN ({marks})", ids))  # noqa: S608  marks only
        for chunk, part, section, text in self._db.execute(
            f"SELECT rowid, part, section, text FROM chunks WHERE rowid IN ({marks})",  # noqa: S608  marks only
            ids,
        ):
            if chunk in vectors and part != "authors":
                found[embedded_text(part, section, text, title)] = bytes(vectors[chunk])
        return found

    def refresh_embedded(self) -> int:
        """Index anew, once, the documents whose embedded text the rule of now changes, see EMBED_RULE: those with
        authors, whose texts began with them, and those whose head changes. Return how many. Their passages that read
        the same keep their vectors, so their heads, and the passages that held their names, embed again alone; the
        documents close in meaning are found again once every head has its vector, see `renear`.
        """
        with self._lock:
            found = self._db.execute("SELECT value FROM meta WHERE key = 'head_rule'").fetchone()
            if found is not None and found[0] == EMBED_RULE:
                return 0
            rows = self._db.execute(
                "SELECT d.id, d.authors, c.text FROM documents d JOIN chunks c ON c.rowid = d.head"
            ).fetchall()
        stale = []
        for doc, authors, head in rows:  # the files, outside the lock: the base works on meanwhile
            meta = self._meta(str(doc))
            if meta is not None and (authors or self._head(str(doc), meta) != head):
                stale.append(str(doc))
        chunks: dict[str, list[int]] = {}
        if stale:
            with self._lock:
                for chunk, doc in self._db.execute("SELECT rowid, doc FROM chunks"):  # one look over every passage
                    chunks.setdefault(str(doc), []).append(int(chunk))
        done = 0
        for doc in stale:
            self._index(doc, chunks.get(doc, []))
            done += 1
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('head_rule', ?)", (EMBED_RULE,))
            if done:
                self._db.execute("DELETE FROM meta WHERE key = 'neighbours'")
        return done

    def _drop(self, doc: str, keep_document: bool = False, ids: list[int] | None = None) -> None:
        """Drop document `doc` from the index: its passages, `ids` when known, and their vectors, what it cites, and
        itself.
        """
        with self._lock:
            ids = self._chunks_of(doc) if ids is None else ids
            vectors = self._has_vectors()
            for chunk in ids:
                self._db.execute("DELETE FROM pending WHERE chunk = ?", (chunk,))
                if vectors:
                    self._db.execute("DELETE FROM vec_chunks WHERE rowid = ?", (chunk,))
                    self._db.execute("DELETE FROM vec_heads WHERE rowid = ?", (chunk,))
            for start in range(0, len(ids), 500):  # by their ids: no look over every passage
                batch = ids[start : start + 500]
                self._db.execute(f"DELETE FROM chunks WHERE rowid IN ({','.join('?' * len(batch))})", batch)  # noqa: S608  marks only
            self._db.execute("DELETE FROM refs WHERE doc = ?", (doc,))
            self._db.execute("DELETE FROM similar WHERE a = ? OR b = ?", (doc, doc))
            if not keep_document:
                self._db.execute("DELETE FROM documents WHERE id = ?", (doc,))
                self._db.execute("DELETE FROM reading WHERE doc = ?", (doc,))
                self._db.execute("DELETE FROM places WHERE doc = ?", (doc,))
            self.version += 1

    def _index_changed(self) -> None:
        """Have INDEX.md written anew, INDEX_WAIT seconds from now, out of the lock: of the documents as they are then,
        once for all the changes that came meanwhile.
        """
        with self._lock:
            self._index_stale = True
            if self._index_writer is None or not self._index_writer.is_alive():
                self._index_writer = threading.Thread(target=self._index_loop, name="INDEX.md", daemon=True)
                self._index_writer.start()

    def _index_loop(self) -> None:
        while not self._closed.wait(INDEX_WAIT):
            with self._lock:  # a change made now starts a writer of its own once this one ends
                if not self._index_stale:
                    self._index_writer = None
                    return
            self.flush_index()

    def flush_index(self) -> bool:
        """Write INDEX.md now, if it lags the index, and return whether it did: its lines are read under the lock,
        and the file, on a shared disk that may be slow, is written out of it.
        """
        with self._index_file_lock:
            with self._lock:
                if not self._index_stale:
                    return False
                self._index_stale = False
                text = self._index_text()
            _write(self.folder / "INDEX.md", text)
            return True

    def _index_text(self) -> str:
        """Return INDEX.md, a line per document, for people who browse or grep the folder."""
        lines = [
            "# The knowledge base of the F9 AI",
            "",
            "One line per document, the latest added first: its folder, date, kind, title and first line. The daemon",
            "writes this file; `f9-ai knowledge search` and the website's Knowledge base find by meaning too.",
            "",
        ]
        for row in self.documents()["documents"]:
            year = f" {row['date'] or row['year']}" if row["date"] or row["year"] else ""
            line = f" — {row['line']}" if row["line"] else ""
            lines.append(f"- [{row['id']}](documents/{row['id']}/){year} ({row['kind']}) {row['title']}{line}")
        return "\n".join(lines) + "\n"

    # Vectors, which the daemon's embedder makes through a runner, as for the board.

    def _has_vectors(self) -> bool:
        if not self.vectors:
            return False
        row = self._db.execute("SELECT 1 FROM sqlite_master WHERE name = 'vec_chunks'").fetchone()
        return row is not None

    def unembedded(self, limit: int) -> list[tuple[int, str]]:
        """Return up to `limit` passages without a vector yet, as (id, text to embed), heads first."""
        if not self.vectors:
            return []
        with self._lock:
            rows = self._db.execute(
                "SELECT c.rowid AS id, c.part, c.section, c.text, d.title FROM pending p JOIN chunks c ON c.rowid = "
                "p.chunk LEFT JOIN documents d ON d.id = c.doc ORDER BY c.part != 'head', p.chunk LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            (int(row["id"]), embedded_text(row["part"], row["section"], row["text"], row["title"] or ""))
            for row in rows
        ]

    def store_vectors(self, rows: list[tuple[int, bytes]], model: str) -> None:
        """Keep the vectors of passages, given as (id, float32 bytes), that embedding model `model` made: those of
        another model, or of another size, go first, and every passage is embedded anew. STORE_ROWS at a time, each
        in a transaction and a hold of the lock of its own: thousands at once would keep every search waiting.
        """
        if not self.vectors:
            return
        for start in range(0, len(rows), STORE_ROWS):
            if start:
                time.sleep(STORE_PAUSE)
            with self._lock:
                self._db.execute("BEGIN")
                try:
                    self._store_portion(rows[start : start + STORE_ROWS], model)
                    self._db.execute("COMMIT")
                except BaseException:
                    self._db.execute("ROLLBACK")
                    raise

    def _store_portion(self, rows: list[tuple[int, bytes]], model: str) -> None:
        """Write the vectors of `rows`, see `store_vectors`, in the transaction that is open."""
        dims = len(rows[0][1]) // 4
        with self._lock:
            found = dict(self._db.execute("SELECT key, value FROM meta").fetchall())
            if found.get("vector_model") != model or found.get("vector_dims") != str(dims):
                self._reset_vectors()
                self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('vector_model', ?)", (model,))
                self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('vector_dims', ?)", (str(dims),))
                rule = f"{NEIGHBOURS}:{SIMILAR}"  # every pair from now on is found by this rule
                self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('neighbours', ?)", (rule,))
            for table in (
                "vec_chunks",
                "vec_heads",
            ):  # every passage; and the heads, for the documents close in meaning
                self._db.execute(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} USING vec0(embedding FLOAT[{dims}] distance_metric=cosine)"
                )
            heads = []
            for chunk, vector in rows:
                found = self._db.execute("SELECT doc, part FROM chunks WHERE rowid = ?", (chunk,)).fetchone()
                if found is None:
                    continue  # its document went while it was embedded
                self._db.execute("DELETE FROM vec_chunks WHERE rowid = ?", (chunk,))
                self._db.execute("INSERT INTO vec_chunks (rowid, embedding) VALUES (?, ?)", (chunk, vector))
                if found["part"] == "head":
                    self._db.execute("DELETE FROM vec_heads WHERE rowid = ?", (chunk,))
                    self._db.execute("INSERT INTO vec_heads (rowid, embedding) VALUES (?, ?)", (chunk, vector))
                    heads.append((str(found["doc"]), vector))
                self._db.execute("DELETE FROM pending WHERE chunk = ?", (chunk,))
            for doc, vector in heads:
                self._near(doc, vector)
            self.version += 1

    def _near(self, doc: str, vector: bytes) -> None:
        """Keep the documents close in meaning to document `doc`, whose head has `vector`: at most NEIGHBOURS,
        at least SIMILAR close, each pair once.
        """
        near = self._db.execute(
            "SELECT h.rowid, h.distance, c.doc FROM vec_heads h JOIN chunks c ON c.rowid = h.rowid "
            "WHERE h.embedding MATCH ? AND k = ?",
            (vector, NEIGHBOURS + 1),
        ).fetchall()
        for row in near:
            similarity = 1.0 - float(row["distance"])
            if row["doc"] != doc and similarity >= SIMILAR:
                a, b = sorted((doc, str(row["doc"])))
                self._db.execute(
                    "INSERT OR REPLACE INTO similar (a, b, score) VALUES (?, ?, ?)", (a, b, round(similarity, 3))
                )

    def renear(self) -> int:
        """Find again the documents close in meaning to each document, when NEIGHBOURS or SIMILAR changed since they
        were found, or the heads were written anew, once every head has its vector; and return how many documents were
        looked at: once, then never again until they change.
        """
        rule = f"{NEIGHBOURS}:{SIMILAR}"
        with self._lock:
            found = self._db.execute("SELECT value FROM meta WHERE key = 'neighbours'").fetchone()
            if (found is not None and found[0] == rule) or not self._has_vectors():
                return 0
            waiting = self._db.execute(
                "SELECT 1 FROM pending p JOIN chunks c ON c.rowid = p.chunk WHERE c.part = 'head' LIMIT 1"
            ).fetchone()
            if waiting is not None:
                return 0  # a head waits for its vector
            heads = self._db.execute("SELECT id, head FROM documents WHERE head IS NOT NULL").fetchall()
        looked = 0
        with self._lock:
            self._db.execute("DELETE FROM similar")
        for doc, head in heads:
            with self._lock:  # one document at a time: the others may use the index meanwhile
                vector = self._db.execute("SELECT embedding FROM vec_heads WHERE rowid = ?", (head,)).fetchone()
                if vector is not None:
                    self._near(str(doc), vector[0])
                    looked += 1
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('neighbours', ?)", (rule,))
            self.version += 1
        return looked

    def redraw(self) -> int:
        """Draw the map of meaning anew when the vectors of the heads changed since it was drawn, see `layout`, and
        return how many documents it places now: 0 when nothing changed. Each starts where it was: the map changes
        little. One drawn otherwise than `layout` draws now is drawn anew too, from scratch: its shape would stay. The
        drawing runs in a process of its own, outside the lock: the base works on meanwhile.
        """
        with self._lock:
            if not self._has_vectors():
                return 0
            rows = self._db.execute(
                "SELECT c.doc, h.embedding FROM vec_heads h JOIN chunks c ON c.rowid = h.rowid ORDER BY c.doc"
            ).fetchall()
            drawn = self._db.execute("SELECT value FROM meta WHERE key = 'map'").fetchone()
            before = {row["doc"]: (row["x"], row["y"]) for row in self._db.execute("SELECT doc, x, y FROM places")}
        if not rows:
            return 0
        digest = hashlib.sha256()
        for row in rows:
            digest.update(row["doc"].encode() + b"\0" + bytes(row["embedding"]))
        key = f"{layout.DRAWN} {digest.hexdigest()}"
        if drawn is not None and drawn[0] == key:
            return 0
        if drawn is None or not drawn[0].startswith(f"{layout.DRAWN} "):
            before = {}
        docs = [str(row["doc"]) for row in rows]
        places = layout.run([bytes(row["embedding"]) for row in rows], [before.get(doc) for doc in docs])
        with self._lock:
            self._db.execute("BEGIN")
            try:
                self._db.execute("DELETE FROM places")
                self._db.executemany(
                    "INSERT INTO places (doc, x, y) VALUES (?, ?, ?)",
                    [(doc, x, y) for doc, (x, y) in zip(docs, places, strict=True)],
                )
                self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('map', ?)", (key,))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self.version += 1
        return len(docs)

    def keep_vectors_of(self, model: str) -> None:
        """Drop the vectors of another embedding model than `model`: every passage is embedded anew with it."""
        if not self.vectors:
            return
        with self._lock:
            found = self._db.execute("SELECT value FROM meta WHERE key = 'vector_model'").fetchone()
            if found is not None and found[0] != model:
                self._reset_vectors()

    def _reset_vectors(self) -> None:
        self._db.execute("DROP TABLE IF EXISTS vec_chunks")
        self._db.execute("DROP TABLE IF EXISTS vec_heads")
        self._db.execute("DELETE FROM similar")
        self._db.execute("DELETE FROM meta WHERE key IN ('vector_model', 'vector_dims', 'neighbours')")
        self._db.execute("INSERT OR IGNORE INTO pending (chunk) SELECT rowid FROM chunks WHERE part != 'authors'")
        self.version += 1

    # Finding.

    def search(
        self,
        query: str,
        k: int = 8,
        vector: bytes | None = None,
        topic: str = "",
        since: str = "",
        until: str = "",
        kind: str = "",
        sort: str = "",
        rerank: Callable[[str, list[str]], list[float] | None] | None = None,
    ) -> list[dict[str, Any]]:
        """Return the `k` documents that best match `query`, by its words and, with `vector`, the vector of the
        query, by its meaning: each with the passage that matches best and its section. Each list ranks a document by
        its best passage, so a long one counts no more than a short one, and the two ranks are fused. `rerank` scores
        the best passages of the first RERANK_DOCS for the query, or gives None when it cannot: the best passage of
        each then ranks it. Of topic `topic` alone if given, of `kind`, one of SEARCH_KINDS, and from `since` until
        `until`, each a year, a month or a day and included (see `when_of`). `sort` orders the documents found, by
        relevance, the newest first, or the last added first. Without a query or a vector, the documents those keep,
        the newest or the last added first.
        """
        for name, value in (("since", since), ("until", until)):
            if value and not DATE.fullmatch(value):
                raise KnowledgeError(f"{name} {value} is no date: a year, a month or a day, such as 2024-06.")
        if kind and kind not in SEARCH_KINDS:
            raise KnowledgeError(f"No kind {kind}: {', '.join(SEARCH_KINDS)}.")
        if sort and sort not in SEARCH_SORTS:
            raise KnowledgeError(f"No order {sort}: {', '.join(SEARCH_SORTS)}.")
        words = _match(query)
        lists: list[list[tuple[int, str]]] = []  # each: (passage, snippet), the best first
        near: list[int] = []  # of the whole base, by meaning
        # Many passages of one document would leave too few documents, and the vector index gives NEAREST at most.
        hits = min(max(HITS, PASSAGES_PER_DOC * k), NEAREST)
        with self._lock:
            docs = self._of_topic(topic) if topic.strip() else None
            if since or until or kind:
                docs = self._kept(docs, since, until, kind)
            if not query.strip() and vector is None:
                return self._listed(docs, k, sort)
            if words:
                lists.append(self._by_words(words, docs, hits))
            whole = vector is not None and self._has_vectors() and (docs is None or len(docs) > EXACT_DOCS)
            if vector is not None and not whole:
                lists.append([(chunk, "") for chunk in self._by_meaning(vector, docs, hits)])
        if whole and vector is not None:  # seconds: out of the lock, beside the other searches and the writes
            near = self._nearest(vector, hits if docs is None else NEAREST)
        with self._lock:
            if whole:
                lists.append([(chunk, "") for chunk in self._of_docs(near, docs, hits)])
            ids = {chunk for found in lists for chunk, _ in found}
            if not ids:
                return []
            chunks = {
                row["rowid"]: row
                for row in self._db.execute(
                    f"SELECT rowid, doc, part, section, text FROM chunks WHERE rowid IN ({','.join('?' * len(ids))})",  # noqa: S608  marks only
                    list(ids),
                )
            }
            scores: dict[str, float] = {}
            shown: dict[str, list[tuple[int, str]]] = {}  # the best passage of each list that finds the document
            for found in lists:
                ranks: dict[str, int] = {}
                for chunk, snippet in found:
                    if chunk not in chunks:
                        continue
                    doc = chunks[chunk]["doc"]
                    if doc not in ranks:
                        ranks[doc] = len(ranks)
                        shown.setdefault(doc, []).append((chunk, snippet))
                for doc, rank in ranks.items():
                    scores[doc] = scores.get(doc, 0.0) + 1 / (FUSION + rank)
            ranked = sorted(scores, key=lambda doc: -scores[doc])[: max(1, k, RERANK_DOCS if rerank else 0)]
            documents = {
                row["id"]: row
                for row in self._db.execute(
                    f"SELECT * FROM documents WHERE id IN ({','.join('?' * len(ranked))})",  # noqa: S608  marks only
                    ranked,
                )
            }
        ranked = [doc for doc in ranked if doc in documents]
        best = {doc: shown[doc][0] for doc in ranked}  # by words, with its words marked, when they found it
        if rerank is not None and len(ranked) > 1:
            pairs = [(doc, each) for doc in ranked for each in shown[doc]]
            texts = [f"{documents[doc]['title']}\n\n{chunks[each[0]]['text']}" for doc, each in pairs]
            found_scores = rerank(query, texts)
            if found_scores is not None:
                reranked: dict[str, float] = {}
                for (doc, each), score in zip(pairs, found_scores, strict=True):
                    if doc not in reranked or score > reranked[doc]:
                        reranked[doc] = score
                        best[doc] = each
                ranked = sorted(ranked, key=lambda doc: -reranked[doc])
        ranked = ranked[: max(1, k)]
        if sort == "newest":
            ranked.sort(key=lambda doc: when_of(documents[doc]), reverse=True)
        elif sort == "added":
            ranked.sort(key=lambda doc: -documents[doc]["added"])
        results = []
        for doc in ranked:
            row = documents[doc]
            chunk, snippet = best[doc]
            passage = " ".join(snippet.split()) if snippet else " ".join(chunks[chunk]["text"].split())[:320]
            part = chunks[chunk]["part"]
            results.append(
                {
                    "id": doc, "kind": row["kind"], "title": row["title"], "year": row["year"], "date": row["date"],
                    "authors": row["authors"], "url": row["url"], "line": row["line"],
                    "topics": json.loads(row["topics"]), "score": round(scores[doc], 4),
                    "section": chunks[chunk]["section"] if part == "text" else part, "passage": passage,
                    "path": self._text_path(doc),
                }
            )  # fmt: skip
        return results

    def _kept(self, docs: list[str] | None, since: str, until: str, kind: str) -> list[str]:
        """Return the ids of the documents of `docs`, or of the whole base, of `kind`, one of SEARCH_KINDS, from
        `since` until `until`, each compared as closely as both are known, so that a document of 2024 is in a search
        since 2024-06.
        """
        among = None if docs is None else set(docs)
        kept = []
        for row in self._db.execute("SELECT id, kind, year, date, url FROM documents"):
            if among is not None and row["id"] not in among:
                continue
            if kind == "talk" and not INDICO_URL.match(row["url"]):
                continue
            if kind not in ("", "talk") and row["kind"] != kind:
                continue
            when = when_of(row)
            if (since or until) and not when:
                continue
            if since and when[: len(since)] < since[: len(when)]:
                continue
            if until and when[: len(until)] > until[: len(when)]:
                continue
            kept.append(str(row["id"]))
        return kept

    def _listed(self, docs: list[str] | None, k: int, sort: str) -> list[dict[str, Any]]:
        """Return `k` of the documents of `docs`, or of the whole base, the last added first if `sort` is added, else
        the newest first: each with its line as its passage.
        """
        among = None if docs is None else set(docs)
        rows = [
            row
            for row in self._db.execute(
                "SELECT id, kind, title, year, date, authors, url, line, topics, added FROM documents"
            )
            if among is None or row["id"] in among
        ]
        if sort == "added":
            rows.sort(key=lambda row: -row["added"])
        else:
            rows.sort(key=when_of, reverse=True)
        return [
            {
                "id": row["id"], "kind": row["kind"], "title": row["title"], "year": row["year"], "date": row["date"],
                "authors": row["authors"], "url": row["url"], "line": row["line"], "topics": json.loads(row["topics"]),
                "section": "", "passage": row["line"], "path": self._text_path(row["id"]),
            }
            for row in rows[: max(1, k)]
        ]  # fmt: skip

    def find(self, doc: str, query: str, k: int = FIND, vector: bytes | None = None) -> list[dict[str, Any]]:
        """Return the `k` passages of the text of document `doc` that best match `query`, by its words and, with
        `vector`, by its meaning, the best first: each with its section, its words that match marked, its whole
        text, and where it starts in the document's text.md, to read on from there. Its head and its summary, which a
        read without a file shows, are left out.
        """
        words = _match(query)
        with self._lock:
            if self._db.execute("SELECT 1 FROM documents WHERE id = ?", (doc,)).fetchone() is None:
                raise KnowledgeError(f"No document {doc} in the knowledge base.")
            lists = [self._by_words(words, [doc], HITS)] if words else []
            if vector is not None:
                lists.append([(chunk, "") for chunk in self._by_meaning(vector, [doc], HITS)])
            scores: dict[int, float] = {}
            marked: dict[int, str] = {}
            for ranked in lists:
                for rank, (chunk, snippet) in enumerate(ranked):
                    scores[chunk] = scores.get(chunk, 0.0) + 1 / (FUSION + rank)
                    if snippet:
                        marked.setdefault(chunk, snippet)
            best = sorted(scores, key=lambda chunk: -scores[chunk])
            rows = {
                row["rowid"]: row
                for row in self._db.execute(
                    f"SELECT rowid, part, section, text FROM chunks WHERE rowid IN ({','.join('?' * len(best))})",  # noqa: S608  marks only
                    best,
                )
            }
        path = self._folder_of(doc) / "text.md"
        whole = path.read_text(errors="replace") if path.is_file() else ""
        found = []
        for chunk in best:
            row = rows.get(chunk)
            if row is None or row["part"] != "text":
                continue
            text = str(row["text"])
            start = whole.find(text.split("\n\n")[0][:200]) if whole else -1
            found.append(
                {
                    "section": row["section"],
                    "snippet": " ".join(marked.get(chunk, text[:320]).split()), "text": text,
                    "offset": start if start >= 0 else None, "score": round(scores[chunk], 4),
                    "path": str(path) if whole else "",
                }
            )  # fmt: skip
            if len(found) == max(1, k):
                break
        return found

    def _of_topic(self, topic: str) -> list[str]:
        """Return the ids of the documents of topic `topic`, however it is written."""
        names = self.kept_topics([topic])
        if not names:
            return []
        rows = self._db.execute("SELECT d.id FROM documents d, json_each(d.topics) t WHERE t.value = ?", (names[0],))
        return [str(row["id"]) for row in rows]

    def _by_words(self, matches: list[str], docs: list[str] | None, limit: int) -> list[tuple[int, str]]:
        """Return the `limit` passages that `matches` find, FTS5 queries, those of the first first, each the best
        first, each with its words that match marked: of documents `docs` alone if given.
        """
        if docs is not None and not docs:
            return []
        among = f" AND doc IN ({','.join('?' * len(docs))})" if docs is not None else ""
        found: list[tuple[int, str]] = []
        seen: set[int] = set()
        for match in matches:
            rows = self._db.execute(
                f"SELECT rowid, snippet(chunks, 3, '«', '»', '…', 24) AS snippet FROM chunks WHERE chunks MATCH ?{among} "  # noqa: S608  marks only
                "ORDER BY bm25(chunks) LIMIT ?",
                (match, *(docs or []), limit),
            ).fetchall()
            for row in rows:
                if int(row["rowid"]) not in seen and len(found) < limit:
                    seen.add(int(row["rowid"]))
                    found.append((int(row["rowid"]), str(row["snippet"])))
            if len(found) >= limit:
                break
        return found

    def _by_meaning(self, vector: bytes, docs: list[str] | None, limit: int) -> list[int]:
        """Return the `limit` passages nearest in meaning to `vector`, the nearest first, of documents `docs` alone if
        given: of a few documents, each of their passages measured; of more, those among the NEAREST of the whole
        base, which is as quick as the search of the whole base.
        """
        if not self._has_vectors() or (docs is not None and not docs):
            return []
        if docs is not None and len(docs) <= EXACT_DOCS:
            try:
                rows = self._db.execute(
                    "SELECT v.rowid, vec_distance_cosine(v.embedding, ?) AS distance FROM vec_chunks v WHERE v.rowid IN "  # noqa: S608  marks only
                    f"(SELECT rowid FROM chunks WHERE doc IN ({','.join('?' * len(docs))})) ORDER BY distance LIMIT ?",
                    (vector, *docs, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                return []  # a vector of another size, from another model
            return [int(row["rowid"]) for row in rows]
        return self._of_docs(self._nearest(vector, limit if docs is None else NEAREST), docs, limit)

    def _nearest(self, vector: bytes, count: int) -> list[int]:
        """Return the `count` passages of the whole base nearest in meaning to `vector`, the nearest first: on a
        connection of its own, which needs no lock and reads the index as its last write left it.
        """
        try:
            with self._reader() as db:
                return [
                    int(row["rowid"])
                    for row in db.execute(
                        "SELECT rowid, distance FROM vec_chunks WHERE embedding MATCH ? AND k = ?", (vector, count)
                    )
                ]
        except sqlite3.OperationalError:
            return []  # a vector of another size, from another model

    def _of_docs(self, near: list[int], docs: list[str] | None, limit: int) -> list[int]:
        """Return the passages `near` of documents `docs` alone, if given, in their order, `limit` at most."""
        if docs is None or not near:
            return near[:limit]
        mine = set(docs)
        owners = {
            int(row["rowid"]): str(row["doc"])
            for row in self._db.execute(
                f"SELECT rowid, doc FROM chunks WHERE rowid IN ({','.join('?' * len(near))})",  # noqa: S608  marks only
                near,
            )
        }
        return [chunk for chunk in near if owners.get(chunk) in mine][:limit]

    def todo(self, topic: str = "", most: int = 20) -> dict[str, Any]:
        """Return what the knowledge base lacks, the most needed first, `most` of each: the papers that its documents
        cite and it has not, by arXiv id or DOI, with how many cite each, and the titles arXiv gives; and its documents
        without a summary, or with one of an earlier version of them (old), with how many of its documents cite each.
        Of the documents of topic `topic` alone if given.
        """
        most = max(1, min(int(most), 100))
        with self._lock:
            rows = self._db.execute(
                "SELECT id, kind, title, year, date, doi, url, source, summarized, topics FROM documents"
            ).fetchall()
            keys = self._keys(rows)
            mine = {row["id"] for row in rows if not topic or topic in json.loads(row["topics"])}
            cited: dict[str, set[str]] = {}  # by the key of what is cited, the documents that cite it
            for ref in self._db.execute("SELECT doc, ref FROM refs WHERE kind = 'cites'"):
                cited.setdefault(ref["ref"], set()).add(ref["doc"])
        lacking = sorted(
            (
                (ref, len(docs & mine))
                for ref, docs in cited.items()
                if ref.startswith(("arxiv:", "doi:")) and ref not in keys
            ),
            key=lambda item: (-item[1], item[0]),
        )
        wanted: list[dict[str, Any]] = [
            {"ref": ref, "cited_by": count, "title": ""} for ref, count in lacking[:most] if count
        ]
        try:
            self.prefetch(
                [entry["ref"].removeprefix("arxiv:") for entry in wanted if entry["ref"].startswith("arxiv:")]
            )
        except KnowledgeError:
            pass  # arXiv does not answer: the ids, without their titles
        for entry in wanted:
            record = self._records.get(entry["ref"].removeprefix("arxiv:"))
            entry["title"] = str(record["title"]) if record else ""
        citing: dict[str, set[str]] = {}  # by document, the others that cite it, by any of its keys
        for ref, docs in cited.items():
            if keys.get(ref) is not None:
                citing.setdefault(keys[ref], set()).update(docs - {keys[ref]})
        unsummarized = sorted(
            (
                {
                    "id": row["id"],
                    "title": row["title"],
                    "year": row["year"],
                    "date": row["date"],
                    "cited_by": len(citing.get(row["id"], ())),
                    "old": row["summarized"] == OLD_SUMMARY,
                }
                for row in rows
                if row["summarized"] != 1 and row["id"] in mine
            ),
            key=lambda entry: (-entry["cited_by"], entry["id"]),
        )
        counts = {"documents": 0, "without_summary": 0, "old_summary": 0, "few_topics": 0}
        uses: dict[str, int] = {}  # by topic, its documents
        for row in rows:
            if row["id"] not in mine:
                continue
            names = json.loads(row["topics"])
            counts["documents"] += 1
            counts["without_summary"] += int(row["summarized"] == 0)
            counts["old_summary"] += int(row["summarized"] == OLD_SUMMARY)
            counts["few_topics"] += int(len(names) < FEWEST_TOPICS)
            for name in names:
                uses[name] = uses.get(name, 0) + 1
        counts["topics"] = len(uses)
        counts["small_topics"] = sum(1 for used in uses.values() if used <= FEW_DOCUMENTS)
        return {"wanted": wanted, "unsummarized": unsummarized[:most], "topic": topic, "counts": counts}

    def arxiv_search(self, query: str, most: int = 10) -> list[dict[str, Any]]:
        """Return up to `most` papers of arXiv that match `query`, in arXiv's query language, the most relevant first:
        each with whether the knowledge base has it.
        """
        if not query.strip():
            raise KnowledgeError("Say what to search for, such as ti:charm AND cat:hep-ex.")
        most = max(1, min(int(most), 50))
        key = (query, most)
        asked = self._searches.get(key)
        if asked is not None and time.monotonic() - asked[0] < SEARCH_SECONDS:
            found = asked[1]  # arXiv's answer of the last hour: each search waits its turn of arXiv's 3 seconds
        else:
            url = f"{ARXIV_API}?search_query={quote(query)}&start=0&max_results={most}&sortBy=relevance"
            found = arxiv_entries(self._arxiv_get(url, search=True).body)
            self._searches[key] = (time.monotonic(), found)
            self._searches.move_to_end(key)
            while len(self._searches) > SEARCHES_KEPT:
                self._searches.popitem(last=False)
        self._keep_records(found)  # an add of one of them, as usually follows, needs no record of arXiv
        with self._lock:
            have = {row[0] for row in self._db.execute("SELECT id FROM documents WHERE kind = 'arxiv'")}
        entries = []
        for entry in found:
            in_base = f"arxiv-{entry['id'].replace('/', '_')}" in have
            entries.append({**entry, "in_base": in_base, "abstract": entry["abstract"][:600]})
        return entries

    def _keys(self, rows: list[sqlite3.Row]) -> dict[str, str]:
        """Return the documents of `rows` by the keys that a citation of them has: doc:, arxiv:, doi: and url:."""
        keys: dict[str, str] = {}
        for row in rows:
            keys[f"doc:{row['id']}"] = row["id"]
            if row["kind"] == "arxiv":
                keys[f"arxiv:{row['id'].removeprefix('arxiv-').replace('_', '/')}"] = row["id"]
            if row["doi"]:
                keys[f"doi:{row['doi']}"] = row["id"]
            for address in (row["url"], row["source"]):
                if address.startswith(("http://", "https://")):
                    keys[f"url:{address}"] = row["id"]
        return keys

    def links(self, doc: str) -> list[dict[str, Any]]:
        """Return the documents that document `doc` connects to, each with how: what it cites and names, what cites
        and names it (cited by, named by), and what is close to it in meaning (similar), with how close. From its own
        rows, not the whole graph.
        """
        with self._lock:
            rows = self._db.execute("SELECT id, kind, title, doi, url, source FROM documents").fetchall()
            titles = {row["id"]: row["title"] for row in rows}
            keys = self._keys(rows)
            mine = [key for key, owner in keys.items() if owner == doc]
            found: dict[tuple[str, str], float | None] = {}
            for row in self._db.execute("SELECT ref, kind FROM refs WHERE doc = ?", (doc,)):
                target = keys.get(row["ref"])
                if target is not None and target != doc:
                    found[(target, row["kind"])] = None
            for row in self._db.execute(
                f"SELECT doc, kind FROM refs WHERE ref IN ({','.join('?' * len(mine))})",  # noqa: S608  marks only
                mine,
            ):
                if row["doc"] != doc:
                    found[(row["doc"], {"cites": "cited by", "links": "named by"}[row["kind"]])] = None
            for row in self._db.execute("SELECT a, b, score FROM similar WHERE a = ? OR b = ?", (doc, doc)):
                found[(row["b"] if row["a"] == doc else row["a"], "similar")] = float(row["score"])
        return [
            {
                "id": other,
                "title": titles.get(other, other),
                "kind": kind,
                **({} if score is None else {"score": score}),
            }
            for (other, kind), score in found.items()
        ]

    def part_places(self, docs: list[str]) -> dict[str, list[float]]:
        """Return where the documents `docs`, a part of the base such as a topic's, lie on a map of their own, by id,
        as the page shows them: laid out alone from where they lie on the map of meaning (see `layout.part` and
        `layout.spread`), those that have a place on it. The base keeps the PARTS_KEPT latest, until the map of
        meaning is drawn anew, and draws one at a time, in a process of its own, outside its lock.
        """
        wanted = tuple(sorted(set(docs)))
        if len(wanted) > PART_MOST:
            raise KnowledgeError(f"A part is laid out alone up to {PART_MOST} documents; this one has {len(wanted)}.")
        with self._parts_lock:
            with self._lock:
                drawn = self._db.execute("SELECT value FROM meta WHERE key = 'map'").fetchone()
                if drawn is None or not self._has_vectors():
                    return {}
                key = (str(drawn[0]), wanted)
                if key in self._parts:
                    self._parts[key] = self._parts.pop(key)  # the latest asked for
                    return self._parts[key]
                rows = []
                for begin in range(0, len(wanted), 500):
                    some = wanted[begin : begin + 500]
                    marks = ", ".join("?" * len(some))
                    rows += self._db.execute(
                        f"SELECT c.doc, h.embedding, p.x, p.y FROM vec_heads h JOIN chunks c ON c.rowid = h.rowid"  # noqa: S608  our text
                        f" JOIN places p ON p.doc = c.doc WHERE c.doc IN ({marks}) ORDER BY c.doc",
                        some,
                    ).fetchall()
            if not rows:
                return {}
            places = layout.run(
                [bytes(row["embedding"]) for row in rows], [(row["x"], row["y"]) for row in rows], alone=True
            )
            found = layout.spread({str(row["doc"]): place for row, place in zip(rows, places, strict=True)})
            with self._lock:
                self._parts = {
                    old: kept for old, kept in self._parts.items() if old[0] == key[0]
                }  # of the map of now alone
                self._parts[key] = found
                while len(self._parts) > PARTS_KEPT:
                    del self._parts[next(iter(self._parts))]
            return found

    def graph(self) -> dict[str, Any]:
        """Return the documents as a graph: a node for each, and for each topic, and edges of what cites what
        (cites, each document's TOP_CITES of those cited most), what a summary names (links), what is close in
        meaning (similar, each document's NEIGHBOURS closest), and of the topics (topic). Each edge is [source, target,
        kind, weight], its ends by their place in the nodes: tens of thousands stay small. A document says how many
        documents of the base cite it (cited), and where it lies on the map of meaning (place), once the map has it:
        see `redraw`.
        """
        with self._lock:
            if self._graph is not None and self._graph[0] == self.version:
                return self._graph[1]
            rows = self._db.execute("SELECT * FROM documents").fetchall()
            keys = self._keys(rows)
            edges: dict[tuple[str, str, str], float | int] = {}
            cites: dict[str, set[str]] = {}
            for ref in self._db.execute("SELECT doc, ref, kind FROM refs"):
                target = keys.get(ref["ref"])
                if target is None or target == ref["doc"]:
                    continue
                if ref["kind"] == "cites":
                    cites.setdefault(ref["doc"], set()).add(target)
                else:
                    edges[(ref["doc"], target, ref["kind"])] = 1
            cited: dict[str, int] = {}
            for targets in cites.values():
                for target in targets:
                    cited[target] = cited.get(target, 0) + 1
            for doc, targets in cites.items():
                for target in sorted(targets, key=lambda target: (-cited[target], target))[:TOP_CITES]:
                    edges[(doc, target, "cites")] = 1
            taken: dict[str, int] = {}
            for row in self._db.execute("SELECT a, b, score FROM similar ORDER BY score DESC"):
                if taken.get(row["a"], 0) < NEIGHBOURS or taken.get(row["b"], 0) < NEIGHBOURS:
                    edges[(row["a"], row["b"], "similar")] = float(row["score"])
                    taken[row["a"]] = taken.get(row["a"], 0) + 1
                    taken[row["b"]] = taken.get(row["b"], 0) + 1
            places = layout.spread(
                {row["doc"]: (row["x"], row["y"]) for row in self._db.execute("SELECT doc, x, y FROM places")}
            )
            nodes = []
            topics: dict[str, int] = {}
            for row in rows:
                tags = json.loads(row["topics"])
                for tag in tags:
                    topics[tag] = topics.get(tag, 0) + 1
                    edges[(row["id"], f"topic:{tag}", "topic")] = 1
                nodes.append(
                    {
                        "id": row["id"], "kind": row["kind"], "title": row["title"], "year": row["year"],
                        "line": row["line"], "topics": tags, "user": row["user"], "cited": cited.get(row["id"], 0),
                        "summarized": bool(row["summarized"]),
                        **({"date": row["date"]} if row["date"] else {}),  # a meeting's day: few have one
                        **({"place": places[row["id"]]} if row["id"] in places else {}),
                    }
                )  # fmt: skip
            nodes += [
                {"id": f"topic:{tag}", "kind": "topic", "title": tag, "count": count} for tag, count in topics.items()
            ]
            place = {str(node["id"]): index for index, node in enumerate(nodes)}
            graph = {
                "nodes": nodes,
                "edges": [
                    [place[source], place[target], kind, weight]
                    for (source, target, kind), weight in edges.items()
                    if source in place and target in place
                ],
                "version": self.version,
            }
            self._graph = (self.version, graph)
            return graph


def unpack(data: bytes) -> dict[str, bytes]:
    """Return the files of an arXiv e-print, by their paths: the TeX of a tar or of a single gzipped file under
    source/, or paper.pdf when arXiv has only the PDF. Paths that leave the folder, links, devices and figures stay
    out, and so does whatever passes MAX_BYTES.
    """
    if data[:5] == b"%PDF-":
        return {"paper.pdf": data}
    if data[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as packed:
                data = packed.read(MAX_BYTES + 1)
        except (OSError, EOFError) as e:
            raise KnowledgeError(f"The source is a broken gzip file: {e}.") from e
        if len(data) > MAX_BYTES:
            raise KnowledgeError(f"The source is larger than {MAX_BYTES // 1_000_000} MB unpacked.")
    if _is_tar(data):
        return _untar(data)
    if data[:5] == b"%PDF-":
        return {"paper.pdf": data}
    return {"source/main.tex": data} if data.strip() else {}


def _is_tar(data: bytes) -> bool:
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*"):
            return True
    except (tarfile.TarError, EOFError, OSError):
        return False


def _untar(data: bytes) -> dict[str, bytes]:
    """Return the TeX files of tar `data`, by their safe paths under source/."""
    files: dict[str, bytes] = {}
    total = figures = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
        for member in tar.getmembers():
            name = member.name.replace("\\", "/")
            parts = [part for part in name.split("/") if part not in ("", ".")]
            if not member.isfile() or not parts or ".." in parts or name.startswith("/"):
                continue
            suffix = Path(parts[-1]).suffix.lower()
            if suffix in FIGURES:
                if figures + member.size > FIGURE_BYTES:
                    continue  # a source of many big figures keeps its text, and the figures that fit
                figures += member.size
            elif suffix in KEPT:
                total += member.size
                if total > MAX_BYTES:
                    raise KnowledgeError(f"The source is larger than {MAX_BYTES // 1_000_000} MB unpacked.")
            else:
                continue
            found = tar.extractfile(member)
            if found is not None:
                files["source/" + "/".join(parts)] = found.read()
    return files


def extract_images(folder: Path) -> list[str]:
    """Extract the images of the document in `folder`, and return them all, as paths in it: those its PDF holds and
    its pages (figures/, pages/), PNG previews of the PDF figures of its TeX source, and its other images, for a
    browser and, one day, a vision model.
    """
    if (folder / "paper.pdf").is_file():
        pdf_images(folder / "paper.pdf", folder / "figures")
        pdf_pages(folder / "paper.pdf", folder / "pages")
    for figure in sorted((folder / "source").rglob("*.pdf")) if (folder / "source").is_dir() else []:
        name = slug(str(figure.relative_to(folder / "source").with_suffix("")), 100)
        _folder(folder / "figures")
        figure_preview(figure, folder / "figures" / f"source-{name}.png")
    for empty in (folder / "figures", folder / "pages"):
        if empty.is_dir() and not any(empty.iterdir()):
            empty.rmdir()
    return images_of(folder)


def images_of(folder: Path) -> list[str]:
    """Return the images of the document in `folder` that a browser shows, as paths in it: figures first, then pages."""
    found = [str(path.relative_to(folder)) for path in sorted(folder.rglob("*")) if path.is_file()]
    found = [name for name in found if _is_image(name)]
    return sorted(found, key=lambda name: (name.startswith("pages/"), name))


def _is_image(name: str) -> bool:
    """Return whether file `name` of a document is an image that a browser shows."""
    return Path(name).suffix.lower() in RASTERS and not Path(name).name.startswith(".")


def source_text(folder: Path) -> str:
    """Return the text of the TeX source in `folder`: its main file from \\begin{document} on, then the other TeX
    files, without comments.
    """
    texts = {path: path.read_text(errors="replace") for path in sorted(folder.rglob("*.tex"))}
    mains = [path for path, text in texts.items() if "\\documentclass" in text]
    named = [path for path in mains if path.name in ("main.tex", "ms.tex", "paper.tex")]
    ranked = named or sorted(mains, key=lambda path: -len(texts[path]))
    main = ranked[0] if ranked else None
    order = ([main] if main is not None else []) + [path for path in texts if path != main]
    return "\n\n".join(tex_text(texts[path], path == main) for path in order)


def page_files(page: Page, others: bool = False) -> dict[str, bytes]:
    """Return the files a fetched page or file keeps: paper.pdf, page.html, text.md, or with `others` a file that
    Docling reads, such as document.docx or document.png.
    """
    if page.type == "application/pdf" or page.body[:5] == b"%PDF-":
        return {"paper.pdf": page.body}
    head = page.body[:2000].lower()
    if page.type in HTML_TYPES or (not page.type and (b"<html" in head or b"<!doctype html" in head)):
        return {"page.html": page.body}
    suffix = docling.suffix_of(urlsplit(page.url).path, page.type) if others else ""
    if suffix:
        return {f"document{suffix}": page.body}
    if page.type in TEXT_TYPES or page.type.startswith("text/"):
        return {"text.md": page.text().encode()}
    return {}


def _type_of(suffix: str, data: bytes) -> str:
    """Return the media type of a file named with `suffix` that holds `data`: text, unless it holds a NUL, as binary
    files do and text never does.
    """
    known = {".html": "text/html", ".htm": "text/html", ".pdf": "application/pdf"}
    return known.get(suffix, "text/plain" if b"\x00" not in data else "application/octet-stream")


def _source_refs(folder: Path) -> set[str]:
    """Return what the bibliography of a TeX source in `folder` cites."""
    found: set[str] = set()
    for path in [*folder.glob("source/**/*.bbl"), *folder.glob("source/**/*.bib")]:
        found |= refs_of(path.read_text(errors="replace"))
    return found


def _stamp(folder: Path) -> str:
    """Return a mark of what document `folder` holds now, which changes when its meta, text or summary does."""
    marks = []
    for name in ("meta.json", "text.md", "summary.md"):
        path = folder / name
        if path.is_file():
            info = path.stat()
            marks.append(f"{name}:{info.st_size}:{info.st_mtime_ns}")
    return short_hash("|".join(marks))


def _strip_heading(text: str) -> str:
    """Return `text` without its Markdown headings and the signature of a summary."""
    lines = [line for line in text.splitlines() if not line.startswith("#") and not line.startswith("_By ")]
    return "\n".join(lines).strip()


def _first_sentence(text: str, chars: int = 240) -> str:
    """Return the first sentence of `text`, on one line, at most `chars` long."""
    flat = " ".join(text.split())
    end = re.search(r"(?<=[.!?])\s", flat)
    sentence = flat[: end.start()] if end else flat
    return sentence if len(sentence) <= chars else sentence[: chars - 1].rstrip() + "…"


def added_by(document: dict[str, Any]) -> str:
    """Return who added `document`: its user, with the agent that added it for them and where, if one did."""
    user, agent, forum = document.get("user") or "", document.get("added_by") or "", document.get("added_in") or ""
    where = f" in {forum}" if forum else ""
    if user and agent and agent != user:
        return f"{user} ({agent}{where})"
    return f"{user or agent or '?'}{where}"


def own_words(text: str, conclusions: bool = False) -> str:
    """Return `text`, a summary as an agent wrote it, or with `conclusions` its conclusions, without what the base
    writes around them itself: the heading of the summary, the section of its conclusions, which come on their own,
    or their heading, and the line that says by whom. An agent that rewrote a summary it read would double them.
    """
    text = BY_LINE.sub("", SUMMARY_HEADING.sub("", text))
    found = CONCLUSIONS_HEADING.search(text)
    if found is not None and conclusions:
        text = text[: found.start()] + text[found.end() :]
    elif found is not None:
        after = NEXT_HEADING.search(text, found.end())
        text = text[: found.start()] + (text[after.start() :] if after is not None else "")
    return text.strip()


def clean_topics(topics: Any) -> list[str]:
    """Return up to TOPICS topics, each once, as topic_name makes them."""
    found: list[str] = []
    for topic in topics if isinstance(topics, list) else []:
        name = topic_name(str(topic))
        if name and name not in found:
            found.append(name)
    return found[:TOPICS]


def topic_name(text: str) -> str:
    """Return `text` as a topic: lowercase words joined by dashes, at most TOPIC_CHARS long and cut after a whole
    word, without a little word such as "and" at its end.
    """
    words = [word.strip(".") for word in re.split(r"[^a-z0-9.]+", text.lower()) if word.strip(".")]
    kept: list[str] = []
    for word in words:
        if len("-".join([*kept, word])) > TOPIC_CHARS:
            break
        kept.append(word)
    while len(kept) > 1 and kept[-1] in STOPWORDS:
        kept.pop()
    return "-".join(kept) if kept else (words[0][:TOPIC_CHARS] if words else "")


def event_in(page: Page) -> dict[str, Any] | None:
    """Return the event that `page`, an answer of Indico's export, holds: None when it holds none, as for an event
    that its asker may not see.
    """
    try:
        results = json.loads(page.text()).get("results")
    except (ValueError, AttributeError):
        return None
    return results[0] if isinstance(results, list) and results and isinstance(results[0], dict) else None


def import_said(found: dict[str, Any]) -> str:
    """Return what an import of an event of Indico adds, `found` as add_event returns it under import, in words."""
    left = found.get("left_out") or []
    said = (
        f"Adding {found.get('adding', 0)} file(s) of the {found.get('talks', 0)} talks of {found.get('title') or 'event'} "
        f"{found.get('event', '')} in the background, each with the talk's title, speakers and year: they come into the "
        "knowledge base one by one."
    )
    if found.get("there"):
        said += f" {found['there']} there already."
    if left:
        said += f" Left out: {'; '.join(left[:8])}{f'; and {len(left) - 8} more' if len(left) > 8 else ''}."
    return said
