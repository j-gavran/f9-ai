"""PDFs to Markdown with Docling, which sends their pages to a vision model of the GPU pcs: the knowledge base's PDFs
without a TeX source, of which pdftotext reads the words alone, come with their tables and their formulas in LaTeX.

A runner converts for the daemon, as it embeds: it reaches the pcs with its user's Kerberos ticket, and starts the
model's servers where none answers. The pages of a PDF are shared among the pcs that serve the model, which read
their parts at once. Docling renders each page as an image and asks the server's OpenAI-compatible API to write it
down, with the prompt of the model's preset of Docling, which also says how the model writes, such as DocTags;
Docling turns that into Markdown.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from f9_swarm.compute.hosts import HostUnavailable, LocalModel, Server

if TYPE_CHECKING:
    from f9_swarm.config import Config


@dataclass
class DoclingConfig:
    """Docling for the knowledge base's PDFs without a TeX source, from the `docling` section of the config."""

    enabled: bool = False  # read them with Docling too, after pdftotext, whose text they keep until it is done
    model: str = ""  # the local model of kind document that reads the pages, on its hosts
    preset: str = ""  # Docling's preset of that model, such as granite_docling: what it is asked, and how it writes
    scale: float = 2.0  # of the images of the pages, against 72 dots per inch
    concurrency: int = 4  # pages at once on each pc: as many as the model's server has slots
    max_tokens: int = 4096  # the most a page may take
    page_seconds: float = 120.0  # how long a page may take
    max_pages: int = 200  # a longer PDF keeps pdftotext's text

    def __post_init__(self) -> None:
        self.enabled = bool(self.enabled)
        self.model = str(self.model)
        self.preset = str(self.preset)
        self.scale = float(self.scale)
        self.concurrency = int(self.concurrency)
        self.max_tokens = int(self.max_tokens)
        self.page_seconds = float(self.page_seconds)
        self.max_pages = int(self.max_pages)
        if min(self.scale, self.concurrency, self.max_tokens, self.page_seconds, self.max_pages) <= 0:
            raise ValueError("docling: scale, concurrency, max_tokens, page_seconds and max_pages must be positive.")


def check(settings: DoclingConfig) -> None:
    """Raise ValueError when `settings.preset` is no preset of Docling's."""
    from docling.datamodel.pipeline_options import VlmConvertOptions  # here: it takes Docling half a second

    presets = VlmConvertOptions.list_preset_ids()
    if settings.preset not in presets:
        raise ValueError(f"docling.preset {settings.preset} is none of Docling's: {', '.join(presets)}.")


def servers_of(config: "Config", model: LocalModel, wanted: int) -> list[Server]:
    """Return up to `wanted` servers of `model` that answer through their tunnels, one per pc: on the pcs of the
    model, in its order, those that serve it or have room to start it. Raises HostUnavailable when none does.
    """
    hosts = {host.name: host for host in config.make_hosts()}
    found: list[Server] = []
    reasons = []
    for name in model.hosts:
        if len(found) == wanted:
            break
        if name not in hosts or name in config.swarm.skip_hosts:
            continue
        server = hosts[name].servers[model.name]
        try:
            server.ensure()
        except HostUnavailable as e:
            reasons.append(str(e))
            continue
        found.append(server)
    if not found:
        raise HostUnavailable(f"No pc serves {model.name} now: {'; '.join(reasons) or 'none has it'}.")
    return found


def markdown(config: "Config", pdf: Path) -> str:
    """Return the text of PDF `pdf` in Markdown, as Docling reads it with the model of `docling.model`: its pages
    shared among the pcs that serve the model, one for each `docling.concurrency` pages at most. Raises
    HostUnavailable when no pc serves the model now, and RuntimeError when it cannot read the PDF: one of more than
    `docling.max_pages` pages, or of which a page failed, as its text would lack it, or without text.
    """
    # Here: Docling takes a second to import, and only a runner converts.
    import pypdfium2
    from docling.utils.locks import pypdfium2_lock

    settings = config.docling
    model = config.models[settings.model]
    if not isinstance(model, LocalModel):
        raise RuntimeError(f"docling.model {settings.model} is no local model.")
    with pypdfium2_lock:  # pdfium is not thread-safe, and Docling uses it too
        document = pypdfium2.PdfDocument(str(pdf))
        pages = len(document)
        document.close()
    if not 0 < pages <= settings.max_pages:
        raise RuntimeError(
            f"{pdf.name} has {pages} pages: Docling reads 1 to {settings.max_pages} (docling.max_pages)."
        )
    servers = servers_of(config, model, -(-pages // settings.concurrency))
    share = -(-pages // len(servers))
    parts = [
        (servers[index], first, min(first + share - 1, pages)) for index, first in enumerate(range(1, pages + 1, share))
    ]
    with ThreadPoolExecutor(len(parts)) as pool:
        texts = list(pool.map(lambda part: read_pages(config, pdf, *part), parts))
    text = "\n\n".join(texts).strip()
    if not text:
        raise RuntimeError(f"Docling found no text in {pdf.name}.")
    return text


def read_pages(config: "Config", pdf: Path, server: Server, first: int, last: int) -> str:
    """Return pages `first` to `last` of PDF `pdf` in Markdown, as Docling reads them with `server`. Raises
    RuntimeError when it could not, or when a page failed, as the text would lack it.
    """
    from docling.datamodel.base_models import ConversionStatus, InputFormat, VlmStopReason
    from docling.datamodel.pipeline_options import VlmConvertOptions, VlmPipelineOptions
    from docling.datamodel.vlm_engine_options import ApiVlmEngineOptions, VlmEngineType
    from docling.document_converter import DocumentConverter, FormatOption, PdfFormatOption
    from docling.pipeline.vlm_pipeline import VlmPipeline
    from pydantic import AnyUrl

    settings = config.docling
    engine = ApiVlmEngineOptions(
        engine_type=VlmEngineType.API,  # OpenAI's, as llama.cpp serves it
        url=AnyUrl(f"{server.root}/v1/chat/completions"),
        params={"model": settings.model, "max_tokens": settings.max_tokens},
        timeout=settings.page_seconds,
        concurrency=settings.concurrency,
    )
    reader = VlmConvertOptions.from_preset(
        settings.preset, engine_options=engine, scale=settings.scale, batch_size=settings.concurrency
    )
    options = VlmPipelineOptions(vlm_options=reader, enable_remote_services=True)  # the server is remote to Docling
    format_options: dict[InputFormat, FormatOption] = {
        InputFormat.PDF: PdfFormatOption(pipeline_cls=VlmPipeline, pipeline_options=options)
    }
    converter = DocumentConverter(format_options=format_options)
    result = converter.convert(str(pdf), page_range=(first, last), raises_on_error=False)
    why = "; ".join(error.error_message for error in result.errors[:3]) or result.status.value
    pages = f"pages {first} to {last} of {pdf.name}"
    if result.status not in (ConversionStatus.SUCCESS, ConversionStatus.PARTIAL_SUCCESS):
        raise RuntimeError(f"Docling could not read {pages}: {why}")
    failed = [
        page.page_no
        for page in result.pages
        if page.predictions.vlm_response is None
        or page.predictions.vlm_response.stop_reason == VlmStopReason.INFERENCE_ERROR
    ]  # a page cut at max_tokens keeps what it has
    if failed:
        raise RuntimeError(f"Docling could not read {len(failed)} of {pages}: {why}")
    return str(result.document.export_to_markdown()).strip()
