import base64
import contextlib
import gzip
import io
import json
import sqlite3
import struct
import tarfile
import threading
import time
import types
from urllib.parse import quote

import httpx
import pypdfium2
import pytest

from f9_ai.swarm import knowledge as knowledge_module
from f9_ai.swarm.knowledge import Busy, Knowledge, KnowledgeError, Page, page_text, public, unpack

API = knowledge_module.ARXIV_API
SOURCE = knowledge_module.ARXIV_SOURCE


def typed(text):
    """Return `text` as a file a person adds, in base64."""
    return base64.b64encode(text.encode()).decode()


def feed(*papers):
    """Return an Atom feed of the arXiv API with `papers`: (id with version, title, abstract)."""
    entries = "".join(
        f"""<entry><id>http://arxiv.org/abs/{paper}</id><published>2024-01-02T00:00:00Z</published>
        <updated>2024-01-03T00:00:00Z</updated><title>{title}</title><summary>{abstract}</summary>
        <author><name>A. Author</name></author><author><name>B. Author</name></author>
        <category term="hep-ex"/><arxiv:doi>10.1103/PhysRevD.1.{index}</arxiv:doi></entry>"""
        for index, (paper, title, abstract) in enumerate(papers)
    )
    return (
        '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
        f"{entries}</feed>"
    ).encode()


def tar(members, links=()):
    """Return a tar.gz of `members`, by name, and of symbolic links `links`."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as packed:
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            packed.addfile(info, io.BytesIO(content))
        for name in links:
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            packed.addfile(info)
    return data.getvalue()


MAIN = rb"""\documentclass{article}
\usepackage{secretmacros}
\begin{document}
\title{Charm at the LHC}
\section{Introduction}
We measure the charm Yukawa coupling. % a comment that goes
\section{Results}
The coupling is 1.2 times the Standard Model, at 95\% confidence.
\end{document}
"""
BIB = b"@article{other, eprint = {2301.00002}, doi = {10.1000/xyz.1}}"
FORUM = b"""<html><head><title>TTree::Draw is slow - ROOT Forum</title><script>var x = 1;</script></head>
<body><nav>Home Categories Latest</nav><noscript><div class="post"><h1>TTree::Draw is slow</h1>
<p>Drawing a branch of a large TTree takes minutes.</p><p>Use <code>SetCacheSize</code>, and draw with a cut first.</p>
</div></noscript><footer>Powered by Discourse</footer></body></html>"""


class Fake:
    """The web of the tests: pages by address, and the addresses asked for, in order."""

    def __init__(self, pages):
        self.pages = pages
        self.asked = []

    def __call__(self, url, headers):
        self.asked.append(url)
        if url not in self.pages:
            raise KnowledgeError(f"{url} answered HTTP 404.")
        found = self.pages[url]
        return found if isinstance(found, Page) else Page(url, "", found)


@pytest.fixture
def web():
    return Fake(
        {
            f"{API}?id_list=2401.00001v2": feed(("2401.00001v2", "Charm at the LHC", "We measure the charm coupling.")),
            SOURCE.format(id="2401.00001v2"): tar(
                {"main.tex": MAIN, "refs.bib": BIB, "figure.png": b"\x89PNG....", "../evil.tex": b"x"},
                links=("link.tex",),
            ),
            f"{API}?id_list=2301.00002": feed(("2301.00002v1", "Bottom quarks", "We study bottom quarks.")),
            SOURCE.format(id="2301.00002"): gzip.compress(
                b"\\documentclass{article}\\begin{document}Bottom.\\end{document}"
            ),
            f"{API}?id_list=2402.00003": feed(("2402.00003v1", "Jets", "Only a PDF.")),
            SOURCE.format(id="2402.00003"): b"%PDF-1.4 a paper",
            "https://root-forum.cern.ch/t/slow-draw/123": Page(
                "https://root-forum.cern.ch/t/slow-draw/123", "text/html", FORUM
            ),
        }
    )


@pytest.fixture
def kb(tmp_path, web, monkeypatch):
    monkeypatch.setattr(knowledge_module, "ARXIV_GAP", 0.0)
    monkeypatch.setattr(knowledge_module, "pdf_text", lambda path: "The PDF text: jets and their energy.")
    base = Knowledge(tmp_path / "knowledge_base", tmp_path / "knowledge.db", web)
    yield base
    base.close()


def test_an_arxiv_paper_comes_with_its_tex_and_without_its_figures(kb, web):
    found = kb.add("arXiv:2401.00001v2", "researcher-1", "hunt")
    folder = kb.documents_dir / "arxiv-2401.00001"
    assert found["id"] == "arxiv-2401.00001" and found["title"] == "Charm at the LHC"
    assert web.asked == [f"{API}?id_list=2401.00001v2", SOURCE.format(id="2401.00001v2")]
    kept = sorted(str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file())
    assert kept == ["meta.json", "source/figure.png", "source/main.tex", "source/refs.bib", "text.md"]  # no ../evil.tex
    assert found["images"] == ["source/figure.png"]  # its figures, for a vision model one day
    meta = json.loads((folder / "meta.json").read_text())
    assert (meta["authors"], meta["year"], meta["doi"], meta["added_by"], meta["added_in"]) == (
        ["A. Author", "B. Author"], "2024", "10.1103/physrevd.1.0", "researcher-1", "hunt",
    )  # fmt: skip
    text = (folder / "text.md").read_text()
    assert text.startswith("# Charm at the LHC\n\nA. Author, B. Author\n\n## Abstract")
    assert "charm Yukawa coupling." in text and "a comment" not in text and "secretmacros" not in text
    assert folder.stat().st_mode & 0o777 == 0o755 and (folder / "text.md").stat().st_mode & 0o777 == 0o644
    kb.flush_index()  # written by itself out of the lock, a while after the change
    assert (
        "[arxiv-2401.00001](documents/arxiv-2401.00001/) 2024 (arxiv) Charm at the LHC"
        in (kb.folder / "INDEX.md").read_text()
    )
    [line] = [json.loads(line) for line in (kb.folder / "log.jsonl").read_text().splitlines()]
    assert (line["action"], line["document"], line["by"], line["in"]) == (
        "add",
        "arxiv-2401.00001",
        "researcher-1",
        "hunt",
    )


def test_the_unsafe_members_of_a_source_stay_out():
    packed = tar(
        {"ok/a.tex": b"a", "../up.tex": b"b", "/abs.tex": b"c", "x/../../y.tex": b"d", "f.png": b"e"}, ["l.tex"]
    )
    assert unpack(packed) == {"source/ok/a.tex": b"a", "source/f.png": b"e"}
    assert unpack(gzip.compress(b"\\documentclass{x}")) == {"source/main.tex": b"\\documentclass{x}"}
    assert unpack(b"%PDF-1.7 ...") == {"paper.pdf": b"%PDF-1.7 ..."}


def test_the_figures_of_a_source_stay_while_they_fit_and_its_text_always(monkeypatch):
    monkeypatch.setattr(knowledge_module, "FIGURE_BYTES", 10)
    packed = tar({"main.tex": b"\\documentclass{x}", "small.png": b"12345", "big.pdf": b"0123456789ab"})
    assert sorted(unpack(packed)) == ["source/main.tex", "source/small.png"]


def test_a_pdf_brings_its_images_and_its_pages_and_a_source_previews_of_its_pdf_figures(kb, web, monkeypatch):
    def images(pdf, folder):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "image-001-000.png").write_bytes(b"x" * 5000)

    def pages(pdf, folder):
        folder.mkdir(parents=True, exist_ok=True)
        for page in (1, 2):
            (folder / f"page-{page}.png").write_bytes(b"p" * 100)

    monkeypatch.setattr(knowledge_module, "pdf_images", images)
    monkeypatch.setattr(knowledge_module, "pdf_pages", pages)
    pdf = kb.add("2402.00003", "researcher-1")
    assert pdf["images"] == ["figures/image-001-000.png", "pages/page-1.png", "pages/page-2.png"]
    assert [entry["path"] for entry in pdf["files"]] == ["meta.json", "paper.pdf", "text.md"]  # the images apart
    assert kb.raw(pdf["id"], "pages/page-2.png") == (b"p" * 100, "image/png")
    for wrong in ("text.md", "../../INDEX.md", "figures/none.png"):
        with pytest.raises(KnowledgeError, match="has no image"):
            kb.raw(pdf["id"], wrong)
    with pytest.raises(KnowledgeError, match="is an image"):
        kb.read(pdf["id"], "pages/page-1.png")
    # A TeX source keeps its figures, and those in PDF get a PNG preview.
    monkeypatch.setattr(knowledge_module, "figure_preview", lambda figure, target: target.write_bytes(b"png"))
    web.pages[SOURCE.format(id="2301.00002")] = tar({"main.tex": MAIN, "plots/fit.pdf": b"%PDF-1.4 a plot"})
    paper = kb.add("2301.00002", "researcher-1")
    assert paper["images"] == ["figures/source-plots-fit.png"]
    assert "source/plots/fit.pdf" in [entry["path"] for entry in paper["files"]]


def test_a_long_pdfs_pages_are_rendered_in_parts_at_once_up_to_the_cap(tmp_path, monkeypatch):
    document = pypdfium2.PdfDocument.new()
    for _ in range(7):
        document.new_page(200, 200)
    document.save(str(tmp_path / "long.pdf"))
    monkeypatch.setattr(knowledge_module, "RENDER_PAGES", 2)
    monkeypatch.setattr(knowledge_module, "PAGES", 5)
    ran, run = [], knowledge_module._run
    monkeypatch.setattr(knowledge_module, "_run", lambda command, seconds=300: ran.append(command[4:8]) or run(command))
    knowledge_module.pdf_pages(tmp_path / "long.pdf", tmp_path / "pages")
    assert sorted(ran) == [["-f", "1", "-l", "2"], ["-f", "3", "-l", "4"], ["-f", "5", "-l", "5"]]  # of 7, 5 at most
    assert sorted(path.name for path in (tmp_path / "pages").iterdir()) == [f"page-{page}.png" for page in range(1, 6)]
    (tmp_path / "broken.pdf").write_bytes(b"%PDF-1.4 no pages")  # pdfinfo cannot say: one pdftoppm, which fails
    knowledge_module.pdf_pages(tmp_path / "broken.pdf", tmp_path / "none")
    assert ran[-1] == ["-l", "5", str(tmp_path / "broken.pdf"), str(tmp_path / "none" / "page")]
    assert not list((tmp_path / "none").iterdir())


def test_the_small_images_of_a_pdf_stay_out(tmp_path, monkeypatch):
    def run(command, seconds=300):
        folder = tmp_path / "figures"
        (folder / "image-001-000.png").write_bytes(b"x" * 5000)
        (folder / "image-001-001.png").write_bytes(b"x" * 10)  # a logo, or a mask

    monkeypatch.setattr(knowledge_module, "_run", run)
    knowledge_module.pdf_images(tmp_path / "paper.pdf", tmp_path / "figures")
    assert [path.name for path in (tmp_path / "figures").iterdir()] == ["image-001-000.png"]


def test_a_web_page_keeps_its_images_but_the_small_and_the_inline(kb, web):
    url = "https://root-forum.cern.ch/t/plot/7"
    markup = b'<title>A plot</title><p>See it.</p><img src="/uploads/fit.png"><img src="data:image/png;base64,AA"><img src="/icon.png">'
    web.pages[url] = Page(url, "text/html", markup)
    web.pages["https://root-forum.cern.ch/uploads/fit.png"] = Page(
        "https://root-forum.cern.ch/uploads/fit.png", "image/png", b"f" * 5000
    )
    web.pages["https://root-forum.cern.ch/icon.png"] = Page(
        "https://root-forum.cern.ch/icon.png", "image/png", b"i" * 10
    )
    found = kb.add(url, "worker-1")
    assert found["images"] == ["figures/web-01.png"]
    assert kb.raw(found["id"], "figures/web-01.png")[0] == b"f" * 5000


def test_a_source_of_one_gzipped_file_and_a_paper_with_a_pdf_alone(kb, web):
    one = kb.add("2301.00002", "researcher-1")
    assert [entry["path"] for entry in one["files"]] == ["meta.json", "source/main.tex", "text.md"]
    pdf = kb.add("arxiv.org/abs/2402.00003", "researcher-1")  # a link without its scheme too
    assert [entry["path"] for entry in pdf["files"]] == ["meta.json", "paper.pdf", "text.md"]
    assert "The PDF text: jets and their energy." in (kb.documents_dir / "arxiv-2402.00003" / "text.md").read_text()
    # A source arXiv does not have, or one too large to keep: the paper comes with its PDF.
    web.pages[f"{API}?id_list=2403.00004"] = feed(("2403.00004v1", "Big figures", "A source of 60 MB."))
    web.pages[knowledge_module.ARXIV_PDF.format(id="2403.00004")] = b"%PDF-1.4 the paper"
    big = kb.add("2403.00004", "researcher-1")  # its source is not there: HTTP 404
    assert [entry["path"] for entry in big["files"]] == ["meta.json", "paper.pdf", "text.md"]
    assert web.asked[-2:] == [SOURCE.format(id="2403.00004"), knowledge_module.ARXIV_PDF.format(id="2403.00004")]
    web.pages[f"{API}?id_list=2404.00005"] = feed(("2404.00005v1", "Gone", "Withdrawn."))
    with pytest.raises(KnowledgeError, match=r"e-print/2404\.00005 answered HTTP 404"):  # nor its PDF: why it failed
        kb.add("2404.00005", "researcher-1")
    web.pages[knowledge_module.ARXIV_PDF.format(id="2404.00005")] = b"<html>Withdrawn</html>"  # a page, not a PDF
    with pytest.raises(KnowledgeError, match="has neither a TeX source nor a PDF"):
        kb.add("2404.00005", "researcher-1")


def test_a_web_page_such_as_a_forum_thread_keeps_its_readable_text_and_comes_again(kb, web):
    url = "https://root-forum.cern.ch/t/slow-draw/123"
    found = kb.add(url, "worker-2", "hunt")
    assert found["kind"] == "web" and found["title"] == "TTree::Draw is slow - ROOT Forum"
    text = (kb.documents_dir / found["id"] / "text.md").read_text()
    assert "Drawing a branch of a large TTree takes minutes." in text and "SetCacheSize" in text  # in <noscript>
    assert "var x" not in text and "Categories" not in text and "Powered by" not in text
    kb.summarize(
        found["id"], "Use a cache.", "- SetCacheSize helps.", "researcher-1", topics=["root", "ttree", "cache"]
    )
    again = kb.add(url.removeprefix("https://"), "worker-3")  # an address without its scheme too
    assert again["id"] == found["id"] and again["added_by"] == "worker-2"  # fetched again, the same document
    assert again["summary"].startswith("# Summary\n\nUse a cache.") and again["topics"] == ["root", "ttree", "cache"]
    assert "summary_old" not in again  # the thread did not change: its summary is of now
    assert [json.loads(line)["action"] for line in (kb.folder / "log.jsonl").read_text().splitlines()] == [
        "add",
        "summarize",
        "update",
    ]
    assert page_text("<title>T</title><p>a<br>b</p><pre>x  =  1</pre>") == ("T", "a\nb\n\n```\nx  =  1\n```")


JOURNAL = (
    b"""<html><head><title>Asymptotic formulae | The European Physical Journal C | Springer Nature Link</title>
<meta name="citation_title" content="Asymptotic formulae for likelihood-based tests of new physics">
<meta name="citation_author" content="Cowan, Glen"><meta name="citation_author" content="Cranmer, Kyle">
<meta name="citation_publication_date" content="2011/02"><meta name="citation_doi" content="10.1140/epjc/s10052-011-1554-0">
<meta name="citation_journal_title" content="The European Physical Journal C">
<meta name="dc.description" content="We describe likelihood-based statistical tests. They use the Asimov data set.">
<meta name="citation_pdf_url" content="https://link.springer.com/content/pdf/10.1140/epjc/s10052-011-1554-0.pdf">
</head><body><header>Skip to main content Advertisement Log in</header><main><h1>Asymptotic formulae</h1><p>"""
    + b"The abstract and the sections of the article. " * 20
    + b"</p></main><footer>Springer Nature</footer></body></html>"
)


def test_a_journal_page_brings_its_record_and_its_open_pdf_and_is_the_document_of_its_doi(kb, web):
    url = "https://link.springer.com/article/10.1140/epjc/s10052-011-1554-0"
    web.pages[url] = Page(url, "text/html", JOURNAL)
    web.pages["https://link.springer.com/content/pdf/10.1140/epjc/s10052-011-1554-0.pdf"] = b"%PDF-1.4 the article"
    found = kb.add(url, "researcher-1")
    doi = "10.1140/epjc/s10052-011-1554-0"
    assert found["id"] == f"doi-{knowledge_module.slug(doi, 80)}-{knowledge_module.short_hash(doi)}"  # as by its DOI
    assert (found["kind"], found["title"], found["authors"], found["year"], found["doi"], found["journal"]) == (
        "doi", "Asymptotic formulae for likelihood-based tests of new physics", ["Glen Cowan", "Kyle Cranmer"], "2011",
        doi, "The European Physical Journal C",
    )  # fmt: skip
    assert found["abstract"] == "We describe likelihood-based statistical tests. They use the Asimov data set."
    assert [entry["path"] for entry in found["files"]] == ["meta.json", "paper.pdf", "text.md"]  # the paper, no page
    assert "The PDF text: jets and their energy." in (kb.documents_dir / found["id"] / "text.md").read_text()
    assert (
        kb.documents()["documents"][0]["line"] == "We describe likelihood-based statistical tests."
    )  # from the abstract
    # Without a public PDF, the page's own text: its <main>, without the menus around it.
    del web.pages["https://link.springer.com/content/pdf/10.1140/epjc/s10052-011-1554-0.pdf"]
    again = kb.add(url, "researcher-1")
    text = (kb.documents_dir / again["id"] / "text.md").read_text()
    assert "The abstract and the sections of the article." in text and "Advertisement" not in text
    assert [entry["path"] for entry in again["files"]] == ["meta.json", "page.html", "text.md"]
    # Its PDF by its address, which names its DOI: the same document, with the record of the DOI.
    pdf = "https://link.springer.com/content/pdf/10.1140/epjc/s10052-011-1554-0.pdf"
    web.pages[pdf] = b"%PDF-1.4 the article"
    record = {
        "title": "Asymptotic formulae",
        "author": [{"given": "Glen", "family": "Cowan"}],
        "issued": {"date-parts": [[2011]]},
    }
    web.pages[f"https://doi.org/{doi}"] = Page(
        f"https://doi.org/{doi}", "application/json", json.dumps(record).encode()
    )
    by_pdf = kb.add(pdf, "researcher-1")
    assert (by_pdf["id"], by_pdf["title"], by_pdf["authors"], by_pdf["year"]) == (
        found["id"],
        "Asymptotic formulae",
        ["Glen Cowan"],
        "2011",
    )
    assert [entry["path"] for entry in by_pdf["files"]] == ["meta.json", "paper.pdf", "text.md"]
    plain = '<title>A guide | Some Site</title><meta property="og:title" content="A guide"><p>Words.</p>'
    assert knowledge_module.scholarly(knowledge_module.page_info(plain)[2]) == {"title": "A guide"}


def test_the_records_of_many_papers_come_in_one_request(kb, web):
    web.pages[f"{API}?id_list=2401.00001%2C2301.00002&max_results=2"] = feed(
        ("2401.00001v2", "Charm at the LHC", "x"), ("2301.00002v1", "Bottom quarks", "y")
    )
    assert kb.prefetch(["arXiv:2401.00001", "2301.00002", "not-a-paper", "2401.00001"]) == 2
    web.asked.clear()
    kb.add("2301.00002", "researcher-1")
    assert web.asked == [SOURCE.format(id="2301.00002")]  # its source alone: its record came before


def test_an_arxiv_paper_and_its_journal_are_one_document(kb, web):
    doi = "10.1103/physrevd.1.0"  # what the fake arXiv gives its first paper
    record = {"title": "Charm, in the journal", "author": [{"given": "A.", "family": "Author"}]}
    web.pages[f"https://doi.org/{doi}"] = Page(
        f"https://doi.org/{doi}", "application/json", json.dumps(record).encode()
    )
    journal = kb.add(f"doi:{doi}", "jang")["id"]
    kb.summarize(journal, "Charm is measured.", "- It is.", "researcher-1", topics=["charm", "lhc", "yukawa"])
    paper = kb.add("2401.00001v2", "researcher-1")  # the same paper, with its TeX: it takes the journal's place
    assert paper["id"] == "arxiv-2401.00001" and paper["summary"].startswith("# Summary\n\nCharm is measured.")
    assert paper["topics"] == ["charm", "lhc", "yukawa"] and paper["added_by"] == "jang"
    assert [row["id"] for row in kb.documents()["documents"]] == ["arxiv-2401.00001"]
    assert any(path.name.startswith(f"{journal}-") for path in kb.trash.iterdir())
    again = kb.add(f"doi:{doi}", "jang", topics=["Top"])  # the journal's again: the paper is here, with its TeX
    assert again["id"] == "arxiv-2401.00001" and [row["id"] for row in kb.documents()["documents"]] == [
        "arxiv-2401.00001"
    ]
    assert again["topics"] == ["charm", "lhc", "yukawa", "top"]  # which takes its topics


def test_files_summaries_and_citations_connect_the_documents(kb):
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    cited = kb.add("2301.00002", "researcher-1")["id"]
    plan = kb.add("", "user", title="Charm plan", content=typed(f"Start from [[{paper}]]."), filename="plan.md")["id"]
    assert plan.startswith("file-plan-")
    kb.summarize(paper, "The charm coupling is measured.", "- 1.2 times the SM.", "researcher-1", "hunt",
                 topics=["Charm Yukawa", "LHC", "charm yukawa", "Higgs"])  # fmt: skip
    summary = (kb.documents_dir / paper / "summary.md").read_text()
    assert summary.startswith("# Summary\n\nThe charm coupling is measured.\n\n## Conclusions\n\n- 1.2 times the SM.")
    assert "_By researcher-1 in hunt, " in summary
    graph = kb.graph()
    edges = edges_of(graph)
    assert (paper, cited, "cites") in edges  # by the eprint of its bibliography
    assert (plan, paper, "cites") in edges  # by the [[id]] of the file's text
    assert (paper, "topic:charm-yukawa", "topic") in edges and (paper, "topic:lhc", "topic") in edges
    assert {node["id"]: node["kind"] for node in graph["nodes"]}["topic:charm-yukawa"] == "topic"
    cited_by = {node["id"]: node.get("cited") for node in graph["nodes"]}
    summarized = {node["id"]: node.get("summarized") for node in graph["nodes"]}
    assert (summarized[paper], summarized[plan]) == (True, False)  # the page counts those with a summary
    assert (cited_by[cited], cited_by[paper], cited_by[plan]) == (1, 1, 0)  # how many documents of the base cite it
    assert {(link["id"], link["kind"]) for link in kb.get(paper)["links"]} == {(cited, "cites"), (plan, "cited by")}
    rows = {row["id"]: row for row in kb.documents()["documents"]}
    assert rows[paper]["summarized"] and rows[paper]["line"] == "The charm coupling is measured."
    assert rows[paper]["topics"] == ["charm-yukawa", "lhc", "higgs"]
    kb.summarize(cited, f"Builds on [[{paper}]].", "- It does.", "researcher-1", topics=["bottom", "quarks", "lhc"])
    renamed = {node["id"]: node.get("cited") for node in kb.graph()["nodes"]}
    assert renamed[paper] == 1  # a summary that names it is no citation


def test_the_list_comes_a_page_at_a_time_sorted_and_of_one_topic(kb, web):
    web.pages[f"{API}?id_list=1905.00004"] = feed(("1905.00004v1", "old jets", "From 2019.")).replace(
        b"2024-", b"2019-"
    )
    web.pages[SOURCE.format(id="1905.00004")] = b"%PDF-1.4 old"
    paper = kb.add("2401.00001v2", "researcher-1", topics=["Charm tagging"])["id"]  # 2024
    other = kb.add("2301.00002", "researcher-1", topics=["charm tagging", "B physics"])["id"]  # 2024, added later
    old = kb.add("1905.00004", "researcher-1")["id"]  # 2019
    plan = kb.add("", "jang", title="Plan", content=typed("Charm first."), filename="plan.md")["id"]  # no year

    def ids(**how):
        return [row["id"] for row in kb.documents(**how)["documents"]]

    assert ids() == [plan, old, other, paper]  # the latest added first
    assert ids(sort="date") == [other, paper, old, plan]  # the newest first, those without a year last
    assert ids(sort="date", order="asc") == [old, other, paper, plan]
    assert ids(sort="title") == [other, paper, old, plan]  # A to Z, whatever the case: Bottom, Charm, old, Plan
    assert ids(sort="kind") == [other, paper, old, plan]  # arxiv, then file
    assert ids(sort="kind", order="desc")[0] == plan
    page = kb.documents(sort="date", page=2, per=3)
    assert [row["id"] for row in page["documents"]] == [plan] and (page["total"], page["page"], page["pages"]) == (
        4,
        2,
        2,
    )
    assert kb.documents(sort="date", page=9, per=3)["page"] == 2  # past the last page: the last
    assert ids(topic="charm-tagging") == [other, paper] and kb.documents(topic="charm-tagging")["total"] == 2
    assert kb.topics() == [{"topic": "charm-tagging", "documents": 2}, {"topic": "b-physics", "documents": 1}]
    kb.edit(paper, {"date": "2024-03-05"}, "Its abstract page.", "jang")  # a day of 2024
    assert ids(sort="date") == [paper, other, old, plan]  # in a year, its days before the year alone
    assert ids(sort="date", order="asc") == [old, other, paper, plan]
    assert ids(sort="kind") == [paper, other, old, plan]
    with pytest.raises(KnowledgeError, match="Sort by date, added, title, kind"):
        kb.documents(sort="authors")
    with pytest.raises(KnowledgeError, match="asc or desc"):
        kb.documents(order="up")


def test_a_document_is_filed_under_more_topics_and_its_passages_stay_embedded(kb):
    paper = kb.add("2401.00001v2", "researcher-1", topics=["Graphs"])["id"]
    kb.store_vectors([(chunk, vector(1.0, 0.0, 0.0)) for chunk, _ in kb.unembedded(1000)], "embedder")
    chunks = _chunks_of(kb, paper)
    assert kb.tag(paper, ["Jet images", "graphs"], "jang", "hunt") == ["graphs", "jet-images"]
    assert _chunks_of(kb, paper) == chunks and kb.unembedded(10) == []  # nothing to embed again
    assert kb.sync() == 0  # the index knows the folder as it is now
    assert [row["id"] for row in kb.documents(topic="jet-images")["documents"]] == [paper]
    assert json.loads((kb.documents_dir / paper / "meta.json").read_text())["topics"] == ["graphs", "jet-images"]
    last = json.loads((kb.folder / "log.jsonl").read_text().splitlines()[-1])
    assert (last["action"], last["by"], last["in"], last["reason"]) == ("topics", "jang", "hunt", "graphs, jet-images")
    lines = len((kb.folder / "log.jsonl").read_text().splitlines())
    assert kb.tag(paper, ["Graphs"], "jang") == ["graphs", "jet-images"]  # nothing new: nothing changes
    assert len((kb.folder / "log.jsonl").read_text().splitlines()) == lines
    kb.summarize(paper, "Graphs for jets.", "- They work.", "researcher-1")  # a summary may add no topic
    assert kb.get(paper)["topics"] == ["graphs", "jet-images"]
    kb.summarize(paper, "Graphs for jets.", "- They work.", "researcher-1", topics=["GNN", "Graphs", "jet tagging"])
    assert kb.get(paper)["topics"] == ["graphs", "jet-images", "gnn", "jet-tagging"]  # added to those there
    many = [f"topic {number}" for number in range(1, 13)]
    found = kb.summarize(paper, "Graphs for jets.", "- They work.", "researcher-1", topics=many)["topics"]
    assert len(found) == knowledge_module.TOPICS == 10 and found[:4] == ["graphs", "jet-images", "gnn", "jet-tagging"]
    kb.tag(paper, ["graphs", "jet-images", "gnn", "jet-tagging"], "jang", replace=True)  # back to those four
    assert kb.add("2401.00001v2", "researcher-1", topics=["Tracking"])["topics"] == [
        "graphs",
        "jet-images",
        "gnn",
        "jet-tagging",
        "tracking",
    ]
    chunks = _chunks_of(kb, paper)
    kb.store_vectors([(chunk, vector(1.0, 0.0, 0.0)) for chunk, _ in kb.unembedded(1000)], "embedder")
    assert kb.tag(paper, ["B tagging", "Tracking"], "jang", replace=True) == ["b-tagging", "tracking"]  # those alone
    assert _chunks_of(kb, paper) == chunks and kb.unembedded(10) == [] and kb.sync() == 0
    long = "Cosmology, Astro Particle, and Cosmic Ray physics: the largest of the review's sections"
    assert kb.tag(paper, [long], "jang", replace=True) == [
        "cosmology-astro-particle-and-cosmic-ray-physics-the-largest"
    ]
    with pytest.raises(KnowledgeError, match="no document"):
        kb.tag("arxiv-9999.99999", ["x"], "jang")


def test_the_todo_says_what_the_base_lacks_and_what_waits_for_a_summary(kb, web):
    paper = kb.add("2401.00001v2", "researcher-1", topics=["Charm"])["id"]  # its bibliography cites 2301.00002, a DOI
    web.pages[f"{API}?id_list=2301.00002&max_results=1"] = feed(("2301.00002v1", "Bottom quarks", "x"))
    found = kb.todo()
    assert found["wanted"] == [
        {"ref": "arxiv:2301.00002", "cited_by": 1, "title": "Bottom quarks"},  # its title, from arXiv
        {"ref": "doi:10.1000/xyz.1", "cited_by": 1, "title": ""},
    ]
    assert [entry["id"] for entry in found["unsummarized"]] == [paper]
    other = kb.add("2301.00002", "researcher-1")["id"]  # its record came with the todo: its source alone now
    found = kb.todo()
    assert [entry["ref"] for entry in found["wanted"]] == ["doi:10.1000/xyz.1"]
    assert [(entry["id"], entry["cited_by"]) for entry in found["unsummarized"]] == [(other, 1), (paper, 0)]
    kb.summarize(other, "Bottom.", "- B.", "researcher-1", topics=["b-quarks", "lhc", "hadrons"])
    assert [entry["id"] for entry in kb.todo()["unsummarized"]] == [paper]
    assert kb.todo(topic="charm")["wanted"] == [{"ref": "doi:10.1000/xyz.1", "cited_by": 1, "title": ""}]
    none = {"documents": 0, "without_summary": 0, "old_summary": 0, "few_topics": 0, "topics": 0, "small_topics": 0}
    assert kb.todo(topic="bottom") == {"wanted": [], "unsummarized": [], "topic": "bottom", "counts": none}
    kb.remove(other, "A test.", "jang")
    del web.pages[f"{API}?id_list=2301.00002&max_results=1"]  # arXiv does not answer: the ids, without titles
    assert kb.todo()["wanted"][0] == {"ref": "arxiv:2301.00002", "cited_by": 1, "title": ""}


def test_the_todo_counts_what_the_base_lacks(kb):
    def note(name: str, text: str) -> dict:
        content = base64.b64encode(f"<html><title>{name}</title><p>{text}</p></html>".encode()).decode()
        return kb.add("", "miham", content=content, filename=f"{name}.html", topics=["notes"])

    first, second, third = note("a", "One."), note("b", "Two."), note("c", "Three.")
    kb.summarize(first["id"], "A.", "- A.", "librarian-1", topics=["averaging", "weights"])
    kb.summarize(second["id"], "B.", "- B.", "librarian-1", topics=["averaging"])
    note("b", "Two, edited.")  # its summary is of an earlier version now
    counts = kb.todo()["counts"]
    assert counts == {
        "documents": 3, "without_summary": 1, "old_summary": 1, "few_topics": 2, "topics": 3, "small_topics": 2,
    }  # fmt: skip
    assert [entry["id"] for entry in kb.todo()["unsummarized"]] == sorted([second["id"], third["id"]])
    assert kb.todo(topic="weights")["counts"]["documents"] == 1  # of the topic alone


def test_a_merge_drops_one_topic_and_keeps_what_another_writer_added_since(kb):
    paper = kb.add("2401.00001v2", "researcher-1", topics=["zz-to-4l", "lhc"])["id"]
    kb.tag(paper, ["higgs"], "librarian-1")  # another writer, after the merger read [zz-to-4l, lhc]
    assert kb.tag(paper, ["zz-production"], "librarian-2", drop=["ZZ to 4l"]) == ["lhc", "higgs", "zz-production"]
    assert kb.tag(paper, [], "librarian-2", drop=["lhc", "absent"]) == ["higgs", "zz-production"]
    assert kb.tag(paper, ["lhc"], "librarian-2", drop=["lhc"]) == ["higgs", "zz-production"]  # off, as drop says
    lines = len((kb.folder / "log.jsonl").read_text().splitlines())
    assert kb.tag(paper, [], "librarian-2", drop=["absent"]) == ["higgs", "zz-production"]
    assert len((kb.folder / "log.jsonl").read_text().splitlines()) == lines  # nothing changed: nothing logged
    kb.tag(paper, [f"topic {number}" for number in range(10)], "jang", replace=True)  # full
    found = kb.tag(paper, ["kept"], "librarian-2", drop=["topic 3"])
    assert len(found) == 10 and "kept" in found and "topic-3" not in found  # dropped before the new one counts


def test_a_topic_merged_into_another_stays_merged_whatever_a_writer_read_before(kb, tmp_path):
    paper = kb.add("2401.00001v2", "researcher-1", topics=["zz-to-4l", "lhc", "higgs"])["id"]
    read = ["zz-to-4l", "lhc", "higgs"]  # a librarian read its list before the merge
    found = kb.merge_topic("ZZ to 4l", "zz-production", "curator-1", "run-2", "One process under two names.")
    assert found == {"old": "zz-to-4l", "kept": "zz-production", "moved": [paper], "short": []}
    assert kb.get(paper)["topics"] == ["lhc", "higgs", "zz-production"]
    assert kb.tag(paper, [*read, "jets"], "librarian-1", replace=True) == ["zz-production", "lhc", "higgs", "jets"]
    kb.summarize(paper, "## Introduction\n\nZZ.\n\n## Main points\n\n- 4l.", "- Seen.", "librarian-1",
                 topics=["zz-to-4l"])  # fmt: skip
    assert "zz-to-4l" not in kb.get(paper)["topics"]
    assert kb.search("", topic="zz-to-4l") == kb.search("", topic="zz-production")  # the old name finds the kept one
    kb.merge_topic("zz-production", "diboson", "curator-1", "", "ZZ is one of the dibosons.")
    assert kb.aliases() == {"zz-to-4l": "diboson", "zz-production": "diboson"}  # the first merge follows the second
    with pytest.raises(KnowledgeError, match="zz-to-4l was merged into diboson already"):
        kb.merge_topic("zz-to-4l", "lhc", "curator-1", "", "Again.")
    with pytest.raises(KnowledgeError, match="diboson and diboson are one topic already"):
        kb.merge_topic("diboson", "zz-production", "curator-1", "", "A circle.")
    with pytest.raises(KnowledgeError, match="Say why"):
        kb.merge_topic("lhc", "collider", "curator-1", "", " ")
    with pytest.raises(KnowledgeError, match="No document has topic lhcb"):  # such as a name written wrong
        kb.merge_topic("lhcb", "lhc", "curator-1", "", "The same.")
    assert "lhcb" not in kb.aliases()
    assert kb.merge_topic("higgs", "lhc", "curator-1", "", "Too few documents of its own.")["short"] == []
    assert kb.get(paper)["topics"] == ["lhc", "jets", "diboson"]  # it had both: 3 left
    assert kb.merge_topic("jets", "lhc", "curator-1", "", "Too broad apart.")["short"] == [paper]  # 2 left
    again = Knowledge(tmp_path / "knowledge_base", tmp_path / "again.db", kb.fetch)  # the index built anew
    try:
        assert again.aliases()["higgs"] == "lhc"
    finally:
        again.close()
    merges = [json.loads(line) for line in (kb.folder / "log.jsonl").read_text().splitlines()]
    assert next(line["changes"]["topic"] for line in merges if line["action"] == "merge") == [
        "zz-to-4l",
        "zz-production",
    ]


def test_a_summary_sent_back_with_what_the_base_writes_around_it_has_each_once(kb):
    paper = kb.add("2401.00001v2", "researcher-1", topics=["charm"])["id"]
    kb.summarize(paper, "## Introduction\n\nCharm.\n\n## Main points\n\n- Jets.", "- 1.2 times the SM.", "librarian-1")
    written = (kb.documents_dir / paper / "summary.md").read_text()
    kb.summarize(paper, written, "## Conclusions\n\n- 1.3 times the SM.", "librarian-2")  # the whole file, read back
    text = (kb.documents_dir / paper / "summary.md").read_text()
    headings = [line for line in text.splitlines() if line.startswith("#")]
    assert headings == ["# Summary", "## Introduction", "## Main points", "## Conclusions"]
    assert "1.3 times the SM." in text and "1.2 times" not in text and text.count("_By ") == 1
    inside = "## Introduction\n\nCharm.\n\n## Conclusions\n\n- Old.\n\n## Main points\n\n- Jets."
    kb.summarize(paper, inside, "- New.", "librarian-3")  # a section after its conclusions stays
    text = (kb.documents_dir / paper / "summary.md").read_text()
    assert "- Jets." in text and "- Old." not in text and text.count("## Conclusions") == 1
    with pytest.raises(KnowledgeError, match="Give both a summary and the conclusions"):
        kb.summarize(paper, "# Summary\n\n## Conclusions\n\n- Only these.", "- These.", "librarian-3")


def test_topics_are_short_lowercase_words_cut_after_a_whole_word():
    clean = knowledge_module.clean_topics
    assert clean(["Cosmology, Astro Particle, and Cosmic Ray physics", "H to bb", "#Graphs", "graphs", " ", 3]) == [
        "cosmology-astro-particle-and-cosmic-ray-physics", "h-to-bb", "graphs", "3",
    ]  # fmt: skip
    assert clean(["Parton Distribution Functions (and related)"]) == ["parton-distribution-functions-and-related"]
    assert clean(
        ["Machine learning for the theory of the strong interaction and of the lattice, in four dimensions"]
    ) == [
        "machine-learning-for-the-theory-of-the-strong-interaction"
    ]  # cut after a whole word, and not after a little one such as "and"
    word = "pneumonoultramicroscopicsilicovolcanoconiosis" * 2
    assert clean([f"{word} science"]) == [word[:64]]
    assert clean([f"topic {index}" for index in range(12)]) == [f"topic-{index}" for index in range(10)]  # 10 at most
    assert clean("not a list") == []


def vector(*values):
    return struct.pack(f"{len(values)}f", *values)


def edges_of(graph):
    """Return the edges of a graph of the knowledge base by the ids of their ends and their kind, with weights."""
    ids = [node["id"] for node in graph["nodes"]]
    return {(ids[source], ids[target], kind): weight for source, target, kind, weight in graph["edges"]}


def test_search_finds_by_words_and_by_meaning_and_close_documents_connect(kb):
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    other = kb.add("2301.00002", "researcher-1")["id"]
    pdf = kb.add("2402.00003", "researcher-1")["id"]
    [hit] = [found for found in kb.search("Yukawa") if found["id"] == paper]
    assert "«Yukawa»" in hit["passage"] and hit["section"] == "Introduction"
    hits = kb.search("how do I find the Yukawa coupling")  # by its words that mean something, not how, do, I, the
    assert [found["id"] for found in hits] == [paper]
    text = typed("The first line, on muons.\nThe second line, on muons too.")
    two = kb.add("", "jang", title="Lines", content=text, filename="lines.md")["id"]
    [lines] = [found for found in kb.search("muons") if found["id"] == two]
    assert "«muons»" in lines["passage"] and "\n" not in lines["passage"]  # on one line, for a list of results
    kb.remove(two, "Only for the test.", "jang")
    assert kb.search("nothing-like-this") == []
    # Vectors: the passages of the two quark papers close to each other, the jets far away.
    rows = kb.unembedded(1000)
    assert rows and rows[0][1].startswith("Charm at the LHC")  # the heads first
    owners = {chunk: doc for doc in (paper, other, pdf) for chunk in _chunks_of(kb, doc)}
    directions = {paper: (1.0, 0.0, 0.0), other: (0.9, 0.1, 0.0), pdf: (0.0, 0.0, 1.0)}
    kb.store_vectors([(chunk, vector(*directions[owners[chunk]])) for chunk, _ in rows], "embedder")
    assert kb.unembedded(10) == []
    found = kb.search("", vector=vector(0.0, 0.0, 1.0))
    assert found[0]["id"] == pdf and found[0]["score"] == round(1 / 60, 4)  # ranked by its best passage, first
    edges = edges_of(kb.graph())
    assert (*sorted((paper, other)), "similar") in edges
    assert not any(kind == "similar" and pdf in (source, target) for source, target, kind in edges)
    assert (other, "similar") in {(link["id"], link["kind"]) for link in kb.links(paper)}  # its own, not the graph's
    kb.remove(other, "Only for the test.", "researcher-1")
    assert kb._db.execute("SELECT COUNT(*) FROM similar").fetchone()[0] == 0  # it goes with its document
    kb.keep_vectors_of("another-embedder")  # another model: everything is embedded anew
    assert len(kb.unembedded(1000)) == len(rows) - len(owners) + sum(1 for doc in owners.values() if doc != other)


def test_a_search_finds_a_phrase_first_then_all_its_words_then_any(kb):
    noisy = "The background, the background fit and the background model. " * 6

    def add(title, body):
        return kb.add("", "jang", title=title, content=typed(f"{body}\n"), filename=f"{title}.md")["id"]

    common = [add(f"Backgrounds {index}", noisy) for index in range(3)]
    both = add("Both words", "A zero bias stream, apart from the background estimate.")
    phrase = add("The phrase", "We work at zero background, where one event is a discovery.")
    zero = add("Zero alone", "The zero bias trigger and the zero crossing.")
    found = [hit["id"] for hit in kb.search("zero background", k=6)]
    assert found[:2] == [phrase, both]  # the phrase, then both of its words, before the passages of one word alone
    assert set(found[2:]) == {*common, zero}
    [hit] = [hit for hit in kb.search("zero background") if hit["id"] == phrase]
    assert "«zero background»" in hit["passage"]  # marked as one
    assert knowledge_module._match("the zero  background") == [
        '"the zero background"*',
        '"zero"* AND "background"*',
        '"zero"* OR "background"*',
    ]
    assert knowledge_module._match("zero") == ['"zero"*'] and knowledge_module._match("  ") == []


def test_a_search_keeps_to_a_topic_and_a_find_to_the_passages_of_one_document(kb, monkeypatch):
    paper = kb.add("2401.00001v2", "researcher-1", topics=["Charm"])["id"]
    other = kb.add("2301.00002", "researcher-1", topics=["bottom"])["id"]
    text = (
        "## Setup\n\nThe detector, and the muons it sees.\n\n"
        "## Systematics\n\nThe muon tracks carry a systematic uncertainty of 2 percent.\n"
    )
    muons = kb.add("", "jang", title="Muon tracks", content=typed(text), filename="muons.md", topics=["charm"])["id"]

    def ids(**how):
        return [found["id"] for found in kb.search(**how)]

    assert set(ids(query="charm bottom muon")) == {paper, other, muons}
    assert set(ids(query="charm bottom muon", topic="Charm")) == {paper, muons}  # however the topic is written
    assert ids(query="charm bottom muon", topic="bottom") == [other] and ids(query="charm", topic="nowhere") == []
    owners = {chunk: doc for doc in (paper, other, muons) for chunk in _chunks_of(kb, doc)}
    directions = {paper: (1.0, 0.0, 0.0), other: (0.0, 1.0, 0.0), muons: (0.0, 0.3, 1.0)}
    kb.store_vectors([(chunk, vector(*directions[owners[chunk]])) for chunk, _ in kb.unembedded(1000)], "embedder")
    near = vector(0.0, 1.0, 0.1)
    assert ids(query="", vector=near)[:2] == [other, muons]
    assert ids(query="", vector=near, topic="charm") == [muons, paper]  # of a few documents, each passage measured
    monkeypatch.setattr(knowledge_module, "EXACT_DOCS", 0)  # of many, those among the nearest of the whole base
    assert ids(query="", vector=near, topic="charm") == [muons, paper]
    monkeypatch.setattr(knowledge_module, "NEAREST", len(_chunks_of(kb, other)))
    assert ids(query="", vector=near, topic="charm") == []  # beyond the nearest of the whole base, a topic's are lost
    found = kb.find(muons, "the systematic uncertainty of the tracks")
    assert found[0]["section"] == "Systematics" and "«systematic»" in found[0]["snippet"]
    whole = (kb.documents_dir / muons / "text.md").read_text()
    assert whole[found[0]["offset"] :].startswith("The muon tracks carry")  # where to read on from
    assert {item["text"] for item in found} <= {piece for _, piece in knowledge_module.passages(whole, False)}
    by_meaning = kb.find(muons, "", vector=vector(0.0, 0.3, 1.0))
    assert by_meaning and all(item["snippet"] for item in by_meaning)  # its own passages, by meaning alone
    with pytest.raises(KnowledgeError, match="No document"):
        kb.find("arxiv-9999.99999", "muons")


def test_a_search_of_the_whole_base_by_meaning_waits_for_no_write_and_index_md_is_written_once_later(kb, monkeypatch):
    monkeypatch.setattr(knowledge_module, "INDEX_WAIT", 1.0)
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    other = kb.add("2301.00002", "researcher-1")["id"]
    owners = {chunk: doc for doc in (paper, other) for chunk in _chunks_of(kb, doc)}
    directions = {paper: (1.0, 0.0, 0.0), other: (0.0, 1.0, 0.0)}
    kb.store_vectors([(chunk, vector(*directions[owners[chunk]])) for chunk, _ in kb.unembedded(1000)], "embedder")
    assert kb._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"  # a reader reads beside the writer
    held, done = threading.Event(), threading.Event()

    def write():  # as a write that takes long, such as files on a slow shared disk
        with kb._lock:
            held.set()
            done.wait(10)

    writer = threading.Thread(target=write)
    writer.start()
    held.wait(5)
    try:
        start = time.monotonic()
        near = kb._nearest(vector(1.0, 0.0, 0.0), 2)
        assert time.monotonic() - start < 2 and [owners[chunk] for chunk in near] == [paper, paper]
    finally:
        done.set()
        writer.join(5)
    assert kb.search("", vector=vector(0.0, 1.0, 0.0))[0]["id"] == other  # the whole search, with its locked parts
    # INDEX.md: written out of the lock, once for all the changes of a while.
    kb.flush_index()
    if kb._index_writer is not None:
        kb._index_writer.join(10)
    written = []
    text_of = kb._index_text

    def counted_text():
        written.append(1)
        return text_of()

    monkeypatch.setattr(kb, "_index_text", counted_text)
    kb.edit(paper, {"title": "Charm, again"}, "A test.", "jang")
    kb.edit(other, {"title": "Bottom, again"}, "A test.", "jang")
    assert "Charm, again" not in (kb.folder / "INDEX.md").read_text()  # not yet
    assert kb._index_writer is not None
    kb._index_writer.join(10)
    index = (kb.folder / "INDEX.md").read_text()
    assert "Charm, again" in index and "Bottom, again" in index and written == [1]
    kb.edit(paper, {"title": "Charm, at last"}, "A test.", "jang")
    kb.close()  # what lags is written as the base closes
    assert "Charm, at last" in (kb.folder / "INDEX.md").read_text()


def test_a_search_keeps_to_a_kind_and_a_time_lists_without_a_query_and_reranks_the_best_passages(kb):
    old = kb.add("2301.00002", "researcher-1")["id"]  # of 2023-01, by its number
    paper = kb.add("2401.00001v2", "researcher-1")["id"]  # of 2024-01, on charm
    talk = kb.add("", "jang", title="Charm jets", content=typed("Charm jets, tagged."), filename="talk.md")["id"]
    kb.edit(talk, {"date": "2024-06-15"}, "Its meeting.", "jang")
    kb._db.execute("UPDATE documents SET url = 'https://indico.cern.ch/event/1/', line = 'On charm.' WHERE id = ?",
                   (talk,))  # fmt: skip
    notes = kb.add("", "jang", title="Notes on charm", content=typed("Charm, in short."), filename="notes.md")["id"]
    kb._db.execute("UPDATE documents SET year = '2024', date = '' WHERE id = ?", (notes,))
    loose = kb.add("", "jang", title="Loose notes", content=typed("Charm, of no time."), filename="loose.md")["id"]
    kb._db.execute("UPDATE documents SET year = '', date = '' WHERE id = ?", (loose,))

    def ids(**how):
        return [found["id"] for found in kb.search(**how)]

    assert ids(query="", k=10) == [talk, paper, notes, old, loose]  # the newest first, a year after its days
    assert ids(query="", k=2, sort="added") == [loose, notes]
    assert kb.search("", k=1)[0]["passage"] == "On charm."  # its line
    assert ids(query="", kind="talk") == [talk] and ids(query="", kind="arxiv") == [paper, old]
    assert ids(query="", since="2024-06") == [talk, notes]  # each as closely as both are known
    assert ids(query="", until="2024-01") == [paper, notes, old]
    assert ids(query="", since="2024-01-20", until="2024", kind="file") == [talk, notes]
    assert set(ids(query="charm")) == {paper, talk, notes, loose}
    assert set(ids(query="charm", since="2024-02")) == {talk, notes}
    assert ids(query="charm", sort="newest") == [talk, paper, notes, loose]
    asked = []

    def rerank(query, texts):
        asked.append((query, texts))
        return [float(text.startswith("Loose notes\n\n")) for text in texts]

    assert ids(query="charm", k=1, rerank=rerank) == [loose] and asked[0][0] == "charm"
    assert len(asked[0][1]) == 4  # the best passage of each document found, by words alone here
    assert ids(query="charm", rerank=lambda query, texts: None) == ids(query="charm")  # it cannot: as fused
    when = {"id": "arxiv-hep-ph_9909265", "kind": "arxiv", "date": "", "year": "1999"}
    assert knowledge_module.when_of(when) == "1999-09"  # a number of before 2007
    for how, said in (({"since": "2024/06"}, "since 2024/06 is no date"), ({"kind": "paper"}, "No kind paper"),
                      ({"sort": "oldest"}, "No order oldest")):  # fmt: skip
        with pytest.raises(KnowledgeError, match=said):
            kb.search("charm", **how)


def _chunks_of(kb, doc):
    """Return the passages of `doc` that are embedded: all but the names of its authors."""
    return [row[0] for row in kb._db.execute("SELECT rowid FROM chunks WHERE doc = ? AND part != 'authors'", (doc,))]


def test_removal_goes_to_the_trash_and_the_index_follows_the_folder(kb, tmp_path, web, monkeypatch):
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    other = kb.add("2301.00002", "researcher-1")["id"]
    with pytest.raises(KnowledgeError, match="Say why"):
        kb.remove(paper, " ", "researcher-1")
    said = kb.remove(paper, "A duplicate of a newer version.", "researcher-1", "hunt")
    assert said.startswith(f"{paper} went to .trash/{paper}-") and not (kb.documents_dir / paper).exists()
    [trashed] = [path for path in kb.trash.iterdir() if path.name.startswith(f"{paper}-")]
    assert (trashed / "meta.json").is_file() and (trashed / "source" / "main.tex").is_file()  # to take back by hand
    assert [found["id"] for found in kb.documents()["documents"]] == [other]
    last = json.loads((kb.folder / "log.jsonl").read_text().splitlines()[-1])
    assert (last["action"], last["reason"]) == ("remove", "A duplicate of a newer version.")
    with monkeypatch.context() as within:  # the same document removed twice within a second: each in a place of its own
        within.setattr(knowledge_module.time, "strftime", lambda *args: "20261109-170000")
        for _ in range(2):
            kb.remove(kb.add("2402.00003", "researcher-1")["id"], "Twice.", "jang")
    assert len(list(kb.trash.glob("arxiv-2402.00003-*"))) == 2
    # By hand: a summary written in the folder, and a folder deleted. The index follows at the next sync.
    gone = kb.add("2402.00003", "researcher-1")["id"]
    (kb.documents_dir / other / "summary.md").write_text("# Summary\n\nBottom, by hand.\n")
    __import__("shutil").rmtree(kb.documents_dir / gone)
    assert kb.sync() == 2 and kb.search("hand")[0]["id"] == other
    assert [found["id"] for found in kb.documents()["documents"]] == [other]
    kb.close()
    (tmp_path / "knowledge.db").unlink()  # the index is rebuilt from the folder
    fresh = Knowledge(kb.folder, tmp_path / "knowledge.db", web)
    try:
        assert (
            fresh.documents()["documents"] == []
            and fresh.sync() == 1
            and [found["id"] for found in fresh.documents()["documents"]] == [other]
        )
    finally:
        fresh.close()


def test_a_document_is_read_page_by_page_and_only_inside_its_folder(kb, monkeypatch):
    monkeypatch.setattr(knowledge_module, "READ_CHARS", 40)
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    first = kb.read(paper)  # its text, without a summary
    assert (
        first.startswith("# Charm at the LHC") and "[" in first and "more characters: read on with offset 40]" in first
    )
    assert kb.read(paper, "source/main.tex").startswith("\\documentclass{article}")
    with pytest.raises(KnowledgeError, match="past its end"):
        kb.read(paper, "source/main.tex", 10**8)
    with pytest.raises(KnowledgeError, match="has no file"):
        kb.read(paper, "../../INDEX.md")  # there, but outside the document's folder
    with pytest.raises(KnowledgeError, match="no document"):
        kb.read("../etc")
    pdf = kb.add("2402.00003", "researcher-1")["id"]
    with pytest.raises(KnowledgeError, match="is a PDF"):
        kb.read(pdf, "paper.pdf")


def test_a_find_in_a_file_gives_its_lines_with_the_words_and_where_to_read_on(kb, monkeypatch):
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    source = kb.documents_dir / paper / "source" / "refs.bib"
    source.write_text("@article{one,\n  title={Charm},\n}\n@misc{kuchaiev2019nemo,\n  title={NeMo: a toolkit},\n}\n")
    [found] = kb.find_in(paper, "source/refs.bib", "Kuchaiev2019NeMo")  # in any case
    assert found["section"] == "line 4" and found["snippet"] == "@misc{kuchaiev2019nemo,"
    assert found["text"] == "  title={Charm},\n}\n@misc{kuchaiev2019nemo,\n  title={NeMo: a toolkit},\n}"  # and around
    assert kb.read(paper, "source/refs.bib", found["offset"]).startswith("  title={Charm},")  # read on from there
    best = kb.find_in(paper, "source/refs.bib", "nemo toolkit")
    assert [item["section"] for item in best] == ["line 5", "line 4"]  # both words first
    assert kb.find_in(paper, "source/refs.bib", "bottom") == []
    with pytest.raises(KnowledgeError, match="has no file"):
        kb.find_in(paper, "../../INDEX.md", "charm")  # outside its folder
    pdf = kb.add("2402.00003", "researcher-1")["id"]
    with pytest.raises(KnowledgeError, match="is a PDF"):
        kb.find_in(pdf, "paper.pdf", "charm")


def test_a_search_for_many_documents_finds_them_however_many_passages_the_first_have(kb, monkeypatch):
    monkeypatch.setattr(knowledge_module, "HITS", 4)
    long = "\n\n".join(f"## Part {n}\n\nThe charm quark, again and again, part {n}." for n in range(12))
    many = kb.add("", "jang", title="Charm, at length", content=typed(long), filename="long.md")["id"]
    others = [
        kb.add("", "jang", title=f"Note {n}", content=typed(f"A note on charm, number {n}."), filename=f"n{n}.md")["id"]
        for n in range(5)
    ]
    assert {found["id"] for found in kb.search("charm", k=6)} == {many, *others}  # not the long one's passages alone
    kb.store_vectors([(chunk, vector(1.0, 0.0, 0.0)) for chunk, _ in kb.unembedded(1000)], "embedder")
    assert len(kb.search("", k=5000, vector=vector(1.0, 0.0, 0.0))) == 6  # by meaning, within the index's limit


def test_a_document_downloads_as_it_came_under_a_name_a_laptop_keeps(kb):
    pdf = kb.add("2402.00003", "researcher-1")["id"]  # an arXiv paper without a TeX source: its PDF
    path, name = kb.download(pdf)
    assert path == kb.documents_dir / pdf / "paper.pdf" and name.endswith(".pdf") and kb.get(pdf)["download"] == name
    kb.edit(pdf, {"title": 'Charm: a/b "test"?'}, "A title with a slash.", "researcher-1")
    assert kb.download(pdf)[1] == "Charm a b test.pdf"  # what no file name holds, left out
    paper = kb.add("2401.00001v2", "researcher-1")["id"]  # kept as its TeX source: arXiv has its PDF
    assert kb.get(paper)["download"] == ""
    with pytest.raises(KnowledgeError, match="keeps no file as it came"):
        kb.download(paper)
    note = kb.add("", "jang", title="Fit notes", content=typed("# Fit\n\nOne fit."), filename="fit-notes.md")["id"]
    assert kb.download(note) == (kb.documents_dir / note / "text.md", "fit-notes.md")  # its text, under its name
    html = __import__("base64").b64encode(b"<html><title>Slides</title><p>The talk.</p></html>").decode()
    slides = kb.add("", "jang", content=html, filename="talk.html")["id"]
    assert kb.download(slides)[1] == "talk.html"


def test_an_arxiv_search_marks_the_papers_the_base_has(kb, web):
    query = f"{API}?search_query=ti%3Acharm&start=0&max_results=5&sortBy=relevance"
    web.pages[query] = feed(("2401.00001v2", "Charm at the LHC", "x"), ("2501.00009v1", "More charm", "y"))
    kb.add("2401.00001v2", "researcher-1")
    found = kb.arxiv_search("ti:charm", 5)
    assert [(entry["id"], entry["in_base"]) for entry in found] == [("2401.00001", True), ("2501.00009", False)]
    with pytest.raises(KnowledgeError, match="Say what"):
        kb.arxiv_search(" ")


def test_a_paper_an_arxiv_search_found_costs_arxiv_its_files_alone(kb, web):
    abstract = "We study bottom quarks. " * 40  # longer than the 600 characters a search shows of it
    query = f"{API}?search_query=ti%3Abottom&start=0&max_results=5&sortBy=relevance"
    web.pages[query] = feed(("2301.00002v1", "Bottom quarks", abstract))
    assert [entry["id"] for entry in kb.arxiv_search("ti:bottom", 5)] == ["2301.00002"]
    web.asked.clear()
    added = kb.add("arXiv:2301.00002", "researcher-1")
    assert web.asked == [SOURCE.format(id="2301.00002")]  # its source alone: the search brought its record
    assert added["title"] == "Bottom quarks" and added["abstract"] == " ".join(abstract.split())  # the whole of it


def test_the_same_arxiv_search_within_the_hour_takes_its_last_answer(kb, web, monkeypatch):
    query = f"{API}?search_query=ti%3Acharm&start=0&max_results=5&sortBy=relevance"
    web.pages[query] = feed(("2401.00001v2", "Charm at the LHC", "x"), ("2501.00009v1", "More charm", "y"))
    assert [entry["in_base"] for entry in kb.arxiv_search("ti:charm", 5)] == [False, False]
    kb.add("2401.00001v2", "researcher-1")
    web.asked.clear()
    again = kb.arxiv_search("ti:charm", 5)
    assert web.asked == [] and [(entry["id"], entry["in_base"]) for entry in again] == [
        ("2401.00001", True),
        ("2501.00009", False),
    ]  # arXiv's answer of a minute ago, with the base as it is now
    later = knowledge_module.time.monotonic() + knowledge_module.SEARCH_SECONDS + 1
    monkeypatch.setattr(knowledge_module.time, "monotonic", lambda: later)
    kb.arxiv_search("ti:charm", 5)
    assert web.asked == [query]  # an hour on: arXiv again


def test_the_records_kept_for_adds_are_the_newest(kb, web, monkeypatch):
    monkeypatch.setattr(knowledge_module, "RECORDS_KEPT", 1)
    query = f"{API}?search_query=ti%3Aquarks&start=0&max_results=5&sortBy=relevance"
    web.pages[query] = feed(("2301.00002v1", "Bottom quarks", "x"), ("2401.00001v2", "Charm at the LHC", "y"))
    kb.arxiv_search("ti:quarks", 5)
    web.asked.clear()
    kb.add("2301.00002", "researcher-1")
    assert web.asked[0] == f"{API}?id_list=2301.00002"  # the older record is gone: arXiv is asked for it


def test_a_doi_brings_its_record_and_page_and_an_arxiv_doi_its_paper(kb, web):
    doi = "10.1000/xyz.1"
    record = {"title": "A journal paper", "author": [{"given": "C.", "family": "Author"}],
              "issued": {"date-parts": [[2023, 5]]}, "container-title": "Phys. Rev. D"}  # fmt: skip
    web.pages[f"https://doi.org/{doi}"] = Page(
        "https://journals.example.org/abs/1",
        "text/html",
        b"<title>x</title><p>" + b"The abstract page. " * 10 + b"</p>",
    )
    calls = []

    def answer(url, headers):
        calls.append(headers.get("Accept", ""))
        if "csl+json" in headers.get("Accept", ""):
            return Page(url, "application/json", json.dumps(record).encode())
        return web(url, headers)

    kb.fetch = answer
    found = kb.add(f"https://doi.org/{doi}", "researcher-1")
    assert (found["kind"], found["title"], found["authors"], found["year"]) == (
        "doi", "A journal paper", ["C. Author"], "2023",
    )  # fmt: skip
    assert found["url"] == "https://journals.example.org/abs/1" and calls[0].startswith(
        "application/vnd.citationstyles"
    )
    kb.fetch = web
    web.pages[f"{API}?id_list=2401.00001"] = feed(("2401.00001v2", "Charm at the LHC", "x"))
    web.pages[SOURCE.format(id="2401.00001")] = tar({"main.tex": MAIN})
    assert kb.add("doi:10.48550/arXiv.2401.00001", "researcher-1")["id"] == "arxiv-2401.00001"


def test_a_pdf_given_with_a_doi_becomes_the_doi_document_and_keeps_its_summary_and_corrections(kb, web):
    doi = "10.1016/0010-4655(94)90120-1"
    record = {"title": "JETNET 3.0", "author": [{"given": "Carsten", "family": "Peterson"}],
              "issued": {"date-parts": [[1994]]}, "container-title": "Comput. Phys. Commun."}  # fmt: skip
    wall = b"<html><title>Just a moment...</title><p>Checking your browser. Enable JavaScript.</p></html>"
    web.pages[f"https://doi.org/{doi}"] = Page("https://www.sciencedirect.com/x", "text/html", wall)

    def answer(url, headers):
        if "csl+json" in headers.get("Accept", ""):
            return Page(url, "application/json", json.dumps(record).encode())
        return web(url, headers)

    kb.fetch = answer
    doc = kb.add(doi, "librarian-1")["id"]  # its site's bot check: the record alone
    kb.summarize(doc, "A neural network package.", "It trains networks.", "librarian-1", topics=["neural-networks"])
    kb.edit(doc, {"year": "1993"}, "The preprint is of December 1993", "jang")
    pdf = __import__("base64").b64encode(b"%PDF-1.4 the preprint").decode()
    found = kb.add(f"doi:{doi}", "jang", content=pdf, filename="jetnet3.pdf")
    folder = kb.documents_dir / doc
    assert found["id"] == doc and found["kind"] == "doi" and found["title"] == "JETNET 3.0"  # the DOI's document
    assert (folder / "paper.pdf").read_bytes() == b"%PDF-1.4 the preprint" and not (folder / "page.html").exists()
    assert "The PDF text: jets and their energy." in (folder / "text.md").read_text()  # its text now
    assert "A neural network package." in (folder / "summary.md").read_text() and found["year"] == "1993"
    meta = json.loads((folder / "meta.json").read_text())
    assert (meta["doi"], meta["source"], meta["topics"]) == (doi, f"doi:{doi}", ["neural-networks"])
    assert [entry["id"] for entry in kb.documents()["documents"]] == [doc]  # no second document of its file
    plain = kb.add("", "jang", content=pdf, filename="jetnet3.pdf")
    assert plain["kind"] == "file" and plain["id"] != doc  # without a DOI, a file of its own


def test_a_person_adds_a_file_and_bad_sources_are_refused(kb):
    content = __import__("base64").b64encode(b"<html><title>Slides</title><p>The talk.</p></html>").decode()
    found = kb.add("", "jang", content=content, filename="talk.html")
    assert found["kind"] == "file" and found["title"] == "Slides"
    with pytest.raises(KnowledgeError, match="Name a source"):
        kb.add("just words", "jang")
    with pytest.raises(KnowledgeError, match="external sources only"):  # a title alone, as a note was, is no source
        kb.add("", "jang", title="What we learned")


def test_a_file_added_again_under_its_name_replaces_its_document_in_place(kb):
    def note(text: str) -> str:
        return base64.b64encode(f"<html><title>Averaging</title><p>{text}</p></html>".encode()).decode()

    first = kb.add("", "miham", content=note("The first version."), filename="kb-note.html")
    kb.summarize(first["id"], "How to average.", "- Weights.", "librarian-1", topics=["averaging"])
    edited = kb.add("", "miham", content=note("The second version."), filename="kb-note.html", topics=["f9-notes"])
    assert edited["id"] == first["id"]  # as a page added again: its summary and topics stay, its text is of now
    assert edited["summary"].startswith("# Summary\n\nHow to average.")
    assert edited["topics"] == ["averaging", "f9-notes"]
    text = (kb.documents_dir / first["id"] / "text.md").read_text()
    assert "The second version." in text and "The first version." not in text
    assert [row["id"] for row in kb.documents()["documents"]] == [first["id"]]
    # Its summary is of the first version, and says so: the librarian's list names it, to summarize it again.
    assert edited["summary_old"] and kb.documents()["documents"][0]["summary_old"]
    assert [(entry["id"], entry["old"]) for entry in kb.todo()["unsummarized"]] == [(first["id"], True)]
    assert kb.add("", "miham", content=note("The second version."), filename="kb-note.html")["summary_old"]
    kb.summarize(first["id"], "How to average two ways.", "- Weights.", "librarian-2")
    assert "summary_old" not in kb.get(first["id"]) and kb.todo()["unsummarized"] == []
    same = kb.add("", "miham", content=note("The second version."), filename="kb-note.html")
    assert "summary_old" not in same  # the same text: its summary is of now
    theirs = kb.add("", "jang", content=note("Another note."), filename="kb-note.html")  # another user's
    other = kb.add("", "miham", content=note("The first version."), filename="kb-other.html")  # another name
    assert len({first["id"], theirs["id"], other["id"]}) == 3
    # The address of a copy of it, as its source, is where the document links.
    copy = "https://gitlab.cern.ch/miham/notes/-/blob/main/kb-note.md"
    linked = kb.add(copy, "miham", content=note("The third version."), filename="kb-note.html")
    assert linked["id"] == first["id"] and linked["url"] == copy and linked["source"] == "kb-note.html"
    assert "url" not in other
    titled = kb.add("", "miham", title="Fit notes", content=typed("# Fit\n\nOne fit."), filename="fit.md")
    assert kb.add("", "miham", content=typed("# Fit\n\nTwo fits."), filename="fit.md")["title"] == "Fit notes"
    renamed = kb.add("", "miham", title="Fits", content=typed("# Fit\n\nTwo fits."), filename="fit.md")
    assert (renamed["id"], renamed["title"]) == (titled["id"], "Fits")  # a title given again replaces it
    retitled = kb.add("", "miham", content=note("The third version."), filename="kb-note.html")
    assert retitled["title"] == "Averaging"  # its text's own title, as before


def test_a_site_that_cannot_be_reached_says_why_as_a_knowledge_error(monkeypatch):
    monkeypatch.setattr(knowledge_module, "public", lambda url: None)  # no name lookup in the test

    def stream(client, method, url):
        raise knowledge_module.httpx.ConnectError("[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] handshake failure")

    monkeypatch.setattr(knowledge_module.httpx.Client, "stream", stream)
    with pytest.raises(KnowledgeError, match=r"https://example\.org/paper could not be fetched: ConnectError: \[SSL"):
        knowledge_module.fetch("https://example.org/paper")  # not a traceback in the daemon's log


def test_only_public_addresses_are_fetched():
    for url in ("http://127.0.0.1:8480/api/front", "http://localhost/x", "ftp://example.org/x", "http://10.0.0.1/"):
        with pytest.raises(KnowledgeError):
            public(url)


def own_clock(monkeypatch, now, sleep):
    """Give the knowledge base a clock of its own, at `now[0]`, whose sleep is `sleep`: the other threads of the
    test process, such as those an earlier test left running, keep the real one, and sleep on none of these.
    """
    clock = types.SimpleNamespace(**{name: getattr(time, name) for name in dir(time) if not name.startswith("_")})
    clock.monotonic = lambda: now[0]
    clock.sleep = sleep
    monkeypatch.setattr(knowledge_module, "time", clock)


def test_the_requests_to_arxiv_are_spaced_out(kb, monkeypatch):
    monkeypatch.setattr(knowledge_module, "ARXIV_GAP", 3.0)
    now = [100.0]
    slept = []
    own_clock(monkeypatch, now, lambda seconds: slept.append(round(seconds, 3)))
    kb.add("2301.00002", "researcher-1")  # its record, then its source: the second waits
    assert slept == [0.0, 3.0]
    web = kb.fetch

    def slow(url, headers):
        now[0] += 2.0  # an answer that takes 2 of the 3 seconds
        return web(url, headers)

    kb.fetch = slow
    slept.clear()
    now[0] += 10.0
    kb.add("2402.00003", "researcher-1")
    assert slept == [0.0, 1.0]  # 3 seconds from the start of the request before: its answer took 2


class Turns(threading.Condition):
    """A condition that counts the threads that wait on it."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = 0

    def wait(self, timeout=None):
        self.waiting += 1
        try:
            return super().wait(timeout)
        finally:
            self.waiting -= 1


def test_an_arxiv_search_goes_before_the_requests_that_wait_with_it(kb, web):
    query = f"{API}?search_query=ti%3Abottom&start=0&max_results=5&sortBy=relevance"
    web.pages[query] = feed(("2301.00002v1", "Bottom quarks", "x"))
    first, files = (f"{API}?id_list={paper}&max_results=1" for paper in ("2401.00001", "2402.00003"))
    web.pages[first] = feed(("2401.00001v2", "Charm at the LHC", "y"))
    web.pages[files] = feed(("2402.00003v1", "Jets", "z"))
    holding, let_go = threading.Event(), threading.Event()
    started = []
    plain = kb.fetch

    def fetch(url, headers):
        started.append(url)
        if url == first:
            holding.set()
            let_go.wait(10)
        return plain(url, headers)

    kb.fetch = fetch
    kb._arxiv_turn = turns = Turns()
    threads = [threading.Thread(target=kb.prefetch, args=(["2401.00001"],))]
    threads[0].start()
    assert holding.wait(10)  # the first request has arXiv's turn
    threads.append(threading.Thread(target=kb.prefetch, args=(["2402.00003"],)))
    threads[1].start()
    deadline = time.monotonic() + 10
    while turns.waiting < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    threads.append(threading.Thread(target=kb.arxiv_search, args=("ti:bottom", 5)))
    threads[2].start()
    while turns.waiting < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert turns.waiting == 2  # the records of the adds to come, then a search, wait for it
    let_go.set()
    for thread in threads:
        thread.join(10)
    assert started == [first, query, files]  # the search first: an agent waits for its answer


def test_a_busy_site_says_so_with_how_long_to_wait(monkeypatch):
    monkeypatch.setattr(knowledge_module, "public", lambda url: None)  # no name lookup in the test
    answers = [(429, {"Retry-After": "30"}), (503, {}), (429, {"Retry-After": "Fri, 27 Nov 2026 18:00:00 GMT"})]

    @contextlib.contextmanager
    def stream(client, method, url):
        status, headers = answers.pop(0)
        yield httpx.Response(status, headers=headers, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx.Client, "stream", stream)
    waits = []
    for _ in range(3):
        with pytest.raises(Busy, match=r"https://export\.arxiv\.org/api/query answered HTTP (429|503)\.") as busy:
            knowledge_module.fetch("https://export.arxiv.org/api/query")
        waits.append(busy.value.wait)
    assert waits == [30.0, 0.0, 0.0]  # a date is no number of seconds


def busy_arxiv(kb, monkeypatch, url, answers):
    """Make arXiv busy at `url` for `kb`: its next requests there answer `answers`, Busy errors, before the page of
    the web comes. Return the seconds slept, on a clock that moves only when the base sleeps.
    """
    now = [100.0]
    slept = []

    def sleep(seconds):
        slept.append(round(seconds, 3))
        now[0] += seconds

    own_clock(monkeypatch, now, sleep)
    web = kb.fetch

    def fetch(asked, headers):
        if asked == url and answers:
            web.asked.append(asked)
            raise answers.pop(0)
        return web(asked, headers)

    kb.fetch = fetch
    return slept


def test_a_busy_arxiv_is_left_alone_for_a_while_then_asked_again(kb, web, monkeypatch):
    record = f"{API}?id_list=2301.00002"
    busy = [Busy(f"{record} answered HTTP 429.", 40.0), Busy(f"{record} answered HTTP 503.", 1000.0)]
    slept = busy_arxiv(kb, monkeypatch, record, busy)
    assert kb.add("2301.00002", "researcher-1")["id"] == "arxiv-2301.00002"
    # As long as its Retry-After asks, above the first wait, and the last wait at most; then the source in turn.
    assert slept == [0.0, 40.0, 180.0, 0.0]
    assert web.asked == [record, record, record, SOURCE.format(id="2301.00002")]


def test_an_arxiv_still_busy_after_its_waits_fails_the_add_and_is_not_asked_for_the_pdf(kb, web, monkeypatch):
    source = SOURCE.format(id="2301.00002")
    slept = busy_arxiv(kb, monkeypatch, source, [Busy(f"{source} answered HTTP 429.", 0.0) for _ in range(5)])
    with pytest.raises(Busy, match=r"e-print/2301\.00002 answered HTTP 429"):
        kb.add("2301.00002", "researcher-1")
    assert slept == [0.0, 0.0, 15.0, 60.0, 180.0]  # the record, then the source: at once, then after each wait
    assert web.asked == [f"{API}?id_list=2301.00002", source, source, source, source]
    assert kb.documents()["total"] == 0


def test_the_user_who_added_a_document_is_kept_and_named_for_the_documents_from_before(kb, tmp_path, web):
    owners = {"charm-hunt": "ana"}
    kb.owner_of = owners.get
    mine = kb.add("2401.00001v2", "jang")
    theirs = kb.add("2301.00002", "researcher-1", "charm-hunt")
    assert (mine["user"], theirs["user"]) == ("jang", "ana")  # an agent adds for the owner of its subforum
    assert (knowledge_module.added_by(theirs), knowledge_module.added_by(mine)) == ("ana (researcher-1 in charm-hunt)", "jang")  # fmt: skip
    assert knowledge_module.added_by({}) == "?"
    assert [row["user"] for row in kb.documents("user")["documents"]] == ["ana", "jang"]
    assert [row["user"] for row in kb.documents("user", "desc")["documents"]] == ["jang", "ana"]
    # An index from before the users were kept: the column comes, and fill_users names them, their vectors kept.
    for doc in (mine["id"], theirs["id"]):
        path = kb.documents_dir / doc / "meta.json"
        path.write_text(
            json.dumps({key: value for key, value in json.loads(path.read_text()).items() if key != "user"})
        )
    kb.close()
    old = tmp_path / "old.db"
    db = sqlite3.connect(old)
    db.executescript(knowledge_module.SCHEMA.replace(", user TEXT NOT NULL DEFAULT ''", ""))
    db.close()
    base = Knowledge(kb.folder, old, web)  # without the owners of the subforums yet
    assert "user" in {row[1] for row in base._db.execute("PRAGMA table_info(documents)")}
    assert base.sync() == 2
    assert {row["id"]: row["user"] for row in base.documents()["documents"]} == {mine["id"]: "jang", theirs["id"]: ""}
    base.store_vectors([(chunk, vector(1.0, 0.0)) for chunk, _ in base.unembedded(1000)], "embedder")
    base.owner_of = owners.get
    assert base.fill_users() == 1 and base.fill_users() == 0
    assert json.loads((base.documents_dir / theirs["id"] / "meta.json").read_text())["user"] == "ana"
    assert base.sync() == 0 and base.unembedded(10) == []  # nothing indexed or embedded again
    assert {row["id"]: row["user"] for row in base.documents()["documents"]} == {
        mine["id"]: "jang",
        theirs["id"]: "ana",
    }
    base.close()


def test_many_vectors_are_stored_a_few_at_a_time_and_a_search_goes_between(kb, monkeypatch):
    kb.add("2401.00001v2", "researcher-1")
    kb.add("2301.00002", "researcher-1")
    monkeypatch.setattr(knowledge_module, "STORE_ROWS", 2)
    rows = [(chunk, vector(1.0, 0.1)) for chunk, _ in kb.unembedded(1000)]
    assert len(rows) > 4
    left = []

    def pause(seconds):
        other = threading.Thread(target=lambda: left.append(len(kb.unembedded(1000))), daemon=True)  # takes the lock
        other.start()
        other.join(5)

    monkeypatch.setattr(knowledge_module.time, "sleep", pause)
    kb.store_vectors(rows, "embedder")
    assert left == list(range(len(rows) - 2, 0, -2)) and kb.unembedded(10) == []
    kb.store_vectors([], "another")  # nothing to store: the vectors stay
    assert kb.unembedded(10) == []


def test_a_portion_of_vectors_that_fails_leaves_none_of_it_and_the_index_open(kb, monkeypatch):
    kb.add("2401.00001v2", "researcher-1")
    rows = [(chunk, vector(1.0, 0.1)) for chunk, _ in kb.unembedded(1000)]
    with pytest.raises(sqlite3.Error):
        kb.store_vectors([*rows[:-1], (rows[-1][0], b"no vector")], "embedder")
    assert len(kb.unembedded(1000)) == len(rows)  # all wait still
    kb.store_vectors(rows, "embedder")
    assert kb.unembedded(10) == []


def test_the_documents_close_in_meaning_are_found_again_once_when_their_rule_changes(kb):
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    other = kb.add("2301.00002", "researcher-1")["id"]
    kb.store_vectors([(chunk, vector(1.0, 0.1)) for chunk, _ in kb.unembedded(1000)], "embedder")
    assert kb.renear() == 0  # found by the rule of now already, as they were embedded
    kb._db.execute("DELETE FROM similar")
    kb._db.execute("UPDATE meta SET value = '3:0.6' WHERE key = 'neighbours'")  # by the rule of before
    assert kb.renear() == 2 and kb.renear() == 0  # once, then no more
    assert [(row[0], row[1]) for row in kb._db.execute("SELECT a, b FROM similar")] == [tuple(sorted((paper, other)))]


def test_a_head_is_its_title_abstract_and_summary_and_names_are_found_by_their_words_alone(kb):
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    other = kb.add("2301.00002", "researcher-1")["id"]
    collaboration = [f"Author {number}" for number in range(1, 2001)]
    kb.edit(paper, {"authors": collaboration}, "The paper names them.", "librarian-1")  # its text says them too

    def head(doc):
        query = "SELECT c.text FROM documents d JOIN chunks c ON c.rowid = d.head WHERE d.id = ?"
        return kb._db.execute(query, (doc,)).fetchone()[0]

    assert head(paper) == "Charm at the LHC\n\nWe measure the charm coupling."  # its title and abstract, no name
    assert head(other) == "Bottom quarks\n\nWe study bottom quarks."
    embedded = [
        row[0] for row in kb._db.execute("SELECT text FROM chunks WHERE doc = ? AND part != 'authors'", (paper,))
    ]
    assert not any("Author 1500" in text for text in embedded)  # nor a passage of names, of the head of its text
    assert "Author 1500" in (kb.documents_dir / paper / "text.md").read_text()  # which keeps them, for its readers
    [found] = [hit for hit in kb.search("Author 1999") if hit["id"] == paper]  # a name: found by its words
    assert found["section"] == "authors" and "1999" in found["passage"]
    names = {row[0] for row in kb._db.execute("SELECT rowid FROM chunks WHERE part = 'authors'")}
    assert len(names) == 2 and not names & {chunk for chunk, _ in kb.unembedded(1000)}  # never embedded
    listed = {row["id"]: row for row in kb.documents()["documents"]}
    assert listed[paper]["authors"].endswith("Author 2000")  # the document keeps them all
    head_of = knowledge_module.head_of
    assert head_of("d", {"title": "T", "abstract": "A", "authors": ["Ann Doe"]}, "# Summary\n\nS") == "T\n\nA\n\nS"
    assert head_of("d", {"title": "T"}, "# Summary\n\nS", "# T\n\nThe text.") == "T\n\nS"  # no abstract
    assert head_of("d", {"title": "T", "abstract": "A"}, "", "# T\n\nThe text.") == "T\n\nA"  # no summary yet
    text = "# T\n\nAnn Doe\n\nThe slides say this."
    assert head_of("d", {"title": "T", "authors": ["Ann Doe"]}, "", text) == "T\n\nThe slides say this."  # neither
    assert head_of("d", {}, "") == "d" and head_of("d", {"title": "T"}, "") == "T"  # always its title
    assert head_of("x", {"abstract": "y" * 9000}, "").startswith("x\n\nyyy")
    assert len(head_of("x", {"abstract": "y" * 9000}, "")) == knowledge_module.HEAD_CHARS


def test_a_passage_that_reads_the_same_keeps_its_vector_and_the_rule_of_before_is_applied_once(kb, web):
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    other = kb.add("2301.00002", "researcher-1")["id"]
    text = typed("# Muon tracks\n\nThe muons that the detector sees, and their tracks.")
    muons = kb.add("", "jang", title="Muon tracks", content=text, filename="muons.md")["id"]  # of no authors
    kb.store_vectors([(chunk, vector(1.0, float(chunk))) for chunk, _ in kb.unembedded(1000)], "embedder")

    def vectors(doc):
        rows = kb._db.execute("SELECT rowid, text FROM chunks WHERE doc = ? AND part = 'text'", (doc,))
        found = {}
        for chunk, text in rows.fetchall():
            row = kb._db.execute("SELECT embedding FROM vec_chunks WHERE rowid = ?", (chunk,)).fetchone()
            found[text] = bytes(row[0]) if row is not None else None
        return found

    before = vectors(paper)
    assert before and all(before.values())
    kb.summarize(paper, "## Introduction\n\nCharm.\n\n## Main points\n\n- It is measured.", "Charm is measured.",
                 "librarian-1", topics=["charm", "lhc", "yukawa"])  # fmt: skip
    waiting = {chunk for chunk, _ in kb.unembedded(1000)}
    parts = {kb._db.execute("SELECT part FROM chunks WHERE rowid = ?", (chunk,)).fetchone()[0] for chunk in waiting}
    assert parts == {"head", "summary"}  # its head and its summary embed again
    assert vectors(paper) == before  # its text's passages keep their vectors
    kb.store_vectors([(chunk, vector(1.0, 0.5)) for chunk in waiting], "embedder")
    pairs = kb._db.execute("SELECT COUNT(*) FROM similar").fetchone()[0]
    assert pairs > 0
    kb.edit(paper, {"authors": ["C. Author"]}, "The paper names one.", "librarian-1")
    assert kb.unembedded(1000) == [] and vectors(paper) == before  # no name is embedded: each passage reads the same
    assert kb._db.execute("SELECT COUNT(*) FROM similar").fetchone()[0] == pairs  # close again, by the head it kept
    kb.edit(paper, {"title": "Charm at the LHC, measured"}, "The paper says so.", "librarian-1")
    assert all(text is None for text in vectors(paper).values())  # a new title: each passage reads anew
    kb.store_vectors([(chunk, vector(1.0, 0.6)) for chunk, _ in kb.unembedded(1000)], "embedder")
    assert kb.refresh_embedded() == 0  # indexed by the rule of now
    kb._db.execute("UPDATE meta SET value = 'a rule of before' WHERE key = 'head_rule'")
    for doc in (other, muons):
        kb._db.execute(
            "UPDATE chunks SET text = text || ? WHERE rowid IN (SELECT head FROM documents WHERE id = ?)",
            ("\n\nA. Author, B. Author", doc),
        )  # as a rule of before wrote their heads
    kept = vectors(other)
    assert kb.refresh_embedded() == 3 and kb.refresh_embedded() == 0  # those of authors, and those of a new head
    waiting = {chunk for chunk, _ in kb.unembedded(1000)}
    heads = "SELECT head FROM documents WHERE id IN (?, ?)"
    assert waiting == {row[0] for row in kb._db.execute(heads, (other, muons))}  # their heads alone embed again
    assert vectors(other) == kept  # the passages that read the same kept their vectors
    assert kb.renear() == 0  # the documents close in meaning wait for their heads
    kb.store_vectors([(chunk, vector(1.0, 0.7)) for chunk in waiting], "embedder")
    assert kb.renear() == 3 and kb.renear() == 0


def test_the_map_of_meaning_is_drawn_when_the_heads_change_and_comes_with_the_graph(kb, monkeypatch):
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    other = kb.add("2301.00002", "researcher-1")["id"]
    pdf = kb.add("2402.00003", "researcher-1")["id"]
    assert kb.redraw() == 0  # no vectors yet

    def places():
        return {node["id"]: node["place"] for node in kb.graph()["nodes"] if "place" in node}

    assert places() == {}
    kb.store_vectors([(chunk, vector(1.0, 0.1)) for chunk, _ in kb.unembedded(1000)], "embedder")
    assert kb.redraw() == 3 and kb.redraw() == 0  # once, until a head changes
    assert places() == {other: [-45.0, 0.0], paper: [0.0, 0.0], pdf: [45.0, 0.0]}  # three: in a row, by id
    head = kb._db.execute("SELECT head FROM documents WHERE id = ?", (paper,)).fetchone()[0]
    kb.store_vectors([(head, vector(0.0, 1.0))], "embedder")  # its head means something else now
    drawn = []
    run = knowledge_module.layout.run
    monkeypatch.setattr(
        knowledge_module.layout, "run", lambda vectors, start: drawn.append(start) or run(vectors, start)
    )
    assert kb.redraw() == 3 and drawn == [[(0.0, 0.0), (1.0, 0.0), (2.0, 0.0)]]  # from where each was
    kb._db.execute("UPDATE meta SET value = 'a digest alone' WHERE key = 'map'")  # as drawn another way, before
    assert kb.redraw() == 3 and drawn[1:] == [[None, None, None]] and kb.redraw() == 0  # from scratch, once
    kb.remove(other, "Only for the test.", "researcher-1")
    assert set(places()) == {paper, pdf}  # its place goes with it
    assert kb._db.execute("SELECT COUNT(*) FROM places WHERE doc = ?", (other,)).fetchone()[0] == 0
    assert kb.redraw() == 2 and kb.redraw() == 0


def test_a_part_of_the_base_is_laid_out_alone_once_until_the_map_is_drawn_anew(kb, monkeypatch):
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    other = kb.add("2301.00002", "researcher-1")["id"]
    pdf = kb.add("2402.00003", "researcher-1")["id"]
    assert kb.part_places([paper, pdf]) == {}  # no map of meaning yet
    kb.store_vectors([(chunk, vector(1.0, 0.1)) for chunk, _ in kb.unembedded(1000)], "embedder")
    assert kb.redraw() == 3
    drawn = []
    run = knowledge_module.layout.run

    def counted(vectors, start, alone=False):
        if alone:
            drawn.append(start)
        return run(vectors, start, alone)

    monkeypatch.setattr(knowledge_module.layout, "run", counted)
    two = {paper: [-30.0, 0.0], pdf: [30.0, 0.0]}  # too few for t-SNE: in a row, by id, as the page spreads them
    assert kb.part_places([pdf, paper, paper, "web-nowhere"]) == two  # the documents of the base, once each
    assert drawn == [[(1.0, 0.0), (2.0, 0.0)]]  # from where they lie on the whole map: the 2nd and 3rd of a row
    assert kb.part_places([paper, pdf, "web-nowhere"]) == two and len(drawn) == 1  # kept, by the documents asked for
    assert set(kb.part_places([other, paper, pdf])) == {other, paper, pdf} and len(drawn) == 2  # another part
    kb._db.execute("DELETE FROM places WHERE doc = ?", (other,))  # as one added since the map was drawn
    assert kb.part_places([other, pdf]) == {pdf: [0.0, 0.0]}  # no place on the whole map, none on the part's
    head = kb._db.execute("SELECT head FROM documents WHERE id = ?", (paper,)).fetchone()[0]
    kb.store_vectors([(head, vector(0.0, 1.0))], "embedder")
    assert kb.redraw() == 3
    assert set(kb.part_places([paper, pdf])) == {paper, pdf} and len(drawn) == 4  # the map anew: drawn anew
    assert len(kb._parts) == 1  # what it kept of the map before is gone
    monkeypatch.setattr(knowledge_module, "PART_MOST", 2)
    with pytest.raises(KnowledgeError, match="up to 2 documents"):
        kb.part_places([other, paper, pdf])


def test_docling_writes_the_text_of_a_document_without_a_tex_source_or_a_text_of_its_own():
    original = knowledge_module.original_of
    assert original(["paper.pdf", "page.html"]) == "paper.pdf"  # the PDF a journal's page leads to
    assert original(["page.html", "figures/web-01.png"]) == "page.html"
    assert original(["document.docx"]) == "document.docx" and original(["document.png"]) == "document.png"
    assert original(["paper.pdf", "source/main.tex"]) == original(["page.html", "text.md"]) == ""
    assert original(["figures/web-01.png"]) == ""


def test_docling_reads_the_pdfs_without_a_tex_source_after_pdftotext_and_tries_a_failed_one_again(
    kb, tmp_path, web, monkeypatch
):
    before = kb.add("2402.00003", "researcher-1")["id"]  # a PDF alone, from before Docling read the PDFs
    assert kb.unread() is None and kb.queue_unread() == 0  # it does not here
    kb.close()
    base = Knowledge(kb.folder, tmp_path / "knowledge.db", web, uses_docling=True)
    assert base.queue_unread() == 1 and base.queue_unread() == 0  # once
    base.add("2301.00002", "researcher-1")  # with its TeX: nothing to read
    doc, queued = base.unread()
    assert doc == before and "The PDF text" in (base.documents_dir / doc / "text.md").read_text()  # pdftotext's
    # Added again meanwhile: Docling's text of the PDF from before is not kept, and the new one waits.
    base.add("2402.00003", "researcher-1")
    table = "## Results\n\n| bin | events |\n|---|---|\n| 1 | 42 |\n\n$$E_T^{miss} > 200$$ for the muon fit"
    assert not base.keep_reading(doc, queued, table)
    doc, queued = base.unread()
    assert base.unread([doc]) is None  # none but the one read now waits
    assert doc == before and base.keep_reading(doc, queued, table) and base.unread() is None
    text = (base.documents_dir / doc / "text.md").read_text()
    assert text.startswith("# Jets\n\n") and "Only a PDF." in text and "| 1 | 42 |" in text  # its head, then the table
    assert "The PDF text" not in text
    assert json.loads((base.documents_dir / doc / "meta.json").read_text())["text_by"] == "docling"
    assert base.search("muon fit")[0]["id"] == doc  # indexed anew
    assert base.sync() == 0 and base.queue_unread() == 0  # read for good
    assert json.loads((base.folder / "log.jsonl").read_text().splitlines()[-1])["action"] == "read"
    # A PDF a person adds that Docling cannot read: it tries again after the others, then keeps pdftotext's text.
    pdf = base64.b64encode(b"%PDF-1.4 the slides").decode()
    slides = base.add("", "jang", content=pdf, filename="slides.pdf")["id"]
    for tries in range(1, knowledge_module.READ_TRIES + 1):
        doc, queued = base.unread()
        gave_up = base.missed_reading(doc, queued, "Docling could not read 2 of the 9 pages of paper.pdf")
        assert doc == slides and gave_up == (tries == knowledge_module.READ_TRIES)
    assert base.unread() is None and base.queue_unread() == 0 and base.sync() == 0  # for good, and not indexed again
    meta = json.loads((base.documents_dir / slides / "meta.json").read_text())
    assert meta["text_by"] == "pdftotext" and "The PDF text" in (base.documents_dir / slides / "text.md").read_text()
    assert "2 of the 9 pages" in json.loads((base.folder / "log.jsonl").read_text().splitlines()[-1])["reason"]
    # A new PDF is read again; one gone, or come with its TeX, is not.
    base.summarize(before, "Jets.", "- A fit.", "librarian-1")
    base.add("2402.00003", "researcher-1")
    assert base.unread()[0] == before
    assert "summary_old" not in base.get(before)  # the same PDF: its summary is of now, though its text waits
    web.pages[SOURCE.format(id="2402.00003")] = gzip.compress(
        b"\\documentclass{article}\\begin{document}J.\\end{document}"
    )
    base.add("2402.00003", "researcher-1")
    assert base.unread() is None
    assert base.get(before)["summary_old"]  # its TeX says something else
    base.add("", "jang", content=base64.b64encode(b"%PDF-1.4 a poster").decode(), filename="poster.pdf")
    poster, _ = base.unread()
    base.remove(poster, "Not a paper.", "jang")
    assert base.unread() is None
    base.close()


DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def docx_bytes():
    """Return a DOCX of a heading, a paragraph and a table."""
    import docx

    document = docx.Document()
    document.add_heading("The muon fit", 1)
    table = document.add_table(rows=2, cols=2)
    for row, cells in enumerate((("bin", "events"), ("1", "42"))):
        for column, words in enumerate(cells):
            table.cell(row, column).text = words
    found = io.BytesIO()
    document.save(found)
    return found.getvalue()


def png_bytes():
    """Return a white PNG image."""
    from PIL import Image

    found = io.BytesIO()
    Image.new("RGB", (400, 300), "white").save(found, "PNG")
    return found.getvalue()


def test_with_docling_every_document_without_a_tex_source_has_its_text_in_markdown(tmp_path, web, monkeypatch):
    monkeypatch.setattr(knowledge_module, "pdf_text", lambda path: "The PDF text: jets and their energy.")
    base = Knowledge(tmp_path / "knowledge_base", tmp_path / "knowledge.db", web, uses_docling=True)

    def text_and_meta(doc):
        folder = base.documents_dir / doc
        return (folder / "text.md").read_text(), json.loads((folder / "meta.json").read_text())

    # A web page: Docling's Markdown of what a reader without JavaScript sees, at once.
    forum = base.add("https://root-forum.cern.ch/t/slow-draw/123", "worker-2")["id"]
    text, meta = text_and_meta(forum)
    assert meta["text_by"] == "docling" and "`SetCacheSize`" in text and "Categories" not in text
    # A DOCX of a person: at once too, without the model.
    fit = base.add("", "jang", content=base64.b64encode(docx_bytes()).decode(), filename="fit.docx")
    text, meta = text_and_meta(fit["id"])
    assert fit["kind"] == "file" and "document.docx" in meta["files"] and meta["text_by"] == "docling"
    assert "## The muon fit" in text and "| 1 | 42 |" in text and base.unread() is None
    with pytest.raises(KnowledgeError, match=r"the document as it came: read text\.md"):
        base.read(fit["id"], "document.docx")
    # And at an address that does not say what it is, by its media type.
    url = "https://indico.cern.ch/event/1/attachments/2"
    web.pages[url] = Page(url, DOCX_TYPE, docx_bytes())
    found = base.add(url, "jang")
    assert found["kind"] == "file" and "| 1 | 42 |" in text_and_meta(found["id"])[0]
    # An image: the model reads it, as it does a PDF, in the background.
    plot = base.add("", "jang", content=base64.b64encode(png_bytes()).decode(), filename="plot.png")["id"]
    text, meta = text_and_meta(plot)
    assert "document.png" in meta["files"] and "document.png" in meta["images"] and "text_by" not in meta
    assert base.unread()[0] == plot and base.original(plot) == base.documents_dir / plot / "document.png"
    with pytest.raises(KnowledgeError, match="nor a file Docling reads"):
        base.add("", "jang", content=base64.b64encode(b"\x00\x01").decode(), filename="data.bin")
    broken = base64.b64encode(b"not a zip").decode()
    with pytest.raises(KnowledgeError, match=r"broken\.docx: Docling could not read"):
        base.add("", "jang", content=broken, filename="broken.docx")
    base.close()


def test_docling_writes_the_web_pages_from_before_in_markdown_once(tmp_path, web, monkeypatch):
    old = Knowledge(tmp_path / "knowledge_base", tmp_path / "knowledge.db", web)
    forum = old.add("https://root-forum.cern.ch/t/slow-draw/123", "worker-2")["id"]
    script = "https://example.org/app"
    web.pages[script] = Page(
        script, "text/html", b"<html><title>An app</title><body><script>run()</script></body></html>"
    )
    with monkeypatch.context() as before:  # a page without text, which the base kept before it refused them
        before.setattr(knowledge_module, "wall_of", lambda markup: "")
        app = old.add(script, "jang")["id"]
    assert "`SetCacheSize`" not in (old.documents_dir / forum / "text.md").read_text()  # the page's text of before
    old.close()
    base = Knowledge(tmp_path / "knowledge_base", tmp_path / "knowledge.db", web, uses_docling=True)
    assert base.reread_pages() == 1 and base.reread_pages() == 0  # once
    assert "`SetCacheSize`" in (base.documents_dir / forum / "text.md").read_text()
    assert base.search("SetCacheSize")[0]["id"] == forum and base.sync() == 0  # indexed anew, and for good
    meta = json.loads((base.documents_dir / app / "meta.json").read_text())
    assert meta["text_by"] == "page"  # Docling found no text in it: it keeps its own, and is not tried again
    base.close()


def test_the_base_keeps_only_the_documents_it_added_not_what_was_written_in_its_folder_by_hand(kb, web):
    paper = kb.add("2301.00002", "researcher-1")["id"]
    for name, meta in (
        (
            "type2-theory-summary-v4",
            {"id": "type2-theory-summary-v4", "kind": "note", "title": "Type-II seesaw in brief"},
        ),
        ("arxiv-2605.26487", {"id": "arxiv-2605.26487", "kind": "arxiv", "title": "Filed by hand"}),  # no files
        ("pdf-cms-pas", {"id": "pdf-cms-pas", "kind": "report", "files": [], "title": "A note"}),
        ("cms-pas-exo-11-073", {"id": "cms-pas-exo-11-073", "kind": "pdf", "files": [], "title": "Not its name"}),
    ):
        folder = kb.documents_dir / name
        folder.mkdir()
        (folder / "meta.json").write_text(json.dumps(meta))
        (folder / "text.md").write_text("# Type-II seesaw in brief\n\nWhat a subforum found.")
        with pytest.raises(KnowledgeError, match=f"no document {name}"):
            kb.get(name)  # unseen at once
    assert kb.sync() == 0 and [row["id"] for row in kb.documents()["documents"]] == [paper]
    assert not any((kb.documents_dir / name).exists() for name in ("type2-theory-summary-v4", "arxiv-2605.26487"))
    assert len(list(kb.trash.glob("type2-theory-summary-v4-*"))) == 1  # to take back by hand, if it was a mistake
    last = json.loads((kb.folder / "log.jsonl").read_text().splitlines()[-1])
    assert last["action"] == "remove" and "not added by the knowledge base" in last["reason"]
    assert kb.search("seesaw") == [] and kb.get(paper)["id"] == paper


def test_titles_come_without_their_markup_numbers_and_sites_and_what_is_no_title_is_known():
    clean = knowledge_module.clean_title
    assert clean("LIII. <i>On lines and planes of closest fit</i>") == "On lines and planes of closest fit"
    assert clean("I.—COMPUTING MACHINERY AND INTELLIGENCE") == "COMPUTING MACHINERY AND INTELLIGENCE"
    assert (
        clean("Incomplete Data via the <i>EM</i> Algorithm &amp; more") == "Incomplete Data via the EM Algorithm & more"
    )
    assert clean("8.8.3. Flavor Tagger — basf2 documentation") == "Flavor Tagger — basf2 documentation"
    assert clean("GitHub - belle2/basf2: The software · GitHub", "GitHub") == "belle2/basf2: The software"
    assert clean("Pattern Classification, 2nd Edition | Wiley", "Wiley.com") == "Pattern Classification, 2nd Edition"
    for kept in ("4.5 GeV jets at the LHC", "V. A. Fock and the H atom", "$m < 5$ GeV and $p_T > 20$ GeV"):
        assert clean(kept) == kept  # a number, an initial and math are no markup and no article's number
    no_titles = ("ATLAS draft", "Abstract", "1 Introduction", "© 2012 MIT Press", "paper.pdf", "Microsoft Word - a.doc")
    assert not any(knowledge_module.a_title(text) for text in no_titles)
    assert knowledge_module.a_title("Improving Language Understanding by Generative Pre-Training")
    assert knowledge_module.person("Bellman, Richard, 1920-1984") == "Richard Bellman"
    # A meta tag with both a name and a property is kept under both, such as Wiley's og:title.
    tags = knowledge_module.page_info(
        '<meta name="title" property="og:title" content="Pattern Classification">'
        '<meta property="og:site_name" content="Wiley.com"><title>Pattern Classification | Wiley</title>'
    )[2]
    assert knowledge_module.scholarly(tags)["title"] == "Pattern Classification"


def test_a_document_has_its_own_title_not_its_address(kb, web, tmp_path, monkeypatch):
    url = "https://github.com/belle2/basf2"
    markup = (
        '<html><head><title>GitHub - belle2/basf2: The software · GitHub</title><meta property="og:site_name" '
        f'content="GitHub"></head><body><main><p>{"The software of Belle II. " * 30}</p></main></body></html>'
    )
    web.pages[url] = Page(url, "text/html", markup.encode())
    assert kb.add(url, "researcher-1")["title"] == "belle2/basf2: The software"  # without its site's name
    # A PDF alone takes the title its metadata gives.
    monkeypatch.setattr(knowledge_module, "pdf_title", lambda path: "Detectors for extreme luminosity: Belle II")
    web.pages["https://www.phys.hawaii.edu/~teb/BelleII_NIM_special.pdf"] = b"%PDF-1.4 the detector"
    found = kb.add("https://www.phys.hawaii.edu/~teb/BelleII_NIM_special.pdf", "researcher-1")
    assert found["title"] == "Detectors for extreme luminosity: Belle II" and "untitled" not in found
    # Else it is named by its address until Docling reads it, and then by the first heading that is a title.
    monkeypatch.setattr(knowledge_module, "pdf_title", lambda path: "")
    pdf = "https://cdn.openai.com/research-covers/language_understanding_paper.pdf"
    web.pages[pdf] = b"%PDF-1.4 a paper"
    base = Knowledge(tmp_path / "read", tmp_path / "read.db", web, uses_docling=True)
    doc = base.add(pdf, "researcher-1")
    assert (doc["title"], doc["untitled"]) == ("language_understanding_paper.pdf", True)
    assert not (base.documents_dir / doc["id"] / "text.md").read_text().startswith("# ")  # not its address
    unread, queued = base.unread()
    body = "## Abstract\n\nWe pre-train.\n\n## Improving Language Understanding by Generative Pre-Training\n\nText."
    assert base.keep_reading(unread, queued, body)
    meta = json.loads((base.documents_dir / doc["id"] / "meta.json").read_text())
    assert meta["title"] == "Improving Language Understanding by Generative Pre-Training" and "untitled" not in meta
    text = (base.documents_dir / doc["id"] / "text.md").read_text()
    assert text.startswith("# Improving Language Understanding by Generative Pre-Training\n\n## Abstract")
    assert base.documents()["documents"][0]["title"] == meta["title"]  # indexed anew, with its title
    base.close()


CHALLENGE = (
    b"<!doctype html><html><head><title>Making sure you&#39;re not a bot!</title></head><body>"
    b'<script src="/.within.website/x/cmd/anubis/static/js/main.mjs"></script><p>Loading...</p><p>Why am I seeing '
    b"this? The administrator of this website has set up Anubis to protect the server.</p></body></html>"
)


def test_a_bot_check_or_a_page_without_text_is_refused_with_what_it_was(kb, web):
    pages = {
        "https://dblp.org/rec/1.html": (CHALLENGE, "Anubis's bot check"),
        "https://journals.example.org/1": (
            b"<html><head><title>Just a moment...</title></head><body><p>Enable JavaScript and cookies to continue"
            b"</p><script src='/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1'></script></body></html>",
            "Cloudflare's bot check",
        ),
        "https://openlibrary.org/isbn/1": (
            b"<html><title>Human Verification</title><p>Solve the CAPTCHA.</p>",
            "a CAPTCHA",
        ),
        "https://inspire.example.org/literature/1": (
            b"<html><head><title>INSPIRE</title></head><body><noscript>You need to enable JavaScript to run this app."
            b'</noscript><div id="root"></div></body></html>',
            "a page without text, which JavaScript alone fills",
        ),
    }
    for url, (markup, wall) in pages.items():
        web.pages[url] = Page(url, "text/html", markup)
        with pytest.raises(KnowledgeError, match=f"^{url} answered with {wall}"):
            kb.add(url, "researcher-1")
    assert kb.documents()["total"] == 0
    # A document's page that loads a check's script too, as many do, is a document.
    url = "https://journals.example.org/2"
    article = (
        b"<html><head><title>An article</title><script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'>"
        b"</script></head><body><main><p>" + b"The words of the article. " * 200 + b"</p></main></body></html>"
    )
    web.pages[url] = Page(url, "text/html", article)
    assert kb.add(url, "researcher-1")["title"] == "An article"
    # So is the page of a work whose record is in its tags alone, its text filled by JavaScript.
    url = "https://journals.example.org/3"
    record = (
        b'<html><head><meta name="citation_title" content="A record"></head><body><script>app()</script></body></html>'
    )
    web.pages[url] = Page(url, "text/html", record)
    assert kb.add(url, "researcher-1")["title"] == "A record"
    # A DOI whose page is a bot check keeps its record, as one behind a paywall.
    doi = "10.1109/5.18626"
    record = {"title": "A tutorial on hidden Markov models", "author": [{"given": "L.", "family": "Rabiner"}]}

    def answer(url, headers):
        if "csl+json" in headers.get("Accept", ""):
            return Page(url, "application/json", json.dumps(record).encode())
        return Page("https://ieeexplore.ieee.org/document/18626", "text/html", CHALLENGE)

    kb.fetch = answer
    found = kb.add(f"doi:{doi}", "researcher-1")
    assert found["title"] == "A tutorial on hidden Markov models"
    assert [entry["path"] for entry in found["files"]] == ["meta.json", "text.md"]  # its record, no bot check


def inspire_hits(*records):
    """Return an answer of INSPIRE's API with `records`, each the metadata of one."""
    hits = [{"metadata": record} for record in records]
    return Page(
        "https://inspirehep.net/api/literature", "application/json", json.dumps({"hits": {"hits": hits}}).encode()
    )


def inspire_query(query, fields=knowledge_module.INSPIRE_FIELDS):
    return knowledge_module.INSPIRE_API.format(query=quote(query), fields=fields)


NOTE = {
    "titles": [{"title": "Search for doubly-charged Higgs bosons"}], "collaborations": [{"value": "ATLAS"}],
    "earliest_date": "2016-08-08", "abstracts": [{"value": "A search for <i>H</i>++ is presented."}],
    "report_numbers": [{"value": "ATLAS-CONF-2016-051"}],
}  # fmt: skip


def test_an_inspire_record_brings_its_arxiv_paper_or_else_itself_with_its_pdf(kb, web):
    web.pages[inspire_query("control_number:1")] = inspire_hits({"arxiv_eprints": [{"value": "2301.00002"}]})
    assert kb.add("https://inspirehep.net/literature/1", "researcher-1")["id"] == "arxiv-2301.00002"  # with its TeX
    note = {**NOTE, "documents": [{"url": "https://inspirehep.net/files/67a0"}]}
    web.pages[inspire_query("control_number:1480031")] = inspire_hits(note)
    web.pages["https://inspirehep.net/files/67a0"] = b"%PDF-1.5 the note"
    found = kb.add("https://inspirehep.net/api/literature/1480031", "researcher-1")
    assert (found["kind"], found["title"], found["authors"], found["year"], found["abstract"]) == (
        "pdf", "Search for doubly-charged Higgs bosons (ATLAS-CONF-2016-051)", ["ATLAS Collaboration"], "2016",
        "A search for H++ is presented.",
    )  # fmt: skip
    assert found["id"].startswith("pdf-inspirehep.net-literature-1480031-") and found["url"].endswith("/1480031")
    assert [entry["path"] for entry in found["files"]] == ["meta.json", "paper.pdf", "text.md"]
    web.pages[inspire_query("control_number:2")] = inspire_hits()
    with pytest.raises(KnowledgeError, match="INSPIRE has no record 2"):
        kb.add("https://inspirehep.net/literature/2", "researcher-1")


def marc(title, report="", arxiv="", pdf="", abstract=""):
    """Return a record of CDS's OAI-PMH, in MARCXML."""

    def field(tag, ind1=" ", **codes):
        subfields = "".join(f'<subfield code="{code.strip("_")}">{value}</subfield>' for code, value in codes.items())
        return f'<datafield tag="{tag}" ind1="{ind1}" ind2=" ">{subfields}</datafield>'

    fields = [field("245", a=title), field("710", g="ATLAS Collaboration"), field("269", c="08 Aug 2016")]
    fields += [field("037", a=report)] if report else []
    fields += [field("037", a=arxiv, _9="arXiv")] if arxiv else []
    fields += [field("520", a=abstract)] if abstract else []
    fields += [field("856", "4", u=pdf)] if pdf else []
    return (
        '<?xml version="1.0"?><OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><GetRecord><record><metadata>'
        f'<record xmlns="http://www.loc.gov/MARC21/slim">{"".join(fields)}</record></metadata></record></GetRecord>'
        "</OAI-PMH>"
    ).encode()


def test_a_cds_record_comes_by_oai_pmh_with_its_pdf_from_inspire_or_through_a_tunnel_to_cern(kb, web, monkeypatch):
    monkeypatch.setattr(knowledge_module, "CDS_WAIT", 0.0)
    oai = knowledge_module.CDS_API.format(record="2206133")
    pdf = "http://cds.cern.ch/record/2206133/files/ATLAS-CONF-2016-051.pdf"
    web.pages[oai] = marc(
        "Search for doubly-charged Higgs bosons", "ATLAS-CONF-2016-051", pdf=pdf, abstract="A search."
    )
    by_report = inspire_query('r "ATLAS-CONF-2016-051"', "documents.url")
    web.pages[by_report] = inspire_hits({"documents": [{"url": "https://inspirehep.net/files/67a0"}]})
    web.pages["https://inspirehep.net/files/67a0"] = b"%PDF-1.5 INSPIRE's copy"
    busy = [oai]

    def answer(url, headers):
        if url in busy:  # OAI-PMH's "later"
            busy.remove(url)
            raise KnowledgeError(f"{url} answered HTTP 503.")
        return web(url, headers)

    kb.fetch = answer
    found = kb.add(pdf.replace("http:", "https:"), "researcher-1")  # a link to its file: its record
    assert not busy and found["title"] == "Search for doubly-charged Higgs bosons (ATLAS-CONF-2016-051)"
    assert (found["kind"], found["year"], found["authors"]) == ("pdf", "2016", ["ATLAS Collaboration"])
    assert (
        found["id"].startswith("pdf-cds.cern.ch-record-2206133-")
        and found["url"] == "https://cds.cern.ch/record/2206133"
    )
    assert (kb.documents_dir / found["id"] / "paper.pdf").read_bytes() == b"%PDF-1.5 INSPIRE's copy"
    # Without INSPIRE's copy: CDS's own file, through a runner's tunnel to CERN.
    del web.pages[by_report]
    asked = []
    kb.through_cern = lambda url: asked.append(url) or Page(url, "application/pdf", b"%PDF-1.5 CDS's file")
    again = kb.add("https://cds.cern.ch/record/2206133", "researcher-1")
    assert asked == [pdf] and (kb.documents_dir / again["id"] / "paper.pdf").read_bytes() == b"%PDF-1.5 CDS's file"
    # Without a tunnel either: the record and its abstract.
    kb.through_cern = None
    alone = kb.add("https://cds.cern.ch/record/2206133", "researcher-1")
    assert alone["kind"] == "web" and [entry["path"] for entry in alone["files"]] == ["meta.json", "text.md"]
    assert "A search." in (kb.documents_dir / alone["id"] / "text.md").read_text()
    # A record that names its arXiv paper is that paper, with its TeX; one CDS has not is said so.
    web.pages[knowledge_module.CDS_API.format(record="1")] = marc("Bottom quarks", arxiv="arXiv:2301.00002")
    assert kb.add("https://cds.cern.ch/record/1", "researcher-1")["id"] == "arxiv-2301.00002"
    web.pages[knowledge_module.CDS_API.format(record="9")] = (
        b'<?xml version="1.0"?><OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
        b'<error code="idDoesNotExist">No matching identifier</error></OAI-PMH>'
    )
    with pytest.raises(KnowledgeError, match="CDS has no record 9"):
        kb.add("https://cds.cern.ch/record/9", "researcher-1")


def test_a_page_of_the_internet_archive_takes_the_title_of_its_record(kb, web):
    url = "https://archive.org/details/dynamicprogrammi0000bell"
    title = (
        "Dynamic programming : Bellman, Richard, 1920-1984 : Free Download, Borrow, and Streaming : Internet Archive"
    )
    markup = f"<html><head><title>{title}</title></head><body><main><p>{'A book. ' * 100}</p></main></body></html>"
    web.pages[url] = Page(url, "text/html", markup.encode())
    record = {"result": {"title": "Dynamic programming", "creator": "Bellman, Richard, 1920-1984", "date": "1957"}}
    api = knowledge_module.ARCHIVE_API.format(item="dynamicprogrammi0000bell")
    web.pages[api] = Page(api, "application/json", json.dumps(record).encode())
    found = kb.add(url, "researcher-1")
    assert (found["title"], found["authors"], found["year"]) == ("Dynamic programming", ["Richard Bellman"], "1957")


def test_an_edit_corrects_a_title_authors_and_year_that_stay_when_fetched_again(kb, web):
    url = "https://root-forum.cern.ch/t/slow-draw/123"
    doc = kb.add(url, "worker-2", "hunt")["id"]
    for changes, reason, said in (
        ({"title": "A b"}, " ", "Say why"), ({"journal": "x"}, "r", "no journal"), ({}, "r", "no change"),
        ({"year": "19x"}, "r", "four digits"), ({"title": " "}, "r", "has a title"),
        ({"authors": "Ann Author"}, "r", "list of names"),
    ):  # fmt: skip
        with pytest.raises(KnowledgeError, match=said):
            kb.edit(doc, changes, reason, "jang")
    with pytest.raises(KnowledgeError, match="no document"):
        kb.edit("web-nothing-1", {"title": "A b"}, "r", "jang")
    changes = {"title": "Why TTree::Draw is slow", "authors": ["Ann  Author"], "year": 2024}
    edited = kb.edit(doc, changes, "Its first post says so.", "librarian-1", "tidy")
    assert (edited["title"], edited["authors"], edited["year"], edited["edited"]) == (
        "Why TTree::Draw is slow", ["Ann Author"], "2024", ["authors", "title", "year"],
    )  # fmt: skip
    text = (kb.documents_dir / doc / "text.md").read_text()
    assert text.startswith("# Why TTree::Draw is slow\n\nAnn Author\n\n") and "ROOT Forum" not in text
    line = json.loads((kb.folder / "log.jsonl").read_text().splitlines()[-1])
    assert (line["action"], line["by"], line["in"], line["reason"]) == (
        "edit",
        "librarian-1",
        "tidy",
        "Its first post says so.",
    )
    assert line["changes"] == {
        "title": ["TTree::Draw is slow - ROOT Forum", "Why TTree::Draw is slow"], "authors": [None, ["Ann Author"]],
        "year": [None, "2024"],
    }  # fmt: skip
    assert kb.documents()["documents"][0]["title"] == "Why TTree::Draw is slow" and kb.sync() == 0  # indexed anew
    lines = len((kb.folder / "log.jsonl").read_text().splitlines())
    kb.edit(doc, {"title": "Why TTree::Draw is slow"}, "Again.", "jang")  # no change: nothing logged
    assert len((kb.folder / "log.jsonl").read_text().splitlines()) == lines
    again = kb.add(url, "worker-3")  # fetched again: what was corrected stays
    assert (again["title"], again["authors"], again["year"]) == ("Why TTree::Draw is slow", ["Ann Author"], "2024")
    assert (kb.documents_dir / doc / "text.md").read_text().startswith("# Why TTree::Draw is slow\n\nAnn Author\n\n")
    gone = kb.edit(doc, {"authors": [], "year": ""}, "The thread names none.", "jang")
    assert "authors" not in gone and "year" not in gone
    assert "authors" not in kb.add(url, "worker-3")  # none, for good


def test_a_date_is_a_day_a_month_or_a_year_and_its_year_follows_it(kb, web, tmp_path):
    url = "https://root-forum.cern.ch/t/slow-draw/123"
    doc = kb.add(url, "worker-2", "hunt")["id"]
    for date, said in (
        ("2026-13", "A date is a day, a month or a year"), ("26-11-19", "not 26-11-19"), ("2026/11/19", "such as"),
        ("2026-1-9", "such as"), ("Nov 2026", "such as"), ("2026-02-30", "2026-02-30 is no day of the calendar"),
    ):  # fmt: skip
        with pytest.raises(KnowledgeError, match=said):
            kb.edit(doc, {"date": date}, "Its meeting.", "jang")
    dated = kb.edit(doc, {"date": " 2026-11-19 "}, "The meeting of its slides.", "librarian-1", "tidy")
    assert (dated["date"], dated["year"], dated["edited"]) == ("2026-11-19", "2026", ["date", "year"])
    line = json.loads((kb.folder / "log.jsonl").read_text().splitlines()[-1])
    assert line["changes"] == {"date": [None, "2026-11-19"], "year": [None, "2026"]}
    [row] = kb.documents()["documents"]
    assert (row["date"], row["year"]) == ("2026-11-19", "2026")
    kb.flush_index()
    assert f"[{doc}](documents/{doc}/) 2026-11-19 (web) TTree::Draw is slow" in (kb.folder / "INDEX.md").read_text()
    assert [hit["date"] for hit in kb.search("branch")] == ["2026-11-19"]
    assert [node.get("date") for node in kb.graph()["nodes"] if node["id"] == doc] == ["2026-11-19"]
    again = kb.add(url, "worker-3")  # fetched again: its date stays
    assert (again["date"], again["year"]) == ("2026-11-19", "2026")
    assert kb.edit(doc, {"year": "2026"}, "Its year.", "jang")["date"] == "2026-11-19"  # nothing changed
    moved = kb.edit(doc, {"year": "2025"}, "The thread is of 2025.", "jang")
    assert (moved["year"], "date" in moved) == ("2025", False)  # a day of another year goes
    month = kb.edit(doc, {"date": "2024-03"}, "Its month.", "jang")
    assert (month["date"], month["year"]) == ("2024-03", "2024")
    # An index from before the dates: the column comes, and the date with it.
    kb.close()
    old = tmp_path / "old.db"
    assert " date TEXT NOT NULL DEFAULT ''," in knowledge_module.SCHEMA
    db = sqlite3.connect(old)
    db.executescript(knowledge_module.SCHEMA.replace(" date TEXT NOT NULL DEFAULT '',", ""))
    db.close()
    base = Knowledge(kb.folder, old, web)
    assert base.sync() == 1 and [row["date"] for row in base.documents()["documents"]] == ["2024-03"]
    gone = base.edit(doc, {"date": ""}, "It has none.", "jang")
    assert "date" not in gone and "year" not in gone  # no date, not even a year
    assert "year" not in base.add(url, "worker-3")  # none, for good
    base.close()


def test_the_images_of_a_page_come_within_their_time_and_the_page_without_the_rest(kb, web, monkeypatch):
    url = "https://root-forum.cern.ch/t/plot/8"
    markup = (
        b"<title>Plots</title><p>" + b"Two plots of the fit. " * 10 + b'</p><img src="/one.png"><img src="/two.png">'
    )
    web.pages[url] = Page(url, "text/html", markup)
    for name in ("one", "two"):
        address = f"https://root-forum.cern.ch/{name}.png"
        web.pages[address] = Page(address, "image/png", b"p" * 5000)
    monkeypatch.setattr(knowledge_module, "IMAGES_SECONDS", -1.0)  # spent at once, as on a site that is slow
    found = kb.add(url, "worker-1")
    assert found["title"] == "Plots" and found["images"] == []  # kept, without its images
    assert not any(address.endswith(".png") for address in web.asked)


def test_the_graph_keeps_the_citations_of_the_documents_cited_most_and_counts_every_one(kb, monkeypatch):
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    cited = kb.add("2301.00002", "researcher-1")["id"]  # by the bibliography of paper
    notes = kb.add("", "user", title="Notes", content=typed(f"[[{paper}]] and [[{cited}]]."), filename="notes.md")["id"]
    for name in ("plan", "memo"):
        kb.add("", "user", title=name, content=typed(f"The {name} starts from [[{paper}]]."), filename=f"{name}.md")
    monkeypatch.setattr(knowledge_module, "TOP_CITES", 1)
    graph = kb.graph()
    edges = edges_of(graph)
    assert (notes, paper, "cites") in edges and (notes, cited, "cites") not in edges  # of the one cited most
    assert (paper, cited, "cites") in edges  # its only one
    counted = {node["id"]: node.get("cited") for node in graph["nodes"]}
    assert (counted[paper], counted[cited]) == (3, 2)  # by every citation


def test_a_document_named_by_hundreds_reads_with_its_connections_counted_not_listed_and_no_citations():
    from f9_ai.swarm.tools import LINKS_SHOWN, connections_text

    links = [{"id": f"arxiv-{n}", "title": f"Cited paper {n}", "kind": "cites"} for n in range(572)]
    links += [{"id": f"arxiv-c{n}", "title": f"Citing paper {n}", "kind": "cited by"} for n in range(97)]
    links += [{"id": f"file-n{n}", "title": f"Note {n}", "kind": "named by"} for n in range(300)]
    links += [{"id": f"arxiv-s{n}", "title": f"Close paper {n}", "kind": "similar", "score": n / 10} for n in range(8)]
    text = connections_text(links)
    assert text.startswith("Connects to 308 document(s). similar (8): arxiv-s7 (0.70) Close paper 7; arxiv-s6 (0.60)")
    assert "named by (300): file-n0 Note 0;" in text and f"; and {300 - LINKS_SHOWN} more" in text
    assert "cite" not in text and len(text) < 5000  # citations stay out: many, often wrong
    assert connections_text(links[:669]) == ""  # citations alone: nothing to say


def test_a_sync_walks_the_folder_outside_the_lock_and_keeps_what_was_added_or_removed_meanwhile(kb, monkeypatch):
    paper = kb.add("2401.00001v2", "researcher-1")["id"]
    other = kb.add("2301.00002", "researcher-1")["id"]
    back = kb.add("2402.00003", "researcher-1")["id"]
    (kb.documents_dir / other / "summary.md").write_text("# Summary\n\nBy hand.\n")  # changed by hand
    (kb.documents_dir / back / "meta.json").write_text('{"title": "Notes"}')  # its folder written over by hand
    (kb.documents_dir / "notes").mkdir()
    (kb.documents_dir / "notes" / "meta.json").write_text('{"title": "More notes"}')  # its last folder
    walking, go = threading.Event(), threading.Event()
    ours = knowledge_module.added_here

    def slow(doc, meta):  # ceph with its cache cold: the walk of a big folder takes minutes
        if threading.current_thread().name == "sync" and doc == "notes":
            walking.set()
            go.wait(5)
        return ours(doc, meta)

    monkeypatch.setattr(knowledge_module, "added_here", slow)
    synced = []
    thread = threading.Thread(target=lambda: synced.append(kb.sync()), name="sync")
    thread.start()
    assert walking.wait(5)
    started = time.monotonic()
    assert kb.search("charm")[0]["id"] == paper  # no search waits for the walk
    assert kb.add("2402.00003", "researcher-1")["id"] == back  # added again, after the walk found it by hand
    kb.remove(other, "A duplicate.", "researcher-1")  # removed, after the walk found it changed
    __import__("shutil").rmtree(kb.documents_dir / "notes")  # and a folder by hand it found, deleted
    assert time.monotonic() - started < 2
    go.set()
    thread.join(10)
    assert synced == [0]  # none indexed again, dropped or trashed
    assert sorted(found["id"] for found in kb.documents()["documents"]) == sorted([paper, back])
    assert (kb.documents_dir / back / "meta.json").is_file() and not list(kb.trash.glob(f"{back}-*"))
    assert not (kb.documents_dir / other).exists() and kb.sync() == 0
