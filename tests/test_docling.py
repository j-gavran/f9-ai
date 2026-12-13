import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import BASE
from test_daemon import ME, wait_for

from f9_ai.atlas.search import AtlasConfig
from f9_ai.cds import CdsConfig
from f9_ai.compute import docling as docling_module
from f9_ai.compute import hosts
from f9_ai.compute.docling import (
    DOCUMENTS,
    IMAGES,
    DoclingConfig,
    blank_pages,
    by_model,
    check,
    document_markdown,
    markdown,
    page_markdown,
    servers_of,
    suffix_of,
)
from f9_ai.compute.hosts import HostUnavailable
from f9_ai.config import DEFAULT_PATH, load_config
from f9_ai.gitlab import GitLabConfig
from f9_ai.indico import IndicoConfig
from f9_ai.swarm import resources as resources_module
from f9_ai.swarm import runner as runner_module
from f9_ai.swarm.board import Board
from f9_ai.swarm.knowledge import MAIN_CHARS, _Reader
from f9_ai.swarm.pool import DOCLING, Pool
from f9_ai.swarm.resources import AssistantTools

# The model that reads the pages, of kind document, on host b.
READER = {"kind": "document", "family": "granite", "file": "/reader.gguf", "port": 8088, "hosts": ["b"], "args": []}
# A page as the model writes it, in DocTags: a heading, and a paragraph with a formula.
PAGE = (
    "<doctag><section_header_level_1><loc_50><loc_40><loc_450><loc_60>The muon fit</section_header_level_1>"
    "<text><loc_50><loc_80><loc_450><loc_120>Its residuals are flat, with $\\chi^2/n = 1.02$.</text></doctag>"
)


class Model(BaseHTTPRequestHandler):
    """The OpenAI-compatible chat API of a server of the model: each request a page, answered in DocTags with the
    `answer` of its server; with `refuse` set, the pages after the first `refuse` are refused; with `together`, a
    barrier, its first page waits for the first page of the other servers.
    """

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server = self.server
        server.asked.append(body)
        refused = server.refuse is not None and len(server.asked) > server.refuse
        if server.together is not None and len(server.asked) == 1:
            try:
                server.together.wait()
            except threading.BrokenBarrierError:
                refused = True  # the parts were not read at once
        if refused:
            self.send_response(400)  # not retried, unlike a 500
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        answer = {
            "id": "page", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": server.answer}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 900, "completion_tokens": 60, "total_tokens": 960},
        }  # fmt: skip
        data = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):  # noqa: A002  the signature of the base class
        pass


@pytest.fixture
def servers(monkeypatch):
    """Return a function that serves the model on a pc more, on a free port, and the numbers of servers that
    `servers_of` was asked for: it gives those started, as many as it is asked for at most.
    """
    started: list[ThreadingHTTPServer] = []
    wanted: list[int] = []

    def start(answer=PAGE, together=None):
        found = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        found.asked, found.refuse, found.answer, found.together = [], None, answer, together
        found.root = f"http://127.0.0.1:{found.server_address[1]}"
        threading.Thread(target=found.serve_forever, daemon=True).start()
        started.append(found)
        return found

    monkeypatch.setattr(
        docling_module, "servers_of", lambda config, model, count: wanted.append(count) or started[:count]
    )
    yield start, wanted
    for found in started:
        found.shutdown()


def page(words):
    """Return a page of `words` alone, in DocTags."""
    return f"<doctag><text><loc_50><loc_80><loc_450><loc_120>{words}</text></doctag>"


def docx_of(path):
    """Write a DOCX of a heading, a paragraph and a table at `path`."""
    import docx

    document = docx.Document()
    document.add_heading("The muon fit", 1)
    document.add_paragraph("Its residuals are flat.")
    table = document.add_table(rows=2, cols=2)
    for row, cells in enumerate((("bin", "events"), ("1", "42"))):
        for column, words in enumerate(cells):
            table.cell(row, column).text = words
    document.save(str(path))
    return path


def png_of(path):
    """Write a white PNG image at `path`."""
    from PIL import Image

    Image.new("RGB", (400, 300), "white").save(path)
    return path


def pdf_of(path, pages, blank=()):
    """Write a PDF of `pages` A4 pages at `path`, a black bar on each but the pages of `blank`."""
    from PIL import Image, ImageDraw

    images = []
    for number in range(1, pages + 1):
        image = Image.new("RGB", (595, 842), "white")
        if number not in blank:
            ImageDraw.Draw(image).rectangle((50, 80, 450, 120), fill="black")
        images.append(image)
    images[0].save(path, save_all=True, append_images=images[1:], resolution=72)
    return path


def config_of(config_file, **docling):
    return load_config(
        config_file(
            models={**BASE["models"], "reader": READER},
            docling={"enabled": True, "model": "reader", "preset": "granite_docling", **docling},
        )
    )


def test_docling_sends_each_page_to_the_model_and_gives_its_markdown(config_file, servers, tmp_path):
    start, wanted = servers
    server = start()
    config = config_of(config_file, max_tokens=2048)
    text = markdown(config, pdf_of(tmp_path / "paper.pdf", 3))
    assert wanted == [1]  # a pc for each four pages
    assert text.count("## The muon fit") == 3 and "Its residuals are flat, with $\\chi^2/n = 1.02$." in text
    assert len(server.asked) == 3  # a request per page
    [message] = server.asked[0]["messages"]
    assert (server.asked[0]["model"], server.asked[0]["max_tokens"]) == ("reader", 2048)
    assert server.asked[0]["stop"] == ["</doctag>", "<|end_of_text|>"]  # where its preset says a page ends
    parts = {part["type"]: part for part in message["content"]}
    assert parts["text"]["text"] == "Convert this page to docling."  # what its preset asks
    assert parts["image_url"]["image_url"]["url"].startswith("data:image/png;base64,")  # the page as an image


def test_the_pcs_that_serve_the_model_read_a_part_of_the_pages_each_at_once(config_file, servers, tmp_path):
    start, wanted = servers
    together = threading.Barrier(2, timeout=10)
    first, second = start(page("From the first pc"), together), start(page("From the second pc"), together)
    text = markdown(config_of(config_file, concurrency=2), pdf_of(tmp_path / "paper.pdf", 5))
    assert wanted == [3]  # a pc for each two pages, of which two serve the model
    assert (len(first.asked), len(second.asked)) == (3, 2)  # pages 1 to 3, and 4 and 5
    assert text.split("\n\n") == ["From the first pc"] * 3 + ["From the second pc"] * 2  # in their order


def test_docling_reads_the_pages_asked_for_alone(config_file, servers, tmp_path):
    start, wanted = servers
    together = threading.Barrier(2, timeout=10)
    first, second = start(page("From the first pc"), together), start(page("From the second pc"), together)
    config = config_of(config_file, concurrency=2)
    text = markdown(config, pdf_of(tmp_path / "paper.pdf", 9), first=3, last=6)
    assert wanted == [2]  # a pc for each two of its four pages
    assert (len(first.asked), len(second.asked)) == (2, 2)  # pages 3 and 4, and 5 and 6
    assert text.split("\n\n") == ["From the first pc"] * 2 + ["From the second pc"] * 2
    with pytest.raises(RuntimeError, match=r"paper\.pdf has 9 page\(s\): pages 8 to 10 are not all among them"):
        markdown(config, tmp_path / "paper.pdf", first=8, last=10)
    config.docling.max_pages = 3
    with pytest.raises(RuntimeError, match=r"paper\.pdf has 4 pages to read: Docling reads 1 to 3"):
        markdown(config, tmp_path / "paper.pdf", first=3, last=6)


def test_docling_leaves_out_blank_pages_of_which_the_model_would_make_words_up(config_file, servers, tmp_path):
    start, wanted = servers
    server = start()
    pdf = pdf_of(tmp_path / "paper.pdf", 5, blank=(2, 4))
    assert blank_pages(pdf, 1, 5) == {2, 4} and blank_pages(png_of(tmp_path / "page.png"), 1, 1) == set()
    text = markdown(config_of(config_file), pdf)
    assert wanted == [1] and len(server.asked) == 3 and text.count("## The muon fit") == 3  # pages 1, 3 and 5
    with pytest.raises(RuntimeError, match=r"no text in paper\.pdf: its pages are blank"):
        markdown(config_of(config_file), pdf, first=4, last=4)


def test_ocr_pdf_of_f9_ai_mcp_reads_a_pdf_of_yours_into_markdown_beside_it(config_file, servers, tmp_path, monkeypatch):
    start, _ = servers
    server = start()
    config = config_of(config_file)
    outs = []
    read = docling_module.markdown

    def markdown_of(config, path, out, first, last):
        outs.append(out)
        return read(config, path, out, first, last)

    monkeypatch.setattr(docling_module, "markdown", markdown_of)

    class Daemon:
        def get(self, path, **params):
            assert path == "/api/out"
            return {"out": {"b": ["m"]}}  # a pc out of another model

    tools = AssistantTools(config, tmp_path / "config.yaml", None, workdir=tmp_path)
    assert tools.call("ocr_pdf", json.dumps({"file": "paper.pdf"})) == "Error: Log in first, with f9-ai login."
    tools = AssistantTools(config, tmp_path / "config.yaml", Daemon(), workdir=tmp_path)
    assert "ocr_pdf" in {schema["function"]["name"] for schema in tools.schemas()}
    assert "ocr_pdf turns a PDF or an image of this machine into a Markdown file" in tools.instructions()
    pdf_of(tmp_path / "paper.pdf", 3)
    said = tools.call("ocr_pdf", json.dumps({"file": "paper.pdf"}))
    assert said.startswith(f"Read every page of paper.pdf with OCR into {tmp_path / 'paper.md'}: ")
    assert said.count("## The muon fit") == 3 and (tmp_path / "paper.md").read_text().count("## The muon fit") == 3
    assert outs == [{"b": ["m"]}]  # it reads on no pc out of its model, as the daemon says
    again = tools.call("ocr_pdf", json.dumps({"file": "paper.pdf", "pages": "2-3"}))
    assert again == f"Error: {tmp_path / 'paper.md'} exists: give out, the file for the Markdown."  # yours stays
    said = tools.call("ocr_pdf", json.dumps({"file": str(tmp_path / "paper.pdf"), "pages": "2-3", "out": "p.md"}))
    assert said.startswith(f"Read pages 2 to 3 of paper.pdf with OCR into {tmp_path / 'p.md'}: ")
    assert said.count("## The muon fit") == 2 and (tmp_path / "p.md").read_text().count("## The muon fit") == 2
    assert len(server.asked) == 5
    monkeypatch.setattr(resources_module, "OCR_HEAD", 20)  # the answer gives the file's start, the file all of it
    said = tools.call("ocr_pdf", json.dumps({"file": "paper.pdf", "pages": "1", "out": "s.md"}))
    whole = (tmp_path / "s.md").read_text().strip()
    assert said.endswith(
        f": {len(whole)} characters of Markdown.\n\n{whole[:20]}\n\n[... {len(whole) - 20} characters more in the file]"
    )
    for pages in ("3-1", "x", "0"):
        wrong = tools.call("ocr_pdf", json.dumps({"file": "paper.pdf", "pages": pages, "out": "q.md"}))
        assert wrong == f"Error: pages names a page or a range of them, such as 3-7, not {pages}."
    beyond = tools.call("ocr_pdf", json.dumps({"file": "paper.pdf", "pages": "4", "out": "q.md"}))
    assert beyond == "Error: RuntimeError: paper.pdf has 3 page(s): pages 4 to 4 are not all among them."
    (tmp_path / "notes.txt").write_text("words")
    assert tools.call("ocr_pdf", json.dumps({"file": "notes.txt"})) == "Error: notes.txt is no PDF or image."
    assert tools.call("ocr_pdf", json.dumps({"file": "lost.pdf"})) == f"Error: No file {tmp_path / 'lost.pdf'}."

    def busy(config, model, count):
        raise HostUnavailable("No pc serves reader now: b is busy.")

    monkeypatch.setattr(docling_module, "servers_of", busy)
    said = tools.call("ocr_pdf", json.dumps({"file": "paper.pdf", "out": "r.md"}))
    assert said == "Error: No GPU pc reads it now: No pc serves reader now: b is busy."
    config.docling.enabled = False
    said = tools.call("ocr_pdf", json.dumps({"file": "paper.pdf", "out": "r.md"}))
    assert said == "Error: F9 AI reads no PDF with OCR: docling is off in its config."


def test_a_pdf_docling_cannot_read_whole_keeps_its_text_from_before(config_file, servers, tmp_path):
    start, _ = servers
    server = start()
    config = config_of(config_file, max_pages=2)
    with pytest.raises(RuntimeError, match=r"long\.pdf has 3 pages: Docling reads 1 to 2"):
        markdown(config, pdf_of(tmp_path / "long.pdf", 3))
    assert server.asked == []  # not a page sent
    (tmp_path / "broken.pdf").write_bytes(b"%PDF-1.4 the slides")
    with pytest.raises(RuntimeError, match="Failed to load document"):  # a try of three, as for a page that failed
        markdown(config, tmp_path / "broken.pdf")
    config.docling.max_pages = 200
    config.docling.concurrency = 1
    server.refuse = 1  # the server fails on a page: its text would lack it
    with pytest.raises(RuntimeError, match=r"could not read 2 of pages 1 to 3 of paper\.pdf: VLM inference failed"):
        markdown(config, pdf_of(tmp_path / "paper.pdf", 3))
    server.refuse, server.answer = None, "<doctag></doctag>"  # a scan without a word, say
    with pytest.raises(RuntimeError, match="no text"):
        markdown(config, pdf_of(tmp_path / "scan.pdf", 1))


def test_the_pages_go_to_the_pcs_of_the_model_in_its_order_that_serve_it_or_have_room(config_file, monkeypatch):
    config = config_of(config_file)
    model = config.models["reader"]
    model.hosts = ["b", "a"]
    down: set[str] = set()

    def ensure(server, state=None, abort=None):
        if server.host.name in down:
            raise HostUnavailable(f"{server.host.name} cannot start reader: 7300/8192 MiB used.")

    monkeypatch.setattr(hosts.Server, "ensure", ensure)
    assert [server.host.name for server in servers_of(config, model, 1)] == ["b"]  # its first pc, and no more
    assert [server.host.name for server in servers_of(config, model, 3)] == ["b", "a"]
    down.add("b")
    assert [server.host.name for server in servers_of(config, model, 2)] == ["a"]  # one without room is left out
    config.swarm.skip_hosts = ["a"]
    with pytest.raises(HostUnavailable, match=r"No pc serves reader now: b cannot start reader: 7300/8192 MiB used\."):
        servers_of(config, model, 2)


def test_the_config_names_a_local_model_of_kind_document_for_docling(config_file):
    assert config_of(config_file).docling.model == "reader"
    off = load_config(config_file(docling={"enabled": False, "model": "none"}))  # unchecked while it is off
    assert not off.docling.enabled
    with pytest.raises(ValueError, match=r"docling\.model names m, which is not a local model of kind document"):
        load_config(config_file(docling={"enabled": True, "model": "m"}))
    with pytest.raises(ValueError, match=r"docling\.preset names none of Docling's presets"):
        config_of(config_file, preset="")
    with pytest.raises(ValueError, match="must be positive"):
        config_of(config_file, concurrency=0)
    with pytest.raises(ValueError, match=r"agent\.models names reader, which is not a local chat model"):
        load_config(config_file(models={**BASE["models"], "reader": READER}, agent={"models": ["reader"]}))


def test_the_shipped_config_reads_pdfs_with_a_model_of_kind_document_and_a_preset_docling_has():
    config = load_config(DEFAULT_PATH)
    assert config.docling.enabled and config.models[config.docling.model].kind == "document"
    check(config.docling)
    with pytest.raises(ValueError, match=r"docling\.preset granite_doclin is none of Docling's: .*granite_docling"):
        check(DoclingConfig(enabled=True, model="reader", preset="granite_doclin"))


def test_the_pool_has_a_runner_that_reaches_the_gpu_pcs_read_a_pdf_and_takes_its_markdown_at_once(tmp_path):
    pool = Pool({}, Board(tmp_path / "board.db", 100, 1500))
    runner = pool.hello(ME, "pc18", {"local": "No Kerberos ticket", "docling": None}, None)
    paper = Path("/knowledge_base/documents/file-slides-1a2b/paper.pdf")
    assert pool.convert(paper, 60) == ("wait", "No runner with Docling reaches the GPU pcs.")  # nor is it asked
    pool.poll(runner.token, {"ready": {}, "cern_ends": None}, 0)
    assert pool.convert(paper, 60)[0] == "wait"  # a runner from before Docling: it would not answer
    assert not runner.jobs
    pool.poll(runner.token, {"ready": {"docling": None}, "cern_ends": None}, 0)
    for answer, found in (
        (["done", 0, "## Results"], ("done", "## Results")),
        (["wait", None, "No pc serves reader now."], ("wait", "No pc serves reader now.")),
        (["fail", None, "RuntimeError: Docling found no text"], ("fail", "RuntimeError: Docling found no text")),
    ):
        taken: list[tuple[str, str]] = []
        thread = threading.Thread(target=lambda into=taken: into.append(pool.convert(paper, 60)))
        thread.start()
        wait_for(lambda: runner.jobs)
        [job] = pool.poll(runner.token, {}, 0)["jobs"]
        assert (job["kind"], job["path"]) == ("convert", str(paper))  # the PDF where the daemon keeps it
        pool.result(runner.token, job["id"], answer)
        thread.join(10)
        assert taken == [found]
    text = "## R\u00e9sultats\n\n" + "A long book. " * 10
    taken = []
    thread = threading.Thread(target=lambda: taken.append(pool.convert(paper, 60)))
    thread.start()
    wait_for(lambda: runner.jobs)
    [job] = pool.poll(runner.token, {}, 0)["jobs"]
    pool.part(runner.token, job["id"], text.encode()[:5])  # bytes: a part may end within a character
    pool.part(runner.token, job["id"], text.encode()[5:])
    pool.result(runner.token, job["id"], ["done", 0, ""])
    thread.join(10)
    assert taken == [("done", text)]  # its Markdown in parts, as a long book's is larger than a request may be


def test_a_runner_sends_the_markdown_of_a_long_pdf_in_parts_that_each_fit_a_request(config_file, tmp_path, monkeypatch):
    running = runner_module.Runner(load_config(config_file()), None, "")
    sent: list[tuple[str, dict]] = []
    running.link = SimpleNamespace(call=lambda method, path, token, data: sent.append((path, data)))
    text = "## R\u00e9sultats\n\n" + "A table of the fit. " * 200  # 4015 bytes
    monkeypatch.setattr(runner_module, "markdown", lambda config, path, out: text)
    monkeypatch.setattr(runner_module, "PART_BYTES", 1000)
    running.convert({"id": "j1", "path": str(tmp_path / "book.pdf")})
    parts = [data for path, data in sent if path == "/runner/part"]
    assert len(parts) == 5 and {data["id"] for data in parts} == {"j1"}
    assert b"".join(base64.b64decode(data["data"]) for data in parts).decode() == text
    assert sent[-1] == ("/runner/result", {"id": "j1", "result": ["done", 0, ""]})


def test_a_result_too_large_for_a_request_fails_rather_than_stop_every_poll(config_file, monkeypatch):
    running = runner_module.Runner(load_config(config_file()), None, "")
    running._ready_at = time.time()  # no readiness in this report
    monkeypatch.setattr(runner_module, "RESULT_BYTES", 1000)
    running.results = {"j1": ["done", 0, "x" * 2000], "j2": ["done", 0, "## Results"]}
    why = "Its result, of 2015 bytes, is larger than a request to the F9 AI daemon may be."
    assert running.report()["results"] == {"j1": ["fail", None, why], "j2": ["done", 0, "## Results"]}
    assert running.results["j1"] == ["fail", None, why]  # until a poll brings it


def test_a_runner_says_it_reads_pdfs_when_docling_is_installed(monkeypatch, tmp_path):
    cern = SimpleNamespace(private=lambda: tmp_path, proxy="")  # at CERN: no tunnel
    config = SimpleNamespace(
        models={},
        cern=cern,
        claude=None,
        atlas=AtlasConfig(),
        indico=IndicoConfig(),
        gitlab=GitLabConfig(),
        cds=CdsConfig(),
        swarm=SimpleNamespace(code_dir=""),
    )
    assert runner_module.readiness(config)[DOCLING] is None
    monkeypatch.setattr(runner_module.importlib.util, "find_spec", lambda name: None)
    assert runner_module.readiness(config)[DOCLING] == "Docling is not installed: `uv sync` adds it"


def test_docling_writes_a_web_page_as_a_reader_without_javascript_sees_it(tmp_path):
    forum = """<html><head><title>TTree::Draw is slow</title><script>var x = 1;</script></head><body>
    <nav>Home Categories Latest</nav><noscript><h1>TTree::Draw is slow</h1><p>Use <code>SetCacheSize</code>, see
    <a href="/t/42">the cache</a>.</p><table><tr><th>cache</th><th>seconds</th></tr><tr><td>0</td><td>95</td></tr>
    </table><form><button>Reply</button></form><nav>Suggested topics</nav></noscript>
    <footer>Powered by Discourse</footer></body></html>"""
    assert page_markdown(forum, MAIN_CHARS, _Reader.SKIP) == (
        "# TTree::Draw is slow\n\nUse `SetCacheSize`, see the cache.\n\n| cache | seconds |\n| - | - |\n| 0 | 95 |"
    )  # the posts in <noscript>, links as their words, tables compact; no menus, scripts or footers
    article = "<p>" + "The abstract and the sections of the article. " * 20 + "</p>"
    journal = (
        f"<html><body><header>Skip to main content</header><div>Advertisement</div><main>{article}</main></body></html>"
    )
    assert page_markdown(journal, MAIN_CHARS, _Reader.SKIP).startswith("The abstract")  # its <main> alone


def test_docling_reads_documents_without_the_model(tmp_path):
    assert document_markdown(docx_of(tmp_path / "fit.docx")) == (
        "## The muon fit\n\nIts residuals are flat.\n\n| bin | events |\n| - | - |\n| 1 | 42 |"
    )
    (tmp_path / "counts.csv").write_text("bin,events\n1,42\n")
    assert document_markdown(tmp_path / "counts.csv") == "| bin | events |\n| - | - |\n| 1 | 42 |"
    (tmp_path / "broken.docx").write_bytes(b"not a zip")
    with pytest.raises(RuntimeError, match=r"Docling could not read broken\.docx"):
        document_markdown(tmp_path / "broken.docx")


def test_the_model_reads_an_image_as_a_page(config_file, servers, tmp_path):
    start, wanted = servers
    server = start(page("A plot of the muon fit"))
    assert markdown(config_of(config_file), png_of(tmp_path / "plot.png")) == "A plot of the muon fit"
    assert wanted == [1] and len(server.asked) == 1


def test_the_files_docling_reads_by_their_names_or_media_types_as_docling_knows_them():
    from docling.datamodel.base_models import FormatToExtensions

    word = "application/vnd.openxmlformats-officedocument.wordprocessingml.document; charset=binary"
    assert suffix_of("talk.PPTX") == ".pptx" and suffix_of("/attachments/2", word) == ".docx"
    assert suffix_of("notes.txt") == suffix_of("paper.pdf") == suffix_of("/", "text/html") == ""  # kept as they are
    assert by_model("paper.pdf") and by_model("document.png") and not by_model("document.docx")
    known = {f".{suffix}" for suffixes in FormatToExtensions.values() for suffix in suffixes}
    assert set(IMAGES + DOCUMENTS) <= known  # as Docling names them
