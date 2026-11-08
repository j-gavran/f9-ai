"""`f9-swarm knowledge`: search, read and keep the swarm's knowledge base, through its daemon."""

import argparse
import base64
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from f9_swarm.config import Config
from f9_swarm.swarm.client import HubError
from f9_swarm.swarm.link import DaemonLink, user_token


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `knowledge` and its actions to `commands`."""
    knowledge = commands.add_parser(
        "knowledge",
        help="search, read and keep the swarm's knowledge base: papers with their TeX, web pages, PDFs and notes",
    )
    actions = knowledge.add_subparsers(dest="knowledge_command", required=True)
    search = actions.add_parser("search", parents=[common], help="find documents by their words and by their meaning")
    search.add_argument("query")
    search.add_argument("-k", type=int, default=8, help="how many documents (default 8)")
    actions.add_parser("list", parents=[common], help="every document, the latest added first")
    show = actions.add_parser(
        "show", parents=[common], help="a document: its summary, files and connections, or one file"
    )
    show.add_argument("document")
    show.add_argument("--file", default="", help="a file of the document, such as text.md or source/main.tex")
    show.add_argument("--offset", type=int, default=0, help="the character to read from")
    add = actions.add_parser(
        "add",
        parents=[common],
        help="add an arXiv paper, a DOI, a web page or a PDF by its address, a note, or a file of yours",
    )
    add.add_argument("source", nargs="?", default="", help="an arXiv id or link, a DOI, or a web address")
    add.add_argument("--file", type=Path, help="a file of yours: a PDF, a web page, TeX or text")
    add.add_argument("--title", default="", help="the title of a note or a file")
    add.add_argument("--note", default="", help="the text of a note, with --title")
    remove = actions.add_parser("remove", parents=[common], help="move a document to the trash of the knowledge base")
    remove.add_argument("document")
    remove.add_argument("--reason", required=True, help="why it goes")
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
        found = link.call("GET", f"/api/knowledge/search?{_query(q=args.query, k=args.k)}", token)
        for document in found:
            year = f" {document['year']}" if document["year"] else ""
            _print(f"{document['id']}{year} [{document['kind']}] {document['title']}")
            _print(f"    {document['passage']}")
        if not found:
            _print("Nothing in the knowledge base matches.")
    elif action == "list":
        found = link.call("GET", "/api/knowledge/documents", token)
        for document in found:
            line = f" — {document['line']}" if document["line"] else ""
            _print(f"{document['id']}  {document['year'] or '    '}  {document['kind']:<6} {document['title']}{line}")
        if not found:
            _print("The knowledge base is empty.")
    elif action == "show":
        if args.file:
            path = f"/api/knowledge/documents/{args.document}/file?{_query(file=args.file, offset=args.offset)}"
            _print(link.call("GET", path, token))
        else:
            _show(link.call("GET", f"/api/knowledge/documents/{args.document}", token))
    elif action == "add":
        data: dict[str, Any] = {"source": args.source, "title": args.title, "text": args.note}
        if args.file is not None:
            data["content"] = base64.b64encode(args.file.read_bytes()).decode()
            data["filename"] = args.file.name
        found = link.call("POST", "/api/knowledge/documents", token, data, timeout=300)
        _print(f"Kept {found['id']}: {found['title']}, in {found['folder']}")
    elif action == "remove":
        _print(link.call("POST", f"/api/knowledge/documents/{args.document}/remove", token, {"reason": args.reason}))
    elif action == "arxiv":
        found = link.call("GET", f"/api/knowledge/arxiv?{_query(q=args.query, max=args.max)}", token, timeout=120)
        for paper in found:
            have = "  [in the knowledge base]" if paper["in_base"] else ""
            _print(f"arXiv:{paper['id']} ({paper['year']}) {paper['title']}{have}")
    return 0


def _show(document: dict[str, Any]) -> None:
    """Print `document`: its title, where it came from, its summary, files and connections."""
    _print(f"{document['id']} [{document.get('kind', '')}] {document.get('title', '')}")
    for key in ("authors", "year", "journal", "url", "source", "folder"):
        value = document.get(key)
        if value:
            _print(f"{key + ':':<9}{', '.join(value) if isinstance(value, list) else value}")
    if document.get("abstract"):
        _print(f"\nAbstract: {document['abstract']}")
    _print(f"\n{document['summary'].strip()}" if document.get("summary") else "\nNo summary yet.")
    _print("\nFiles: " + ", ".join(entry["path"] for entry in document.get("files", [])))
    for link in document.get("links", []):
        _print(f"  {link['kind']:<8} {link['id']}  {link['title']}")


def _query(**params: Any) -> str:
    """Return `params` as the query of a URL."""
    return urlencode(params)
