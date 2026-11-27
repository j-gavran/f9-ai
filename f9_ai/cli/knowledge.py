"""`f9-ai knowledge`: search, read and keep F9 AI's knowledge base, through its daemon."""

import argparse
import base64
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from f9_ai.config import Config
from f9_ai.swarm.client import HubError
from f9_ai.swarm.knowledge import RECORDS, SORTS, added_by, arxiv_id, clean_topics, import_said
from f9_ai.swarm.link import DaemonLink, user_token


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `knowledge` and its actions to `commands`."""
    knowledge = commands.add_parser(
        "knowledge",
        help="search, read and keep F9 AI's knowledge base: papers with their TeX, web pages and PDFs",
    )
    actions = knowledge.add_subparsers(dest="knowledge_command", required=True)
    search = actions.add_parser("search", parents=[common], help="find documents by their words and by their meaning")
    search.add_argument("query")
    search.add_argument("-k", type=int, default=8, help="how many documents (default 8)")
    search.add_argument("--topic", default="", help="only the documents of this topic")
    listing = actions.add_parser("list", parents=[common], help="every document, the latest added first")
    listing.add_argument(
        "--sort", choices=list(SORTS), default="added", help="by what (default added, the latest first)"
    )
    listing.add_argument("--topic", default="", help="only the documents of this topic")
    show = actions.add_parser(
        "show", parents=[common], help="a document: its summary, files and connections, or one file"
    )
    show.add_argument("document")
    show.add_argument("--file", default="", help="a file of the document, such as text.md or source/main.tex")
    show.add_argument("--offset", type=int, default=0, help="the character to read from")
    add = actions.add_parser(
        "add",
        parents=[common],
        help="add an arXiv paper, a DOI, a web page or a PDF by its address, or a file of yours",
    )
    add.add_argument(
        "source",
        nargs="?",
        default="",
        help="an arXiv id or link, a DOI, or a web address; with --file, where it links",
    )
    add.add_argument(
        "--file",
        type=Path,
        help="a file of yours: a PDF, a web page, TeX, text, or one Docling reads, such as a DOCX or an image; with "
        "a DOI, the paper of that DOI, such as one its site keeps behind a bot check. Added again under its name, it "
        "replaces its document, which keeps its summary and topics",
    )
    add.add_argument("--title", default="", help="the title of the file")
    add.add_argument("--topics", default="", help="topics to file it under, separated by commas")
    edit = actions.add_parser(
        "edit",
        parents=[common],
        help="correct a document's title, authors or date, such as a title its source gave wrong",
    )
    edit.add_argument("document")
    edit.add_argument("--title", help="its title, as the document gives it")
    edit.add_argument("--authors", help="its authors, separated by semicolons, each as First Last; '' for none")
    edit.add_argument("--date", help="its day such as 2026-11-19, its month or its year; '' for none")
    edit.add_argument("--reason", required=True, help="why, such as where the right title comes from")
    remove = actions.add_parser("remove", parents=[common], help="move a document to the trash of the knowledge base")
    remove.add_argument("document")
    remove.add_argument("--reason", required=True, help="why it goes")
    imports = actions.add_parser(
        "import",
        parents=[common],
        help="add every paper of a BibTeX file, by its eprint or else its DOI, or of a file of sources, one per line",
    )
    imports.add_argument("file", type=Path)
    imports.add_argument("--again", action="store_true", help="fetch again the papers there already")
    imports.add_argument(
        "--topics",
        type=Path,
        help="the TeX of a review that cites them, such as a living review: each paper is filed under the sections "
        "that cite it, those there already too",
    )
    imports.add_argument(
        "--replace-topics",
        action="store_true",
        help="with --topics, the review's topics replace those the papers have, such as topics of an earlier filing",
    )
    arxiv = actions.add_parser("arxiv", parents=[common], help="search arXiv, such as 'abs:charm AND cat:hep-ex'")
    arxiv.add_argument("query")
    arxiv.add_argument("--max", type=int, default=10, help="how many papers (default 10)")


def _print(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def main(args: argparse.Namespace, config: Config) -> int:
    """Run `knowledge` and return the exit code."""
    link = DaemonLink.of(config)
    try:
        token = user_token(config)
        return _act(args, link, token)
    except (HubError, OSError) as e:
        sys.stderr.write(f"{e}\n")
        return 1
    finally:
        link.close()


def _act(args: argparse.Namespace, link: DaemonLink, token: str) -> int:
    """Do the action of `args` through `link` with your `token`."""
    action = args.knowledge_command
    if action == "search":
        found = link.call("GET", f"/api/knowledge/search?{_query(q=args.query, k=args.k, topic=args.topic)}", token)
        for document in found:
            when = document.get("date") or document["year"]
            year = f" {when}" if when else ""
            _print(f"{document['id']}{year} [{document['kind']}] {document['title']}")
            _print(f"    {document['passage']}")
        if not found:
            _print("Nothing in the knowledge base matches.")
    elif action == "list":
        found = link.call("GET", f"/api/knowledge/documents?{_query(sort=args.sort, topic=args.topic)}", token)
        for document in found["documents"]:
            line = f" — {document['line']}" if document["line"] else ""
            who = document["user"] or document["added_by"] or "?"
            when = document.get("date") or document["year"]
            _print(f"{document['id']}  {when:<10}  {document['kind']:<6} {who:<8} {document['title']}{line}")
        if not found["documents"]:
            _print(f"No document has topic {args.topic}." if args.topic else "The knowledge base is empty.")
    elif action == "show":
        if args.file:
            path = f"/api/knowledge/documents/{args.document}/file?{_query(file=args.file, offset=args.offset)}"
            _print(link.call("GET", path, token))
        else:
            _show(link.call("GET", f"/api/knowledge/documents/{args.document}", token))
    elif action == "add":
        topics = [topic.strip() for topic in args.topics.split(",") if topic.strip()]
        data: dict[str, Any] = {"source": args.source, "title": args.title, "topics": topics}
        if args.file is not None:
            data["content"] = base64.b64encode(args.file.read_bytes()).decode()
            data["filename"] = args.file.name
        found = link.call("POST", "/api/knowledge/documents", token, data, timeout=300)
        _print(
            import_said(found["import"])
            if "import" in found
            else f"Kept {found['id']}: {found['title']}, in {found['folder']}"
        )
    elif action == "edit":
        changes: dict[str, Any] = {
            key: getattr(args, key) for key in ("title", "date") if getattr(args, key) is not None
        }
        if args.authors is not None:
            changes["authors"] = [name.strip() for name in args.authors.split(";") if name.strip()]
        found = link.call(
            "POST", f"/api/knowledge/documents/{args.document}/edit", token, {**changes, "reason": args.reason}
        )
        _show(found)
    elif action == "remove":
        _print(link.call("POST", f"/api/knowledge/documents/{args.document}/remove", token, {"reason": args.reason}))
    elif action == "import":
        review = args.topics.read_text(errors="replace") if args.topics is not None else ""
        return _import(link, token, args.file.read_text(errors="replace"), args.again, review, args.replace_topics)
    elif action == "arxiv":
        found = link.call("GET", f"/api/knowledge/arxiv?{_query(q=args.query, max=args.max)}", token, timeout=120)
        for paper in found:
            have = "  [in the knowledge base]" if paper["in_base"] else ""
            _print(f"arXiv:{paper['id']} ({paper['year']}) {paper['title']}{have}")
    return 0


def sources_of(text: str) -> dict[str, list[str]]:
    """Return the sources that `text` names, each once, with the BibTeX keys that name it: of BibTeX, each entry's
    arXiv eprint, else its DOI; else each line that is not blank nor a # comment.
    """
    found: dict[str, list[str]] = {}
    if re.search(r"(?m)^@\w+\s*[{(]", text):
        for entry in re.split(r"(?m)^@", text)[1:]:
            key = re.match(r"\w+\s*[{(]\s*([^,\s]+)\s*,", entry)
            eprint = re.search(r"\beprint\s*=\s*[{\"]\s*([^}\"]+?)\s*[}\"]", entry, re.IGNORECASE)
            doi = re.search(r"\bdoi\s*=\s*[{\"]\s*([^}\"]+?)\s*[}\"]", entry, re.IGNORECASE)
            if eprint is not None and arxiv_id(eprint.group(1)) is not None:
                source = eprint.group(1)
            elif doi is not None:
                source = f"doi:{doi.group(1)}"
            else:
                continue
            found.setdefault(source, []).extend([key.group(1)] if key else [])
    else:
        for line in text.splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                found.setdefault(line.strip(), [])
    return found


# What a review is made of, for the topics of what it cites: its headings, its lists and their items, its citations.
REVIEW_PARTS = re.compile(
    r"(?P<comment>(?<!\\)%[^\n]*)"
    r"|\\(?P<level>section|subsection|subsubsection|paragraph)\*?\{(?P<heading>(?:[^{}]|\{[^{}]*\})*)\}"
    r"|\\begin\{(?:itemize|enumerate|description)\}(?P<open>)"
    r"|\\end\{(?:itemize|enumerate|description)\}(?P<close>)"
    r"|\\item\b(?P<item>)"
    r"|\\cite[pt]?\*?(?:\[[^\]]*\])*\{(?P<keys>[^}]*)\}"
)
LEVELS = ("section", "subsection", "subsubsection", "paragraph")
LABEL_WORDS = 12  # of the label of an item or a heading, at most
# Headings under which a review cites without filing what it cites.
NO_TOPIC = frozenset(
    "introduction conclusion conclusions summary outlook acknowledgements acknowledgments references".split()
)


def review_topics(tex: str) -> dict[str, list[str]]:
    """Return the topics of what the TeX of review `tex` cites, by BibTeX key: where a key is cited, the label of
    the item that cites it, its text before the citation, or else of the closest item or heading around it that has
    one, such as `\\item \\textbf{Jet images}~\\cite{a,b}`.
    """
    headings: list[str] = []  # the open headings, by their level
    items: list[str] = []  # the label of the item open in each list
    found: dict[str, list[str]] = {}
    for part in REVIEW_PARTS.finditer(tex):
        if part.group("level"):
            level = LEVELS.index(part.group("level"))
            headings = [*headings[:level], *[""] * (level - len(headings)), tex_label(part.group("heading"))]
        elif part.group("open") is not None:
            items.append("")
        elif part.group("close") is not None and items:
            items.pop()
        elif part.group("item") is not None and items:
            rest = tex[part.end() :]
            end = re.search(r"\\cite|\\item\b|\\begin\{|\\end\{|\n\s*\n", rest)
            items[-1] = tex_label(rest[: end.start() if end else len(rest)])
        elif part.group("keys") is not None:
            labels = [label for label in [*headings, *items] if label and label.lower() not in NO_TOPIC]
            if labels:
                for key in part.group("keys").split(","):
                    if key.strip() and labels[-1] not in found.setdefault(key.strip(), []):
                        found[key.strip()].append(labels[-1])
    return found


def tex_label(text: str) -> str:
    """Return the words of a bit of TeX, such as `\\textbf{$H\\rightarrow b\\bar{b}$}`: H to bb; nothing when it
    is longer than LABEL_WORDS words, a sentence rather than a label.
    """
    text = re.sub(r"(?<!\\)%[^\n]*", " ", text)
    arrow = re.compile(r"\\(?:rightarrow|to)(?![a-zA-Z])")
    text = re.sub(r"\$([^$]*)\$", lambda math: arrow.sub("\u2192", math.group(1)).replace(" ", ""), text)
    for _ in range(3):  # \\textbf{\\emph{...}}: the words of a command, without it, from the inside out
        text = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?\{([^{}]*)\}", r"\1", text)
    text = re.sub(r"\\[a-zA-Z]+\*?", " ", text).replace("\u2192", " to ")
    words = re.sub(r"[{}~$\\]", " ", re.sub(r"[`']", "", text)).split()
    return " ".join(words).strip(" :.,;") if len(words) <= LABEL_WORDS else ""


def _import(link: DaemonLink, token: str, text: str, again: bool, review: str = "", replace: bool = False) -> int:
    """Add the papers that `text` names, those there already skipped unless `again`: their arXiv records asked
    for ahead, RECORDS at a time, then each paper. With the TeX of a `review` that cites them, each paper is filed
    under the topics the review gives it, those there already too, or the review's alone if `replace`. Return 1 when
    one could not be added.
    """
    sources = sources_of(text)
    cited = review_topics(review)
    topics = {
        source: clean_topics([topic for key in keys for topic in cited.get(key, [])])
        for source, keys in sources.items()
    }
    rows = link.call("GET", "/api/knowledge/documents", token)["documents"]
    have = {row["id"]: row for row in rows} | {f"doi:{row['doi']}": row for row in rows if row.get("doi")}

    def there(source: str) -> dict[str, Any] | None:
        paper = arxiv_id(source)
        return have.get(f"arxiv-{paper[0].replace('/', '_')}" if paper else source.lower())

    todo = [source for source in sources if again or there(source) is None]
    _print(f"{len(sources)} sources: {len(sources) - len(todo)} in the knowledge base already, {len(todo)} to add.")
    filed = 0
    for source in sources:
        row = there(source)
        if source in todo or row is None or not topics[source]:  # a paper the review does not file keeps its topics
            continue
        if (set(topics[source]) != set(row["topics"])) if replace else not set(topics[source]) <= set(row["topics"]):
            data = {"topics": topics[source], "replace": replace}
            link.call("POST", f"/api/knowledge/documents/{row['id']}/topics", token, data)
            filed += 1
    if filed:
        _print(f"Filed {filed} of the papers there already under the review's topics.")
    papers = [source for source in todo if arxiv_id(source) is not None]
    for start in range(0, len(papers), RECORDS):
        link.call("POST", "/api/knowledge/prefetch", token, {"arxiv": papers[start : start + RECORDS]}, timeout=600)
    failed = 0
    for number, source in enumerate(todo, 1):
        started = time.monotonic()
        try:
            data = {"source": source, "topics": topics[source]}
            found = link.call("POST", "/api/knowledge/documents", token, data, timeout=600)
            _print(f"[{number}/{len(todo)}] {found['id']}: {found['title'][:90]} ({time.monotonic() - started:.0f} s)")
        except HubError as e:
            failed += 1
            _print(f"[{number}/{len(todo)}] {source}: {e}")
    _print(f"Added {len(todo) - failed} of {len(todo)}; {failed} could not be added.")
    return 1 if failed else 0


def _show(document: dict[str, Any]) -> None:
    """Print `document`: its title, where it came from, its summary, files and connections."""
    _print(f"{document['id']} [{document.get('kind', '')}] {document.get('title', '')}")
    for key in ("authors", "year", "date", "journal", "url", "source", "folder"):
        value = document.get(key)
        if value:
            _print(f"{key + ':':<9}{', '.join(value) if isinstance(value, list) else value}")
    _print(f"{'added:':<9}by {added_by(document)}")
    if document.get("abstract"):
        _print(f"\nAbstract: {document['abstract']}")
    if document.get("summary_old"):
        _print("\nIts summary is of an earlier version of it: the librarian writes it anew.")
    _print(f"\n{document['summary'].strip()}" if document.get("summary") else "\nNo summary yet.")
    _print("\nFiles: " + ", ".join(entry["path"] for entry in document.get("files", [])))
    for link in document.get("links", []):
        score = f" ({link['score']:.2f})" if "score" in link else ""
        _print(f"  {link['kind']:<8} {link['id']}  {link['title']}{score}")


def _query(**params: Any) -> str:
    """Return `params` as the query of a URL."""
    return urlencode(params)
