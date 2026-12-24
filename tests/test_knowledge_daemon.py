import base64
import json
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx
import pypdfium2
import pytest
from test_daemon import ME, join, repository, sign_in, swarm, wait_for  # noqa: F401  the fixture
from test_knowledge import API, FORUM, MAIN, SOURCE, Fake, feed, png_bytes, tar, typed

from f9_ai.agents.runs import Run
from f9_ai.agents.tools import ToolsConfig
from f9_ai.cli import daemon as cli_daemon
from f9_ai.cli import knowledge as knowledge_cli
from f9_ai.cli import main as cli
from f9_ai.compute import embed as embed_module
from f9_ai.compute.hosts import HostUnavailable, LocalModel
from f9_ai.config import load_config
from f9_ai.swarm import daemon as daemon_module
from f9_ai.swarm import knowledge as knowledge_module
from f9_ai.swarm import member
from f9_ai.swarm import pool as pool_module
from f9_ai.swarm import runner as runner_module
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.indico import SPECS as INDICO_SPECS
from f9_ai.swarm.knowledge import Knowledge, Page
from f9_ai.swarm.link import DaemonLink
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.resources import YOUR_KNOWLEDGE_GUIDE, AssistantTools, ResourceTools
from f9_ai.swarm.runner import Runner
from f9_ai.swarm.services import Relayed
from f9_ai.swarm.tools import AGENT_TOOLS, KEEP_SPECS, KNOWLEDGE_GUIDE, TEXTS_HINT, SwarmTools


@pytest.fixture
def web():
    return Fake(
        {
            f"{API}?id_list=2401.00001": feed(("2401.00001v1", "Charm at the LHC", "We measure the charm coupling.")),
            SOURCE.format(id="2401.00001"): tar({"main.tex": MAIN}),
            f"{API}?search_query=ti%3Acharm&start=0&max_results=10&sortBy=relevance": feed(
                ("2401.00001v1", "Charm at the LHC", "x"), ("2501.00009v1", "More charm", "y")
            ),
            "https://root-forum.cern.ch/t/slow-draw/123": Page(
                "https://root-forum.cern.ch/t/slow-draw/123", "text/html", FORUM
            ),
        }
    )


@pytest.fixture
def base(swarm, tmp_path, web, monkeypatch):  # noqa: F811  the fixture of test_daemon
    """Return the running daemon of `swarm` with a knowledge base, and its URL."""
    daemon, config, url = swarm
    monkeypatch.setattr(knowledge_module, "ARXIV_GAP", 0.0)
    daemon.knowledge = Knowledge(tmp_path / "knowledge_base", tmp_path / "knowledge.db", web, daemon.owner_of)
    yield daemon, config, url
    daemon.knowledge.close()


def call(url, token, method, path, json=None, **params):
    answer = httpx.request(method, f"{url}{path}", params={"token": token, **params}, json=json, timeout=30)
    return answer.status_code, answer.json()


def test_a_user_keeps_and_reads_the_knowledge_base_through_the_daemon(base):
    daemon, _, url = base
    token = sign_in(daemon)
    status, found = call(url, token, "POST", "/api/knowledge/documents", {"source": "arXiv:2401.00001"})
    assert status == 200 and found["id"] == "arxiv-2401.00001" and found["added_by"] == ME
    status, page = call(
        url, token, "POST", "/api/knowledge/documents", {"source": "https://root-forum.cern.ch/t/slow-draw/123"}
    )
    assert status == 200 and page["kind"] == "web"
    rows = call(url, token, "GET", "/api/knowledge/documents")[1]["documents"]
    assert [row["id"] for row in rows] == [page["id"], found["id"]]
    status, hits = call(url, token, "GET", "/api/knowledge/search", q="TTree slow")
    assert status == 200 and hits[0]["id"] == page["id"]  # by words: no runner embeds the query here
    whole = daemon.knowledge.documents_dir / page["id"] / "text.md"
    assert whole.is_file() and hits[0]["path"] == str(whole)  # its whole text, for a client that reads it there
    assert call(url, token, "GET", "/api/knowledge/search", q="TTree slow", topic="nowhere") == (200, [])
    status, passages = call(url, token, "GET", f"/api/knowledge/documents/{page['id']}/find", q="SetCacheSize")
    assert status == 200 and "«SetCacheSize»" in passages[0]["snippet"] and passages[0]["offset"] is not None
    assert passages[0]["path"] == str(whole)
    status, error = call(url, token, "GET", f"/api/knowledge/documents/{page['id']}/find", q=" ")
    assert status == 400 and error["error"].startswith("Say what to find")
    status, graph = call(url, token, "GET", "/api/knowledge/graph")
    assert status == 200 and {node["id"] for node in graph["nodes"]} == {found["id"], page["id"]}
    part = {"docs": [found["id"], page["id"]]}
    assert call(url, token, "POST", "/api/knowledge/places", part) == (200, {"places": {}})  # no map of meaning yet
    status, text = call(url, token, "GET", f"/api/knowledge/documents/{found['id']}/file", file="source/main.tex")
    assert status == 200 and text.startswith("\\documentclass{article}")
    finding = f"/api/knowledge/documents/{found['id']}/find"
    status, lines = call(url, token, "GET", finding, q="DocumentClass", file="source/main.tex")  # that file's lines
    assert status == 200 and lines[0]["section"] == "line 1" and lines[0]["offset"] == 0
    assert call(url, token, "GET", finding, q="charm", file="text.md")[1][0]["section"] != "line 1"  # its passages
    status, error = call(url, token, "GET", finding, q="charm", file="../../INDEX.md")
    assert status == 400 and "has no file" in error["error"]
    figure = daemon.knowledge.documents_dir / found["id"] / "figures"
    figure.mkdir()
    (figure / "fit.png").write_bytes(b"\x89PNG fit")
    image = httpx.get(
        f"{url}/api/knowledge/documents/{found['id']}/raw", params={"token": token, "file": "figures/fit.png"}
    )
    assert (image.status_code, image.headers["content-type"], image.content) == (200, "image/png", b"\x89PNG fit")
    bad = httpx.get(f"{url}/api/knowledge/documents/{found['id']}/raw", params={"token": token, "file": "text.md"})
    assert bad.status_code == 400
    kept = httpx.get(f"{url}/api/knowledge/documents/{page['id']}/download", params={"token": token})
    assert (
        kept.status_code == 200
        and kept.content == (daemon.knowledge.documents_dir / page["id"] / "page.html").read_bytes()
    )
    assert kept.headers["content-disposition"].startswith('attachment; filename="TTree Draw is slow - ROOT Forum.html"')
    assert kept.headers["x-content-type-options"] == "nosniff"  # a page to save, never to run as the site
    daemon.knowledge.edit(page["id"], {"title": "Gr\u00f6\u00dfe der B\u00e4ume"}, "Its own words.", ME)
    named = httpx.get(f"{url}/api/knowledge/documents/{page['id']}/download", params={"token": token})
    assert named.headers["content-disposition"] == (  # a name in ASCII for any browser, and the whole one in UTF-8
        "attachment; filename=\"Gr__e der B_ume.html\"; filename*=UTF-8''Gr%C3%B6%C3%9Fe%20der%20B%C3%A4ume.html"
    )
    tex = httpx.get(f"{url}/api/knowledge/documents/{found['id']}/download", params={"token": token})
    assert tex.status_code == 400 and "keeps no file as it came" in tex.json()["error"]
    assert httpx.get(f"{url}/api/knowledge/documents/{page['id']}/download", params={"token": "no"}).status_code == 403
    status, papers = call(url, token, "GET", "/api/knowledge/arxiv", q="ti:charm")
    assert status == 200 and [paper["in_base"] for paper in papers] == [True, False]
    status, error = call(url, token, "GET", "/api/knowledge/documents/arxiv-9999.99999")
    assert status == 400 and "no document" in error["error"]
    assert call(url, "not-a-token", "GET", "/api/knowledge/documents")[0] == 403


def test_every_agent_of_a_subforum_reads_and_keeps_it_for_the_subforums_owner(base, tmp_path):
    daemon, config, url = base
    token = sign_in(daemon)
    forum = join(daemon, config, token, repository(tmp_path / "proj"))
    hub = daemon.hubs[forum]
    researcher = hub.crew.hire("admin", "researcher", "claude")
    keeper = hub.board.token(researcher)
    assert call(url, keeper, "GET", "/api/knowledge/search", q="charm")[0] == 200
    assert call(url, keeper, "GET", "/api/knowledge/arxiv", q="ti:charm")[0] == 200
    assert call(url, keeper, "POST", "/api/knowledge/prefetch", {"arxiv": ["2401.00001"]})[0] == 200
    status, found = call(url, keeper, "POST", "/api/knowledge/documents", {"source": "2401.00001"})
    assert status == 200 and (found["added_by"], found["added_in"], found["user"]) == (researcher, forum, ME)
    summary = {"summary": "Charm is measured.", "conclusions": "- 1.2 times the SM.", "topics": []}
    status, kept = call(url, keeper, "POST", f"/api/knowledge/documents/{found['id']}/summary", summary)
    assert status == 200 and kept["topics"] == []  # no topic is no fault: as many as fit it
    summary["topics"] = ["charm", "lhc", "yukawa"]
    status, kept = call(url, keeper, "POST", f"/api/knowledge/documents/{found['id']}/summary", summary)
    assert status == 200 and kept["topics"] == ["charm", "lhc", "yukawa"]
    assert f"_By {researcher} in {forum}" in kept["summary"]
    status, tagged = call(url, keeper, "POST", f"/api/knowledge/documents/{found['id']}/topics", {"topics": ["Top"]})
    assert status == 200 and tagged == {"topics": ["charm", "lhc", "yukawa", "top"]}
    replaced = {"topics": ["Top", "charm"], "replace": True}
    assert call(url, keeper, "POST", f"/api/knowledge/documents/{found['id']}/topics", replaced)[1] == {
        "topics": ["top", "charm"]
    }
    status, said = call(url, keeper, "POST", f"/api/knowledge/documents/{found['id']}/remove", {"reason": "A test."})
    assert status == 200 and said.startswith(f"{found['id']} went to .trash/")


def test_a_users_subagent_searches_arxiv_and_keeps_nothing(base, monkeypatch):
    daemon, _, url = base
    subagent = SimpleNamespace(user=ME, id="a1")
    monkeypatch.setattr(daemon.subagents, "of_token", lambda token: subagent if token == "sub-1" else None)  # noqa: S105  a test's
    status, papers = call(url, "sub-1", "GET", "/api/knowledge/arxiv", q="ti:charm")
    assert status == 200 and [paper["id"] for paper in papers] == ["2401.00001", "2501.00009"]
    status, error = call(url, "sub-1", "POST", "/api/knowledge/documents", {"source": "2401.00001"})
    assert status == 403 and error["error"] == f"subagent a1 of {ME} may not use knowledge_add."


def test_the_daemon_serves_katex_for_the_math_of_the_knowledge_base(base):
    _, _, url = base
    script = httpx.get(f"{url}/katex/katex.min.js", timeout=30)
    assert script.status_code == 200 and script.headers["content-type"] == "text/javascript"
    assert "max-age" in script.headers["cache-control"]  # the browser keeps it: no token needed, nothing private
    font = httpx.get(f"{url}/katex/fonts/KaTeX_Main-Regular.woff2", timeout=30)
    assert font.status_code == 200 and font.headers["content-type"] == "font/woff2"
    for path in ("/katex/LICENSE", "/katex/README", "/katex", "/katex/fonts/none.woff2"):
        assert httpx.get(f"{url}{path}", timeout=30).status_code == 404, path  # its kinds of file alone
    page = httpx.get(f"{url}/", timeout=30).text
    assert '<script src="/katex/katex.min.js"></script>' in page


def test_the_list_comes_in_pages_and_the_documents_get_topics_through_the_daemon(base, monkeypatch):
    daemon, _, url = base
    token = sign_in(daemon)
    data = {"source": "arXiv:2401.00001", "topics": ["Charm tagging"]}
    status, found = call(url, token, "POST", "/api/knowledge/documents", data)
    assert status == 200 and found["topics"] == ["charm-tagging"]
    call(
        url,
        token,
        "POST",
        "/api/knowledge/documents",
        {"source": "", "title": "A plan", "content": typed("Charm first."), "filename": "plan.md"},
    )
    status, page = call(url, token, "GET", "/api/knowledge/documents", sort="title", per=1, page=2)
    assert status == 200 and (page["total"], page["pages"], page["page"], page["sort"], page["order"]) == (
        2, 2, 2, "title", "asc",
    )  # fmt: skip
    assert [row["title"] for row in page["documents"]] == ["Charm at the LHC"]
    status, page = call(url, token, "GET", "/api/knowledge/documents", topic="charm-tagging")
    assert [row["id"] for row in page["documents"]] == [found["id"]]
    status, tagged = call(url, token, "POST", f"/api/knowledge/documents/{found['id']}/topics", {"topics": ["LHC"]})
    assert status == 200 and tagged == {"topics": ["charm-tagging", "lhc"]}
    assert call(url, token, "GET", "/api/knowledge/topics")[1] == [
        {"topic": "charm-tagging", "documents": 1}, {"topic": "lhc", "documents": 1},
    ]  # fmt: skip
    status, error = call(url, token, "GET", "/api/knowledge/documents", sort="authors")
    assert status == 400 and error["error"].startswith("Sort by date")
    # A long answer goes compressed to a client that takes gzip, and as it is to one that does not.
    monkeypatch.setattr(daemon_module, "GZIP_BYTES", 100)
    packed = httpx.get(f"{url}/api/knowledge/graph", params={"token": token}, headers={"Accept-Encoding": "gzip"})
    assert packed.headers["content-encoding"] == "gzip" and len(packed.json()["nodes"]) == 4
    plain = httpx.get(f"{url}/api/knowledge/graph", params={"token": token}, headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.json() == packed.json()
    assert int(packed.headers["content-length"]) < int(plain.headers["content-length"])


def test_every_agent_of_a_subforum_has_the_tools_that_keep_the_knowledge_base():
    assert set(KEEP_SPECS) <= set(AGENT_TOOLS) and "knowledge_search" in AGENT_TOOLS
    names = {schema["function"]["name"] for schema in SwarmTools(None, "none", ToolsConfig(), None, {}).schemas()}
    assert {"knowledge_search", "knowledge_read", "knowledge_add", "knowledge_remove", "arxiv_search"} <= names


def test_a_claude_agent_reads_the_knowledge_base_and_calls_the_tools_that_keep_it(config_file, tmp_path, monkeypatch):
    sessions = []

    class Session:
        def __init__(self, claude, model, effort, options, before_turn=None):
            sessions.append(options)

        def execute(self, run, store):
            return "Done."

    monkeypatch.setattr(member, "ClaudeSession", Session)
    (tmp_path / "knowledge_base").mkdir()
    config = load_config(config_file(swarm={"knowledge_dir": str(tmp_path / "knowledge_base")}))
    (tmp_path / "logs").mkdir()
    task = {"id": 3}
    client = SimpleNamespace(  # the session never starts
        token="not-a-token",  # noqa: S106
        get=lambda path: {},
        post=lambda path, data: {"kept": True},  # the tools it has, for the website
    )
    member.claude_session(
        config,
        config.model("claude"),
        None,
        tmp_path,
        client,
        task,
        Run.new("Work.", "full", tmp_path, "Work."),
        None,
        None,
        "Work.",
    )
    assert {"mcp__swarm__knowledge_add", "mcp__swarm__knowledge_summarize", "mcp__swarm__knowledge_search"} <= set(
        sessions[0].mcp_tools
    )
    assert sessions[0].write_dirs == []  # it reads the knowledge base as any file, and never writes in it


def test_a_search_keeps_to_its_filters_and_a_reranking_model_of_the_config_orders_it(base, monkeypatch):
    daemon, _, url = base
    token = sign_in(daemon)
    paper = call(url, token, "POST", "/api/knowledge/documents", {"source": "2401.00001"})[1]["id"]
    forum = {"source": "https://root-forum.cern.ch/t/slow-draw/123"}
    page = call(url, token, "POST", "/api/knowledge/documents", forum)[1]["id"]
    assert [hit["id"] for hit in call(url, token, "GET", "/api/knowledge/search", kind="web")[1]] == [page]
    status, error = call(url, token, "GET", "/api/knowledge/search", q="charm", since="soon")
    assert status == 400 and error["error"].startswith("since soon is no date")
    scored = []

    def rerank(query, texts):
        scored.append(query)
        return [float(text.startswith("TTree")) for text in texts]

    monkeypatch.setattr(daemon.pool, "rerank", rerank)
    call(url, token, "GET", "/api/knowledge/search", q="charm TTree")
    assert scored == []  # no reranking model in the config
    monkeypatch.setattr(embed_module, "LocalModel", SimpleNamespace)
    reranker = SimpleNamespace(kind="rerank", name="reranker", backend="local")  # as the pool lists it, too
    monkeypatch.setitem(daemon.config.models, "reranker", reranker)
    hits = call(url, token, "GET", "/api/knowledge/search", q="charm TTree")[1]
    assert [hit["id"] for hit in hits] == [page, paper] and scored == ["charm TTree"]


def test_the_daemon_embeds_the_passages_after_the_board_and_searches_by_meaning(base, monkeypatch):
    daemon, _, url = base
    token = sign_in(daemon)
    call(url, token, "POST", "/api/knowledge/documents", {"source": "2401.00001"})
    asked = []

    def embed(texts, query=False, timeout=0.0, bulk=False):
        asked.append((len(texts), query))
        return [struct.pack("3f", 1.0, 0.0, 0.0) for _ in texts]

    monkeypatch.setattr(daemon.pool, "embed", embed)
    for _ in range(20):  # a batch a round: a few rounds embed them all
        daemon.embed_round("embedder")
    assert daemon.knowledge.unembedded(1) == [] and asked and not any(query for _, query in asked)
    status, hits = call(url, token, "GET", "/api/knowledge/search", q="anything at all")
    assert status == 200 and hits[0]["id"] == "arxiv-2401.00001"  # by meaning: no word matches
    assert asked[-1] == (1, True)
    assert daemon.map_round() == 1 and daemon.map_round() == 0  # the map of meaning, drawn once until a head changes
    status, graph = call(url, token, "GET", "/api/knowledge/graph")
    assert status == 200 and [node["place"] for node in graph["nodes"] if node["kind"] != "topic"] == [[0.0, 0.0]]

    def fails(vectors, start):
        raise RuntimeError("the drawing failed: no room")

    monkeypatch.setattr(knowledge_module.layout, "run", fails)
    daemon.knowledge._db.execute("DELETE FROM meta WHERE key = 'map'")  # as if a head changed
    assert daemon.map_round() == 0  # the next look tries again, and the map before stays
    assert call(url, token, "GET", "/api/knowledge/graph")[1]["nodes"][0]["place"] == [0.0, 0.0]
    # The rule of what is embedded changes: at the next start the documents it changes are indexed anew, their
    # heads embed again, and once they did, the documents close in meaning are found again.
    knowledge = daemon.knowledge
    knowledge._db.execute("UPDATE meta SET value = 'a rule of before' WHERE key = 'head_rule'")
    knowledge._db.execute("UPDATE chunks SET text = text || ? WHERE rowid IN (SELECT head FROM documents)", ("\n\nA.",))
    daemon.keep_knowledge()
    rule = "SELECT value FROM meta WHERE key = 'neighbours'"
    assert len(daemon.knowledge.unembedded(10)) == 1 and daemon.knowledge._db.execute(rule).fetchone() is None
    daemon.embed_round("embedder")
    assert daemon.knowledge.unembedded(1) == [] and daemon.knowledge._db.execute(rule).fetchone() is not None


def test_the_knowledge_commands_search_show_add_and_remove(base, capsys, monkeypatch, tmp_path):
    daemon, _, _ = base
    monkeypatch.setattr(cli_daemon, "start_runner", lambda config, config_file: True)
    options = ["--config", str(daemon.config_file)]
    assert cli.main(["login", *options]) == 0
    capsys.readouterr()
    assert cli.main(["knowledge", "add", "2401.00001", *options]) == 0
    assert capsys.readouterr().out.startswith("Kept arxiv-2401.00001: Charm at the LHC, in ")
    (tmp_path / "plan.md").write_text("Start from [[arxiv-2401.00001]].")
    assert cli.main(["knowledge", "add", "--file", str(tmp_path / "plan.md"), "--title", "Plan", *options]) == 0
    capsys.readouterr()
    assert cli.main(["knowledge", "list", *options]) == 0
    listed = capsys.readouterr().out.splitlines()
    assert listed[1].startswith(f"arxiv-2401.00001  2024        arxiv  {ME:<8} Charm at the LHC")
    assert cli.main(["knowledge", "search", "charm coupling", *options]) == 0
    assert "arxiv-2401.00001 2024 [arxiv] Charm at the LHC" in capsys.readouterr().out
    assert cli.main(["knowledge", "search", "charm coupling", "--topic", "nowhere", *options]) == 0
    assert capsys.readouterr().out.strip() == "Nothing in the knowledge base matches."
    assert cli.main(["knowledge", "show", "arxiv-2401.00001", *options]) == 0
    shown = capsys.readouterr().out
    assert "No summary yet." in shown and "source/main.tex" in shown and "  cited by file-plan-" in shown  # by the file
    assert cli.main(["knowledge", "arxiv", "ti:charm", *options]) == 0
    assert "arXiv:2401.00001 (2024) Charm at the LHC  [in the knowledge base]" in capsys.readouterr().out
    assert cli.main(["knowledge", "remove", "arxiv-2401.00001", "--reason", "A test.", *options]) == 0
    assert "went to .trash/" in capsys.readouterr().out
    assert cli.main(["knowledge", "show", "arxiv-2401.00001", *options]) == 1
    assert "no document" in capsys.readouterr().err


def test_the_import_adds_the_papers_of_a_bibtex_file_and_skips_those_there(base, tmp_path, capsys, monkeypatch, web):
    daemon, _, _ = base
    monkeypatch.setattr(cli_daemon, "start_runner", lambda config, config_file: True)
    options = ["--config", str(daemon.config_file)]
    assert cli.main(["login", *options]) == 0
    capsys.readouterr()
    web.pages[f"{API}?id_list=2401.00001%2C2511.99999&max_results=2"] = feed(("2401.00001v1", "Charm at the LHC", "x"))
    bib = tmp_path / "papers.bib"
    bib.write_text(
        '@article{a, eprint = {2401.00001}, doi = {10.1/a}}\n@article{b, eprint = "2511.99999"}\n'
        "@article{c, doi = {10.9/x}}\n@misc{d, title = {No source}}\n@article{e, eprint = {2401.00001}}\n"
    )
    assert cli.main(["knowledge", "import", str(bib), *options]) == 1  # some could not be added
    out = capsys.readouterr().out
    assert out.startswith("3 sources: 0 in the knowledge base already, 3 to add.")
    assert "[1/3] arxiv-2401.00001: Charm at the LHC" in out and "Added 1 of 3; 2 could not be added." in out
    assert cli.main(["knowledge", "import", str(bib), *options]) == 1
    assert capsys.readouterr().out.startswith("3 sources: 1 in the knowledge base already, 2 to add.")
    review = tmp_path / "review.tex"
    review.write_text(
        "\\begin{itemize}\n\\item \\textbf{Classification}\n  \\begin{itemize}\n"
        "  \\item \\textbf{$H\\rightarrow b\\bar{b}$}~\\cite{a,c}\n  \\item \\textbf{Jet images}~\\cite{e} % \\cite{b}\n"
        "  \\end{itemize}\n\\end{itemize}\n"
    )
    assert cli.main(["knowledge", "import", str(bib), "--topics", str(review), *options]) == 1
    out = capsys.readouterr().out
    assert "Filed 1 of the papers there already under the review's topics." in out  # the paper of a and e
    assert daemon.knowledge.get("arxiv-2401.00001")["topics"] == ["h-to-bb", "jet-images"]
    assert cli.main(["knowledge", "import", str(bib), "--topics", str(review), *options]) == 1
    assert "Filed" not in capsys.readouterr().out  # filed already
    assert cli.main(["knowledge", "list", "--topic", "jet-images", *options]) == 0
    assert capsys.readouterr().out.startswith(f"arxiv-2401.00001  2024        arxiv  {ME:<8} Charm at the LHC")
    assert knowledge_cli.sources_of("@article{a, eprint = {2401.00001}}\n@article{e, eprint={2401.00001}}\n") == {
        "2401.00001": ["a", "e"],
    }
    assert knowledge_cli.sources_of("# papers\n2401.00001\n\nhttps://example.org/a\n") == {
        "2401.00001": [], "https://example.org/a": [],
    }  # fmt: skip


def test_a_review_files_what_it_cites_under_its_items_and_headings():
    tex = r"""
\section{Introduction}
As shown before~\cite{intro}.
\section{Methods}
\subsection{Graph networks}
GNNs~\cite{gnn1, gnn2}.
\begin{itemize}
\item \textbf{Classification}
  \begin{itemize}
  \item \textbf{$H\rightarrow b\bar{b}$}~\cite{hbb,gnn1}
  \item \textbf{top quark} tagging~\cite{top}
  \item~\cite{bare}
  % \item \textbf{Old}~\cite{old}
  \item This is a long sentence and surely no label of a list, with a citation in the end~\cite{long}
  \end{itemize}
\end{itemize}
\subsection{Simulation-based (`likelihood-free') inference}\cite{sbi}
\section{Conclusions}
As we saw~\cite{concl}.
"""
    assert knowledge_cli.review_topics(tex) == {
        "gnn1": ["Graph networks", "H to bb"], "gnn2": ["Graph networks"], "hbb": ["H to bb"],
        "top": ["top quark tagging"], "bare": ["Classification"], "long": ["Classification"],
        "sbi": ["Simulation-based (likelihood-free) inference"],
    }  # fmt: skip
    assert knowledge_cli.tex_label(r"\textbf{$W/Z$ tagging}") == "W/Z tagging"
    assert knowledge_cli.tex_label(r"\emph{\textbf{Nested}} words") == "Nested words"


def test_an_agent_reads_the_topics_of_a_document():
    found = {"id": "arxiv-1", "kind": "arxiv", "title": "Jets", "topics": ["graphs", "jet-images"], "folder": "/kb/x",
             "summary": "", "files": [], "links": []}  # fmt: skip
    client = SimpleNamespace(get=lambda path, **params: found)
    tools = SwarmTools(None, "none", ToolsConfig(), client, {})
    assert "\ntopics: graphs, jet-images\n" in tools.call("knowledge_read", '{"document": "arxiv-1"}')


def test_an_agent_searches_a_topic_and_finds_the_part_of_a_document_it_needs():
    asked = []
    hits = [{"id": "arxiv-1", "year": "2024", "date": "2024-03", "kind": "arxiv", "title": "Jets", "section": "Results",
             "topics": ["graphs", "jet-images", "gnn", "more"], "passage": "«jets» are tagged"}]  # fmt: skip
    passages = [
        {"section": "Results", "snippet": "x", "text": "The jets are tagged.", "offset": 120, "score": 0.03},
        {"section": "summary", "snippet": "y", "text": "In short.", "offset": None, "score": 0.02},
    ]

    def get(path, **params):
        asked.append((path, params))
        return passages if path.endswith("/find") else hits

    tools = SwarmTools(
        None, "none", ToolsConfig(), SimpleNamespace(get=get, post=lambda *posted: asked.append(posted)), {}
    )
    assert tools.call("knowledge_search", '{"query": "jets", "topic": "graphs"}') == (
        "arxiv-1 2024-03 [arxiv] Jets #graphs #jet-images #gnn (Results): «jets» are tagged"
    )
    filters = {"since": "", "until": "", "kind": "", "sort": ""}
    assert asked[-1] == ("/api/knowledge/search", {"q": "jets", "k": 8, "topic": "graphs", **filters})
    tools.call("knowledge_search", '{"kind": "talk", "since": "2026-11"}')  # no query: what they keep, the newest first
    assert asked[-1][1] == {"q": "", "k": 8, "topic": "", **filters, "kind": "talk", "since": "2026-11"}
    assert tools.call("knowledge_read", '{"document": "arxiv-1", "find": "tagging"}') == (
        "The passages of arxiv-1 that match, the best first:\n\n[1] Results, at offset 120 of text.md:\n"
        "The jets are tagged.\n\n[2] summary:\nIn short.\n\n"
        "Read on from a passage with knowledge_read, file text.md and its offset."
    )
    assert asked[-1] == ("/api/knowledge/documents/arxiv-1/find", {"q": "tagging"})
    assert tools.call("knowledge_read", '{"document": "arxiv-1", "file": "source/refs.bib", "find": "nemo"}') == (
        "The passages of source/refs.bib of arxiv-1 that match, the best first:\n\n"
        "[1] Results, at offset 120 of source/refs.bib:\nThe jets are tagged.\n\n[2] summary:\nIn short.\n\n"
        "Read on from a passage with knowledge_read, file source/refs.bib and its offset."
    )
    assert asked[-1] == ("/api/knowledge/documents/arxiv-1/find", {"q": "nemo", "file": "source/refs.bib"})
    path = "/base/documents/arxiv-1/text.md"
    for name, given in (("knowledge_read", {}), ("knowledge_tag", {"topics": ["x"]}),
                        ("knowledge_edit", {"title": "x", "reason": "x"}), ("knowledge_remove", {"reason": "x"})):  # fmt: skip
        assert tools.call(name, json.dumps({"document": path, **given})) == (  # a path: the address goes elsewhere
            "Error: No document /base/documents/arxiv-1/text.md: give its id, such as arxiv-2401.00001, as "
            "knowledge_search names it."
        )
    assert asked[-1][1] == {"q": "nemo", "file": "source/refs.bib"}  # none of them asked the daemon
    hits.clear()
    assert tools.call("knowledge_search", '{"query": "jets", "topic": "graphs"}') == (
        "Nothing in the knowledge base of topic graphs matches."
    )


def test_a_claude_session_reads_a_documents_whole_text_where_it_is():
    text = "/base/documents/arxiv-1/text.md"
    hits = [{"id": "arxiv-1", "year": "2024", "kind": "arxiv", "title": "Jets", "topics": [], "passage": "jets",
             "path": text},
            {"id": "web-2", "year": "", "kind": "web", "title": "Notes", "topics": [], "passage": "notes", "path": ""}]  # fmt: skip
    passages = [{"section": "Results", "snippet": "x", "text": "Tagged.", "offset": 120, "score": 0.03, "path": text}]
    files = [{"path": "summary.md", "bytes": 900}, {"path": "text.md", "bytes": 120000}]
    document = {"id": "arxiv-1", "kind": "arxiv", "title": "Jets", "user": "bob", "summary": "In short.",
                "folder": "/base/documents/arxiv-1", "files": files, "images": [], "links": []}  # fmt: skip

    def get(path, **params):
        if path.endswith("/find"):
            return passages
        return document if path.startswith("/api/knowledge/documents/") else hits

    tools = SwarmTools(None, "none", ToolsConfig(), SimpleNamespace(get=get), {})
    read = '{"document": "arxiv-1"}'
    assert "/base/" not in tools.call("knowledge_search", '{"query": "jets"}')  # a local agent's tools reach no further
    assert "read or grep" not in tools.call("knowledge_read", read)  # than its folder: it reads in pages
    tools.paths = True  # as the board's server of a Claude session has it
    assert tools.call("knowledge_search", '{"query": "jets"}') == (
        f"arxiv-1 2024 [arxiv] Jets: jets\n  {text}\nweb-2 [web] Notes: notes\n{TEXTS_HINT}"
    )
    assert tools.call("knowledge_read", '{"document": "arxiv-1", "find": "tagging"}').endswith(
        f"Read on from a passage in {text}, where grep finds its words, or with knowledge_read, file text.md and its "
        "offset."
    )
    shown = tools.call("knowledge_read", read)
    assert f"Its whole text is {text}, 120000 bytes: read or grep it there, at once." in shown
    files.pop()  # no text yet, such as a PDF that Docling has not read
    assert "Read or grep its files in its folder, /base/documents/arxiv-1." in tools.call("knowledge_read", read)
    assert AssistantTools.paths and not ResourceTools.paths  # your Claude Code reads them there, as f9-ai run cannot
    assert "Read and grep its text.md whole at the path they give" in KNOWLEDGE_GUIDE  # told at a session's start


def test_the_import_files_the_papers_under_the_topics_of_a_review(capsys):
    calls = []
    rows = [
        {"id": "arxiv-2401.00001", "doi": "", "topics": []},
        {"id": "arxiv-2402.00002", "doi": "10.1/b", "topics": ["jet-images"]},
    ]

    class Link:
        def call(self, method, path, token, data=None, timeout=None):
            calls.append((method, path, data))
            if path == "/api/knowledge/documents" and method == "GET":
                return {"documents": rows}
            if path == "/api/knowledge/documents":
                return {"id": f"arxiv-{data['source']}", "title": "New"}
            return {}

    bib = "@article{a, eprint={2401.00001}}\n@article{b, doi={10.1/b}}\n@article{c, eprint={2403.00003}}\n"
    review = (
        "\\begin{itemize}\n\\item \\textbf{Jet images}~\\cite{a,b,c}\n\\item \\textbf{Graphs}~\\cite{c}\n\\end{itemize}"
    )
    assert knowledge_cli._import(Link(), "token", bib, False, review) == 0
    posts = [(path, data) for method, path, data in calls if method == "POST"]
    assert posts == [
        ("/api/knowledge/documents/arxiv-2401.00001/topics", {"topics": ["jet-images"], "replace": False}),  # b has it
        ("/api/knowledge/prefetch", {"arxiv": ["2403.00003"]}),
        ("/api/knowledge/documents", {"source": "2403.00003", "topics": ["jet-images", "graphs"]}),
    ]
    assert "Filed 1 of the papers there already under the review's topics." in capsys.readouterr().out
    # Filed again, the review's topics alone: of a paper whose topics differ, such as a cut name of an earlier filing.
    rows[0]["topics"] = ["jet-images"]
    rows[1]["topics"] = ["jet-images", "jet-ima"]
    rows.append({"id": "arxiv-2403.00003", "doi": "", "topics": ["graphs", "jet-images"]})  # the same, in another order
    rows.append({"id": "arxiv-2404.00004", "doi": "", "topics": ["kept"]})  # the review does not file it
    calls.clear()
    assert knowledge_cli._import(Link(), "token", bib + "@article{d, eprint={2404.00004}}\n", False, review, True) == 0
    assert [(path, data) for method, path, data in calls if method == "POST"] == [
        ("/api/knowledge/documents/arxiv-2402.00002/topics", {"topics": ["jet-images"], "replace": True}),
    ]


def test_agents_keep_the_knowledge_base_with_its_topics_and_todo(base):
    daemon, _, url = base
    token = sign_in(daemon)
    call(url, token, "POST", "/api/knowledge/documents", {"source": "2401.00001", "topics": ["Charm"]})
    call(
        url,
        token,
        "POST",
        "/api/knowledge/documents",
        {"source": "", "title": "A plan", "content": typed("Charm first."), "filename": "plan.md"},
    )
    status, found = call(url, token, "GET", "/api/knowledge/todo", topic="charm", most=5)
    assert status == 200 and [entry["id"] for entry in found["unsummarized"]] == ["arxiv-2401.00001"]
    reader = SimpleNamespace(get=lambda path, **params: call(url, token, "GET", path, **params)[1])
    listing = SwarmTools(None, "none", ToolsConfig(), reader, {})
    assert listing.call("knowledge_list", '{"topic": "charm"}') == (
        "Page 1 of 1, of 1 documents of topic charm:\n  arxiv-2401.00001 (2024, arxiv) Charm at the LHC [charm]: no "
        "summary yet"
    )
    posted = []
    keeper = SimpleNamespace(post=lambda path, data: posted.append((path, data)) or {"topics": ["charm", "lhc", "top"]})
    tagging = SwarmTools(None, "none", ToolsConfig(), keeper, {})
    one = '{"document": "arxiv-2401.00001", "topics": ["top"], "replace": true}'
    assert tagging.call("knowledge_tag", one) == "arxiv-2401.00001 has topics charm, lhc, top."  # as the base said
    sent = {"topics": ["top"], "drop": [], "replace": True}
    assert posted[-1] == ("/api/knowledge/documents/arxiv-2401.00001/topics", sent)
    merge = '{"document": "arxiv-2401.00001", "topics": ["top"], "drop": ["top-quark"]}'
    tagging.call("knowledge_tag", merge)
    sent = {"topics": ["top"], "drop": ["top-quark"], "replace": False}
    assert posted[-1] == ("/api/knowledge/documents/arxiv-2401.00001/topics", sent)
    assert tagging.call("knowledge_tag", '{"document": "arxiv-2401.00001"}') == (
        "Error: Give the topics to file it under, or those to drop."
    )
    posted.clear()  # a replace may leave as few topics as fit it
    three = '{"document": "arxiv-2401.00001", "topics": ["charm", "lhc", "top"], "replace": true}'
    assert tagging.call("knowledge_tag", three) == "arxiv-2401.00001 has topics charm, lhc, top."
    sent = {"topics": ["charm", "lhc", "top"], "drop": [], "replace": True}
    assert posted == [("/api/knowledge/documents/arxiv-2401.00001/topics", sent)]
    asked = {"old": "charm", "kept": "charm-physics", "reason": "One subject."}
    status, merged = call(url, token, "POST", "/api/knowledge/topics/merge", asked)
    assert status == 200 and (merged["old"], merged["kept"], merged["moved"]) == (
        "charm",
        "charm-physics",
        ["arxiv-2401.00001"],
    )
    assert call(url, token, "GET", "/api/knowledge/aliases") == (200, {"charm": "charm-physics"})
    topics = SwarmTools(None, "none", ToolsConfig(), reader, {})
    assert topics.call("knowledge_topics", '{"match": "charm"}') == (
        "charm-physics (1)\nMerged into others, so filed under the kept one: charm -> charm-physics."
    )
    merging = SwarmTools(None, "none", ToolsConfig(), keeper, {})
    keeper.post = lambda path, data: posted.append((path, data)) or {**merged, "moved": ["a", "b"], "short": ["b"]}
    assert merging.call("knowledge_merge", '{"old": "jet", "kept": "jets", "reason": "Plural."}') == (
        "charm is merged into charm-physics: 2 document(s) moved, and every write of charm files under charm-physics "
        "from now on. These have fewer than 3 topics now: b."
    )
    assert posted[-1] == ("/api/knowledge/topics/merge", {"old": "jet", "kept": "jets", "reason": "Plural."})
    counts = {"documents": 2, "without_summary": 1, "old_summary": 1, "few_topics": 1, "topics": 3, "small_topics": 2}
    answers = {
        "/api/knowledge/topics": [{"topic": "charm", "documents": 2}, {"topic": "jets", "documents": 1}],
        "/api/knowledge/todo": {
            "counts": counts,
            "wanted": [{"ref": "arxiv:2301.00002", "cited_by": 3, "title": "Bottom quarks"}],
            "unsummarized": [
                {"id": "arxiv-2401.00001", "title": "Charm at the LHC", "year": "2024", "cited_by": 2},
                {"id": "file-kb-note-1", "title": "Averaging", "year": "", "cited_by": 0, "old": True},
            ],
        },
    }
    client = SimpleNamespace(get=lambda path, **params: answers[path])
    task: dict[str, Any] = {}
    tools = SwarmTools(None, "none", ToolsConfig(), client, task)
    assert tools.call("knowledge_topics", "{}") == "charm (2), jets (1)"
    assert tools.call("knowledge_todo", '{"topic": "charm"}') == (
        "Documents of topic charm: 2; without a summary: 1; with one of an earlier version of them: 1; with fewer than "
        "3 topics: 1. Their topics: 3; of 2 documents at most: 2.\n"
        "Papers that documents of topic charm cite and the base has not:\n"
        "  arXiv:2301.00002 (cited by 3) Bottom quarks\n"
        "Documents of topic charm without a summary, or with one of an earlier version of them, the most cited first:\n"
        "  arxiv-2401.00001 (2024, cited by 2) Charm at the LHC\n"
        "  file-kb-note-1 (cited by 0, its summary of an earlier version) Averaging"
    )


def test_the_knowledge_base_keeps_the_sources_and_what_a_subforum_found_stays_on_the_board(base, tmp_path):
    daemon, config, url = base
    token = sign_in(daemon)
    forum = join(daemon, config, token, repository(tmp_path / "proj"), goal="Find the charm coupling", topics=["charm"])
    hub = daemon.hubs[forum]
    hub.write_final_report(Actor("admin", "admin"), "What we found", "The coupling is 1.2 times the SM.", "It answers.")
    hub.stop()
    daemon.tick()
    wait_for(lambda: not any(thread.name == f"close-{forum}" for thread in threading.enumerate()))
    daemon.keep_knowledge()  # as at the next start
    assert daemon.knowledge.documents()["total"] == 0  # its report stays on its board
    note = {"source": "", "title": "What we found", "text": "The coupling is 1.2 times the SM."}
    status, error = call(url, token, "POST", "/api/knowledge/documents", note)
    assert status == 400 and "external sources only" in error["error"]  # no notes, of people or agents
    assert "title" not in KEEP_SPECS["knowledge_add"][1] and "text" not in KEEP_SPECS["knowledge_add"][1]


def test_a_runner_reads_the_pdfs_without_a_tex_source_with_docling_for_the_daemon(base, monkeypatch):
    daemon, config, url = base
    knowledge = daemon.knowledge
    knowledge.uses_docling = True
    monkeypatch.setattr(knowledge_module, "pdf_text", lambda path: "The PDF text: jets.")
    answers: list = []  # what Docling does next: Markdown, or what it raises
    read = []

    def markdown(config, path, out=None):
        read.append(path.read_bytes())
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(runner_module, "markdown", markdown)
    monkeypatch.setattr(runner_module, "readiness", lambda config: {"docling": None})  # it reaches the GPU pcs
    assert daemon.read_round() == daemon_module.READ_EVERY  # nothing waits
    pdf = base64.b64encode(b"%PDF-1.4 the slides").decode()
    doc = knowledge.add("", "jang", content=pdf, filename="slides.pdf")["id"]
    assert daemon.read_round() == daemon_module.READ_BACKOFF  # no runner reaches the GPU pcs
    token = sign_in(daemon)
    running = Runner(config, DaemonLink(config.daemon, [], config.state_dir, base=url), token)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: daemon.pool.runners)
        [registered] = daemon.pool.runners.values()
        daemon.pool.poll(registered.token, {"ready": {"docling": None}, "cern_ends": None}, 0)
        answers[:] = [HostUnavailable("No pc serves granite-docling-258m now: none has room.")]
        assert daemon.read_round() == daemon_module.READ_BACKOFF and knowledge.unread()[0] == doc  # it waits
        _, queued = knowledge.unread()
        answers[:] = [RuntimeError("Docling could not read 1 of the 9 pages of paper.pdf: HTTP 500")]
        assert daemon.read_round() == 0.1  # a try of three: it waits after the others now
        assert knowledge.unread()[0] == doc and knowledge.unread()[1] > queued
        answers[:] = ["## Results\n\n| bin | events |\n|---|---|\n| 1 | 42 |"]
        assert daemon.read_round() == 0.1 and knowledge.unread() is None
        assert read == [b"%PDF-1.4 the slides"] * 3  # the runner reads the PDF in the daemon's folder
        text = (knowledge.documents_dir / doc / "text.md").read_text()
        assert "| 1 | 42 |" in text and "The PDF text" not in text
        png = png_bytes()
        plot = knowledge.add("", "jang", content=base64.b64encode(png).decode(), filename="plot.png")["id"]
        answers[:] = ["A plot of the muon fit"]
        assert daemon.read_round() == 0.1 and read[-1] == png  # an image, as a PDF
        assert "A plot of the muon fit" in (knowledge.documents_dir / plot / "text.md").read_text()
        monkeypatch.setattr(daemon.pool, "_ask", lambda *args: pool_module.Job("j1", "", "r1"))  # no result in time
        assert daemon.pool.convert(knowledge.documents_dir / doc / "paper.pdf", 1.0) == (
            "fail",
            "The runner gave no result in time.",
        )  # a try too: a PDF that always takes too long does not hold up the others for good
    finally:
        running.stop()
        thread.join(timeout=10)


def test_a_read_may_take_as_long_as_the_pages_of_its_own_pdf(base, monkeypatch, tmp_path):
    daemon, _, _ = base
    knowledge = daemon.knowledge
    knowledge.uses_docling = True
    document = pypdfium2.PdfDocument.new()
    for _ in range(3):
        document.new_page(595, 842)
    document.save(str(tmp_path / "talk.pdf"))
    knowledge.add("", "jang", content=base64.b64encode((tmp_path / "talk.pdf").read_bytes()).decode(), filename="t.pdf")
    asked: list[float] = []
    monkeypatch.setattr(daemon.pool, "convert", lambda path, timeout: asked.append(timeout) or ("done", "## A talk"))
    settings = daemon.config.docling
    assert daemon.read_round() == 0.1 and knowledge.unread() is None
    assert asked == [daemon_module.READ_START + 3 * settings.page_seconds / settings.concurrency]  # not max_pages'
    knowledge.add("", "jang", content=base64.b64encode(b"%PDF-1.4 the slides").decode(), filename="slides.pdf")
    daemon.read_round()  # a PDF that pdfium cannot open: the runner says why at once
    assert asked[-1] == daemon_module.READ_START + settings.page_seconds / settings.concurrency


def test_the_daemon_reads_as_many_pdfs_at_once_as_the_pcs_of_docling_each_once(base, monkeypatch):
    daemon, config, _ = base
    knowledge = daemon.knowledge
    knowledge.uses_docling = True
    config.docling.enabled = True
    name = next(name for name, model in config.models.items() if isinstance(model, LocalModel))
    monkeypatch.setattr(config.docling, "model", name)
    monkeypatch.setattr(config.models[name], "hosts", ["pc02", "pc10", "pc11"])  # three pcs serve it
    monkeypatch.setattr(daemon_module, "READ_EVERY", 0.05)
    monkeypatch.setattr(daemon_module.docling, "check", lambda settings: None)
    docs = []
    for number in range(4):
        content = base64.b64encode(f"%PDF-1.4 talk {number}".encode()).decode()
        docs.append(knowledge.add("", "jang", content=content, filename=f"talk{number}.pdf")["id"])
    reading: list[Path] = []  # what the runners read now
    lock = threading.Lock()
    go_on = threading.Event()

    def convert(path, timeout):
        with lock:
            reading.append(path)
        go_on.wait(30)
        return "done", f"## The talk of {path.parent.name}"

    monkeypatch.setattr(daemon.pool, "convert", convert)
    reader = threading.Thread(target=daemon.read_forever, daemon=True)
    reader.start()
    wait_for(lambda: len(reading) == 3)
    time.sleep(0.3)  # and no fourth while the three read
    assert len(reading) == 3 and len({path.parent.name for path in reading}) == 3  # one each
    assert {path.parent.name for path in reading} == set(docs[:3])  # the longest waiting first
    go_on.set()
    wait_for(lambda: knowledge.unread() is None)
    assert len(reading) == 4 and {path.parent.name for path in reading} == set(docs)  # each read once
    for doc in docs:
        assert f"## The talk of {doc}" in (knowledge.documents_dir / doc / "text.md").read_text()
    daemon.stop()  # the readers stop with the daemon
    reader.join(10)
    wait_for(lambda: not any(thread.name.startswith("reader-") for thread in threading.enumerate()))
    assert not reader.is_alive()


def test_the_daemon_reads_no_pdf_with_a_preset_docling_does_not_have(base, caplog):
    daemon, _, _ = base
    daemon.knowledge.add("", "jang", content=base64.b64encode(b"%PDF-1.4 a talk").decode(), filename="talk.pdf")
    daemon.knowledge.uses_docling = True
    daemon.config.docling.enabled = True
    daemon.config.docling.preset = "granite_doclin"
    reader = threading.Thread(target=daemon.read_forever, daemon=True)
    reader.start()
    reader.join(30)
    assert not reader.is_alive()  # back at once
    assert "Docling reads no PDF: docling.preset granite_doclin is none of Docling's: " in caplog.text
    assert daemon.knowledge.unread() is None  # not even queued: each would fail, and keep pdftotext's text for good


def test_a_document_is_removed_by_whoever_added_it_or_by_a_master(base, tmp_path):
    daemon, config, url = base
    mine, bob = sign_in(daemon), daemon.board.user_token("bob")
    page = {"source": "https://root-forum.cern.ch/t/slow-draw/123"}
    doc = call(url, mine, "POST", "/api/knowledge/documents", page)[1]["id"]
    gone = {"reason": "A test."}
    status, error = call(url, bob, "POST", f"/api/knowledge/documents/{doc}/remove", gone)
    assert status == 403 and error["error"] == f"{ME} added {doc}: only they, or a master, may remove it."
    forum = join(daemon, config, bob, repository(tmp_path / "proj"))  # bob's: its agents act for bob
    hub = daemon.hubs[forum]
    keeper = hub.board.token(hub.crew.hire("admin", "librarian", "claude"))
    assert call(url, keeper, "POST", f"/api/knowledge/documents/{doc}/remove", gone)[0] == 403  # not for bob
    theirs = call(url, keeper, "POST", "/api/knowledge/documents", {"source": "2401.00001"})[1]
    assert theirs["user"] == "bob"
    status, error = call(url, mine, "POST", f"/api/knowledge/documents/{theirs['id']}/remove", gone)
    assert status == 403 and error["error"].startswith("bob added")
    status, said = call(url, bob, "POST", f"/api/knowledge/documents/{theirs['id']}/remove", gone)  # his agent's
    assert status == 200 and "went to .trash/" in said
    daemon.settings.masters = ["carol"]
    status, said = call(url, daemon.board.user_token("carol"), "POST", f"/api/knowledge/documents/{doc}/remove", gone)
    assert status == 200 and "went to .trash/" in said  # a master removes any
    again = call(url, mine, "POST", "/api/knowledge/documents", page)[1]["id"]
    assert call(url, mine, "POST", f"/api/knowledge/documents/{again}/remove", gone)[0] == 200  # whoever added it


def test_your_claude_code_adds_a_file_of_yours_and_corrects_a_document_as_you(config_file, tmp_path):
    config = load_config(config_file())
    posted: list[tuple[str, dict[str, Any]]] = []

    def post(path: str, data: dict[str, Any], timeout: float = 0) -> dict[str, Any]:
        posted.append((path, data))
        return {"topics": ["f9-notes", "fits"]} if path.endswith("/topics") else {"id": "file-fit-1", "title": "Fit"}

    client = SimpleNamespace(post=post, get=lambda path, **params: {})
    proj = tmp_path / "proj"
    (proj / "notes").mkdir(parents=True)
    (proj / "notes" / "fit.md").write_text("# Fit notes\n")
    tools = AssistantTools(config, tmp_path / "config.yaml", client, workdir=proj)
    names = {schema["function"]["name"] for schema in tools.schemas()}
    assert {"knowledge_add", "knowledge_edit", "knowledge_tag", "knowledge_remove"} <= names
    assert YOUR_KNOWLEDGE_GUIDE in tools.instructions()
    copy = "https://gitlab.cern.ch/miham/notes/-/blob/main/fit.md"
    arguments = {"file": "notes/fit.md", "source": copy, "topics": ["f9-notes"]}
    assert tools.call("knowledge_add", json.dumps(arguments)) == "Kept file-fit-1: Fit. Read it with knowledge_read."
    path, data = posted[-1]
    assert path == "/api/knowledge/documents" and data["filename"] == "fit.md" and data["source"] == copy
    assert base64.b64decode(data["content"]) == b"# Fit notes\n" and data["topics"] == ["f9-notes"]
    assert tools.call("knowledge_add", '{"file": "nope.md"}') == f"Error: No file {proj / 'nope.md'}."
    assert tools.call("knowledge_add", "{}") == "Error: Give a source, or a file."
    assert tools.call("knowledge_tag", '{"document": "file-fit-1", "topics": ["fits"]}') == (
        "file-fit-1 has topics f9-notes, fits."
    )
    sent = {"topics": ["fits"], "drop": [], "replace": False}
    assert posted[-1] == ("/api/knowledge/documents/file-fit-1/topics", sent)
    tools.call("knowledge_remove", '{"document": "file-fit-1", "reason": "An old copy."}')  # the daemon says whose
    assert posted[-1] == ("/api/knowledge/documents/file-fit-1/remove", {"reason": "An old copy."})
    signed_out = AssistantTools(config, tmp_path / "config.yaml", None, workdir=proj)
    assert "knowledge_add" not in {schema["function"]["name"] for schema in signed_out.schemas()}


def test_your_claude_code_adds_a_document_with_its_summary_topics_authors_and_year(base, tmp_path):
    daemon, config, url = base
    token = sign_in(daemon)
    proj = tmp_path / "proj"
    (proj / "notes").mkdir(parents=True)
    (proj / "notes" / "fit.md").write_text("# Fit notes\n\nThe fit of the charm coupling.\n")
    tools = AssistantTools(config, tmp_path / "config.yaml", HubClient(0, token, base=url), workdir=proj)
    schemas = {schema["function"]["name"]: schema["function"] for schema in tools.schemas()}
    topics = schemas["knowledge_add"]["parameters"]["properties"]["topics"]
    assert "Always give" in schemas["knowledge_add"]["description"]
    assert (topics["minItems"], topics["maxItems"]) == (3, 10)
    summary = "## Introduction\n\nA fit of the charm coupling.\n\n## Main points\n\n- One fit to all the data."
    note = {"file": "notes/fit.md", "summary": summary, "topics": ["charm-tagging", "fits", "notes"]}
    note.update(title="Fit notes", authors=["Ana Novak"], date=2026)
    assert tools.call("knowledge_add", json.dumps(note)) == "Error: Give both a summary and the conclusions."
    note["conclusions"] = "It fits."
    assert tools.call("knowledge_add", json.dumps({**note, "date": "Nov 2026"})).startswith("Error: A date is a day")
    assert call(url, token, "GET", "/api/knowledge/documents")[1]["total"] == 0  # nothing added half done
    said = tools.call("knowledge_add", json.dumps(note))
    doc = said.split()[1].rstrip(":")
    assert said == (
        f"Kept {doc}: Fit notes, by Ana Novak, 2026, under charm-tagging, fits, notes, with your summary. Read it with "
        "knowledge_read."
    )
    kept = daemon.knowledge.get(doc)
    assert (kept["authors"], kept["year"], kept["summarized_by"]) == (["Ana Novak"], "2026", ME)
    assert "It fits." in kept["summary"]
    paper = {"source": "2401.00001", "summary": summary, "conclusions": "Charm couples.", "date": "1999"}
    paper.update(topics=["charm-tagging", "lhc", "higgs"], authors=["Someone Else"])
    said = tools.call("knowledge_add", json.dumps(paper))
    assert said.startswith("Kept arxiv-2401.00001: Charm at the LHC, by A. Author, B. Author, 2024")
    assert said.endswith(", with your summary. Read it with knowledge_read.")
    again = tools.call("knowledge_add", json.dumps({**paper, "conclusions": "Another message."}))
    assert again.endswith(", with the summary it had. Read it with knowledge_read.")
    kept = daemon.knowledge.get("arxiv-2401.00001")
    assert (kept["authors"], kept["year"]) == (["A. Author", "B. Author"], "2024") and "edited" not in kept
    assert "Charm couples." in kept["summary"] and "Another message." not in kept["summary"]
    assert "fits (1)" in tools.call("knowledge_topics", '{"match": "fit"}')
    event = {"import": {"adding": 2, "talks": 2, "title": "Charm days", "event": "1234"}}
    client = SimpleNamespace(post=lambda path, data, timeout=0: event)
    talks = AssistantTools(config, tmp_path / "config.yaml", client, workdir=proj)
    meeting = {"source": "https://indico.cern.ch/event/1234/", "summary": summary, "conclusions": "It fits."}
    said = talks.call("knowledge_add", json.dumps(meeting))
    assert said.startswith("Adding 2 file(s) of the 2 talks of Charm days 1234") and said.endswith(
        "Its talks got none of the summary, authors and date given: each is a document of its own."
    )


def test_an_agent_corrects_a_title_with_knowledge_edit(base, tmp_path):
    daemon, config, url = base
    token = sign_in(daemon)
    page = {"source": "https://root-forum.cern.ch/t/slow-draw/123"}
    doc = call(url, token, "POST", "/api/knowledge/documents", page)[1]["id"]
    forum = join(daemon, config, token, repository(tmp_path / "proj"))
    hub = daemon.hubs[forum]
    librarian = hub.crew.hire("admin", "librarian", "claude")
    edit = {"title": "Why TTree::Draw is slow", "reason": "Its first post says so."}
    path = f"/api/knowledge/documents/{doc}/edit"
    status, edited = call(url, hub.board.token(librarian), "POST", path, edit)
    assert status == 200 and edited["title"] == "Why TTree::Draw is slow" and edited["edited"] == ["title"]
    status, error = call(url, token, "POST", path, {"journal": "Phys. Rev. D", "reason": "r"})  # a user's too
    assert status == 400 and "no journal" in error["error"]
    posted = []
    answer = {"id": doc, "title": "Why", "authors": ["A", "B", "C", "D"], "year": "2024", "date": "2024-03-05"}
    keeper = SimpleNamespace(post=lambda path, data: posted.append((path, data)) or answer)
    tools = SwarmTools(None, "none", ToolsConfig(), keeper, {})
    assert "knowledge_edit" in KEEP_SPECS
    assert tools.call("knowledge_edit", f'{{"document": "{doc}", "reason": "r"}}') == (
        "Error: Give the title, the authors or the date that you correct."
    )
    said = tools.call("knowledge_edit", f'{{"document": "{doc}", "date": "2024-03-05", "reason": "Its page."}}')
    assert said == f"{doc} is now: Why, by A, B, C et al., 2024-03-05."
    assert posted == [(path, {"date": "2024-03-05", "reason": "Its page."})]
    tools.call("knowledge_edit", f'{{"document": "{doc}", "date": 2024, "reason": "Its page."}}')  # a year alone
    assert posted[-1] == (path, {"date": "2024", "reason": "Its page."})


def test_a_file_of_cds_comes_through_the_tunnel_to_cern_of_a_runner_of_a_cern_pledge(base, monkeypatch):
    daemon, config, url = base
    asked = []

    def fetch(address, headers, proxy, hosts):
        asked.append((address, proxy, hosts))
        return Page(address.replace("http:", "https:"), "application/pdf", b"%PDF-1.5 " + b"x" * 20)

    monkeypatch.setattr(runner_module, "fetch", fetch)
    monkeypatch.setattr(runner_module, "proxy_url", lambda settings: "http://proxy")
    monkeypatch.setattr(runner_module, "readiness", lambda config: {"cern-tunnel": None})
    monkeypatch.setattr(runner_module, "PART_BYTES", 8)  # the file comes in parts
    pdf = "http://cds.cern.ch/record/2206133/files/ATLAS-CONF-2016-051.pdf"
    with pytest.raises(knowledge_module.KnowledgeError, match="No runner of a pledge of CERN models has its tunnel"):
        daemon.through_cern(pdf)
    token = sign_in(daemon)
    running = Runner(config, DaemonLink(config.daemon, [], config.state_dir, base=url), token)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: daemon.pool.runners)
        [registered] = daemon.pool.runners.values()
        assert registered.ready == {"cern-tunnel": None}
        with pytest.raises(knowledge_module.KnowledgeError, match="No runner of a pledge of CERN models"):
            daemon.through_cern(pdf)  # its user pledges no CERN model: their tunnel is theirs
        registered.cern = True  # it pledges its CERN models now
        found = daemon.through_cern(pdf)
        assert (found.url, found.type, found.body) == (
            pdf.replace("http:", "https:"),
            "application/pdf",
            b"%PDF-1.5 " + b"x" * 20,
        )
        assert asked == [(pdf, "http://proxy", ("cds.cern.ch",))]  # through its tunnel, to CDS alone
        with pytest.raises(daemon_module.BoardError, match="No such job of this runner"):
            daemon.pool.part("another runner", "a job", b"x")
    finally:
        running.stop()
        thread.join(timeout=10)


def test_a_runner_fetches_nothing_but_cds_through_its_tunnel(monkeypatch):
    monkeypatch.setattr(knowledge_module, "public", lambda url: None)  # no name lookup in the test
    with pytest.raises(knowledge_module.KnowledgeError, match=r"is not fetched this way: cds\.cern\.ch alone is"):
        knowledge_module.fetch("https://gitlab.cern.ch/secret", {}, "http://proxy", ("cds.cern.ch",))


def test_an_agents_add_waits_as_long_as_an_add_takes():
    posted = []

    def post(path, data, timeout=60.0):
        posted.append((path, timeout))
        return {"id": "arxiv-2401.00001", "title": "Charm", "files": []}

    tools = SwarmTools(None, "none", ToolsConfig(), SimpleNamespace(post=post), {})
    assert tools.call("knowledge_add", '{"source": "2401.00001"}').startswith("Kept arxiv-2401.00001")
    assert posted == [("/api/knowledge/documents", 600.0)]  # a TeX source, Docling and images take minutes


def test_a_file_of_up_to_150_mb_goes_into_the_knowledge_base_and_other_requests_stay_small(base):
    daemon, _, url = base
    token = sign_in(daemon)
    big = "Charm first.\n" * 450_000  # 5.8 MB: past a request's limit of 4 MB, as its base64
    data = {"source": "", "title": "A long plan", "content": typed(big), "filename": "plan.md"}
    status, found = call(url, token, "POST", "/api/knowledge/documents", data)
    assert status == 200 and found["title"] == "A long plan"  # the one route that takes a file
    status, error = call(url, token, "POST", "/api/pledge", {"models": {}, "padding": typed(big)})
    assert status == 400 and error["error"] == "The request is too large."
    assert knowledge_module.MAX_BYTES == 150_000_000 and daemon_module.FILE_LIMIT > 4 * 150_000_000 // 3
    assert pool_module.FILE_BYTES == knowledge_module.MAX_BYTES  # a file a runner fetches, such as a PDF of CDS


def test_a_protected_page_of_indico_comes_through_the_runner_of_its_user_with_their_token(base, monkeypatch):
    daemon, config, url = base
    asked = []
    slides = "https://indico.cern.ch/event/1752432/contributions/7/attachments/8/9/slides.pdf"

    def get(settings, token, address):
        asked.append((address, token))
        return Page(address, "application/pdf", b"%PDF-1.5 " + b"y" * 20)

    monkeypatch.setattr(runner_module, "indico_get", get)
    monkeypatch.setattr(runner_module, "readiness", lambda config: {"indico": None})
    monkeypatch.setattr(runner_module, "PART_BYTES", 8)  # the file comes in parts
    private = Path(config.cern.private())
    private.mkdir(parents=True, exist_ok=True)
    (private / config.indico.token_file).write_text("indp_the-runners-users\n")
    with pytest.raises(knowledge_module.KnowledgeError, match=f"{ME} has no runner with an Indico API token now"):
        daemon.through_indico(slides, ME)
    with pytest.raises(knowledge_module.KnowledgeError, match="takes Indico's pages alone"):
        daemon.through_indico("https://twiki.cern.ch/twiki/bin/view/Atlas/Protected", ME)
    token = sign_in(daemon)
    running = Runner(config, DaemonLink(config.daemon, [], config.state_dir, base=url), token)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: daemon.pool.runners)
        found = daemon.through_indico(slides, ME)
        assert (found.url, found.type, found.body) == (slides, "application/pdf", b"%PDF-1.5 " + b"y" * 20)
        assert asked == [(slides, "indp_the-runners-users")]  # with their own token, which the daemon never reads
        with pytest.raises(knowledge_module.KnowledgeError, match="bob has no runner with an Indico API token"):
            daemon.through_indico(slides, "bob")  # nobody's token serves someone else
    finally:
        running.stop()
        thread.join(timeout=10)


def test_an_agents_calls_of_atlas_search_and_indico_go_to_its_owners_runner_with_their_tokens(
    base, tmp_path, monkeypatch
):
    daemon, config, url = base
    made: list[tuple[str, str, dict[str, Any], str]] = []

    class Indico:  # Indico, as the runner calls it, with the token it reads
        def __init__(self, settings: Any, token: str) -> None:
            self.token = token

        def call(self, name: str, arguments: dict[str, Any]) -> str:
            made.append(("indico", name, arguments, self.token))
            return f"Event {arguments.get('event')}"

    class Atlas:  # a session with ATLAS Search, as the runner opens it with the token it reads
        specs: ClassVar = {"aos_search": ("Finds ATLAS records.", {"type": "object", "properties": {}})}

        def __init__(self, token: str) -> None:
            self.token = token

        @classmethod
        def connect(cls, settings: Any, token: str) -> "Atlas":
            return cls(token)

        def call(self, name: str, arguments: dict[str, Any]) -> str:
            made.append(("atlas", name, arguments, self.token))
            return "8 records"

    monkeypatch.setattr(runner_module, "IndicoTools", Indico)
    monkeypatch.setattr(runner_module, "AtlasTools", Atlas)
    monkeypatch.setattr(runner_module, "readiness", lambda config: {"indico": None, pool_module.ATLAS: None})
    private = Path(config.cern.private())
    private.mkdir(parents=True, exist_ok=True)
    (private / config.indico.token_file).write_text("indp_the-owners\n")
    config.atlas.token_path(private).write_text("pat_the-owners\n")
    token = sign_in(daemon)
    forum = join(daemon, config, token, repository(tmp_path / "proj"))
    hub = daemon.hubs[forum]
    worker = hub.board.token(hub.crew.hire("admin", "worker-1", "claude"))
    assert call(url, worker, "GET", "/api/relay/indico") == (200, {"tools": {}})  # no runner of its owner runs
    running = Runner(config, DaemonLink(config.daemon, [], config.state_dir, base=url), token)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    through = daemon.pool.through_tool
    listed: list[str] = []

    def through_tool(user: str, service: str, name: str, arguments: dict[str, Any], timeout: float) -> Any:
        listed.extend([service] if not name else [])
        return through(user, service, name, arguments, timeout)

    monkeypatch.setattr(daemon.pool, "through_tool", through_tool)
    try:
        wait_for(lambda: daemon.pool.runners)
        status, found = call(url, worker, "GET", "/api/relay/indico")
        assert status == 200 and list(found["tools"]) == list(INDICO_SPECS)
        reads = Relayed.of(HubClient(0, worker, base=url), "atlas")  # as the agent sees it, wherever it runs
        assert reads is not None and list(reads.specs) == ["aos_search"]  # as its owner's runner listed them
        assert reads.call("aos_search", {"query": "ttH"}) == "8 records"
        assert Relayed.of(HubClient(0, worker, base=url), "atlas") is not None and listed == ["atlas"]  # listed once
        asked = {"name": "indico_event", "arguments": {"event": "1752432"}}
        assert call(url, worker, "POST", "/api/relay/indico", asked) == (200, {"text": "Event 1752432"})
        assert made == [
            ("atlas", "aos_search", {"query": "ttH"}, "pat_the-owners"),
            ("indico", "indico_event", {"event": "1752432"}, "indp_the-owners"),
        ]  # on its owner's runner, with its owner's tokens, which the daemon never reads
        bob = daemon.board.user_token("bob")
        assert call(url, bob, "GET", "/api/relay/atlas") == (200, {"tools": {}})  # bob added none: nobody's serves him
        status, error = call(url, bob, "POST", "/api/relay/atlas", {"name": "aos_search", "arguments": {}})
        assert status == 400 and error["error"] == (
            "bob has no runner with ATLAS Search now: their own runner calls it, with their token."
        )
        subagent = SimpleNamespace(user="bob")
        monkeypatch.setattr(daemon.subagents, "of_token", lambda token: subagent if token == "sub-1" else None)  # noqa: S105  a test's
        assert daemon.work_of("sub-1") == "bob" and daemon.work_of(worker) == ME  # a subagent of bob's is his work
        assert call(url, worker, "GET", "/api/relay/rucio")[0] == 404
        status, error = call(url, worker, "POST", "/api/relay/indico", {"arguments": {}})
        assert status == 400 and error["error"] == "Name the tool of Indico to call."
    finally:
        running.stop()
        thread.join(timeout=10)
