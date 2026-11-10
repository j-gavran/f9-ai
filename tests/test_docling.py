import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pypdfium2
import pytest
from conftest import BASE
from test_daemon import ME, wait_for

from f9_swarm.atlas.search import AtlasConfig
from f9_swarm.compute import docling as docling_module
from f9_swarm.compute.docling import DoclingConfig, check, markdown
from f9_swarm.config import DEFAULT_PATH, load_config
from f9_swarm.swarm import runner as runner_module
from f9_swarm.swarm.board import Board
from f9_swarm.swarm.pool import DOCLING, Pool

# The model that reads the pages, of kind document, on host b.
READER = {"kind": "document", "family": "granite", "file": "/reader.gguf", "port": 8088, "hosts": ["b"], "args": []}
# A page as the model writes it, in DocTags: a heading, and a paragraph with a formula.
PAGE = (
    "<doctag><section_header_level_1><loc_50><loc_40><loc_450><loc_60>The muon fit</section_header_level_1>"
    "<text><loc_50><loc_80><loc_450><loc_120>Its residuals are flat, with $\\chi^2/n = 1.02$.</text></doctag>"
)


class Model(BaseHTTPRequestHandler):
    """The OpenAI-compatible chat API of the model's server: each request a page, answered in DocTags; with
    `refuse` set, the pages after the first `refuse` are refused.
    """

    asked: ClassVar[list[dict]] = []
    refuse: int | None = None
    answer = PAGE

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Model.asked.append(body)
        if Model.refuse is not None and len(Model.asked) > Model.refuse:
            self.send_response(400)  # not retried, unlike a 500
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        answer = {
            "id": "page", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": Model.answer}, "finish_reason": "stop"}],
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
def server(monkeypatch):
    """Serve the model on a free port, as the server that `server_of` picks."""
    Model.asked, Model.refuse, Model.answer = [], None, PAGE
    found = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=found.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{found.server_address[1]}"
    monkeypatch.setattr(docling_module, "server_of", lambda config, model: SimpleNamespace(root=root))
    yield found
    found.shutdown()


def pdf_of(path, pages):
    """Write a PDF of `pages` blank A4 pages at `path`."""
    document = pypdfium2.PdfDocument.new()
    for _ in range(pages):
        document.new_page(595, 842)
    document.save(str(path))
    return path


def config_of(config_file, **docling):
    return load_config(
        config_file(
            models={**BASE["models"], "reader": READER},
            docling={"enabled": True, "model": "reader", "preset": "granite_docling", **docling},
        )
    )


def test_docling_sends_each_page_to_the_model_and_gives_its_markdown(config_file, server, tmp_path):
    config = config_of(config_file, max_tokens=2048)
    text = markdown(config, pdf_of(tmp_path / "paper.pdf", 3))
    assert text.count("## The muon fit") == 3 and "Its residuals are flat, with $\\chi^2/n = 1.02$." in text
    assert len(Model.asked) == 3  # a request per page
    [message] = Model.asked[0]["messages"]
    assert (Model.asked[0]["model"], Model.asked[0]["max_tokens"]) == ("reader", 2048)
    assert Model.asked[0]["stop"] == ["</doctag>", "<|end_of_text|>"]  # where its preset says a page ends
    parts = {part["type"]: part for part in message["content"]}
    assert parts["text"]["text"] == "Convert this page to docling."  # what its preset asks
    assert parts["image_url"]["image_url"]["url"].startswith("data:image/png;base64,")  # the page as an image


def test_a_pdf_docling_cannot_read_whole_keeps_its_text_from_before(config_file, server, tmp_path):
    config = config_of(config_file, max_pages=2)
    with pytest.raises(RuntimeError, match="3 pages, exceeding the max_num_pages limit of 2"):
        markdown(config, pdf_of(tmp_path / "long.pdf", 3))
    assert Model.asked == []  # not a page sent
    config.docling.max_pages = 200
    config.docling.concurrency = 1
    Model.refuse = 1  # the server fails on a page: its text would lack it
    with pytest.raises(RuntimeError, match=r"could not read 2 of the 3 pages of paper\.pdf: VLM inference failed"):
        markdown(config, pdf_of(tmp_path / "paper.pdf", 3))
    Model.refuse, Model.answer = None, "<doctag></doctag>"  # a scan without a word, say
    with pytest.raises(RuntimeError, match="no text"):
        markdown(config, pdf_of(tmp_path / "scan.pdf", 1))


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


def test_a_runner_says_it_reads_pdfs_when_docling_is_installed(monkeypatch, tmp_path):
    cern = SimpleNamespace(private=lambda: tmp_path)
    config = SimpleNamespace(models={}, cern=cern, claude=None, atlas=AtlasConfig())
    assert runner_module.readiness(config)[DOCLING] is None
    monkeypatch.setattr(runner_module.importlib.util, "find_spec", lambda name: None)
    assert runner_module.readiness(config)[DOCLING] == "Docling is not installed: `uv sync` adds it"
