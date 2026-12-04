"""The knowledge base's documents without a TeX source in Markdown, with Docling: PDFs and images, of which a vision
model of the GPU pcs reads the pages, with their tables and their formulas in LaTeX, where pdftotext reads the words
of a PDF alone; and web pages, office documents, OpenDocument, CSV and AsciiDoc files, which Docling reads without it.

A runner reads PDFs and images for the daemon, as it embeds: it reaches the pcs with its user's Kerberos ticket, and
starts the model's servers where none answers. The pages of a PDF are shared among the pcs that serve the model,
which read their parts at once. Docling renders each page as an image and asks the server's OpenAI-compatible API to
write it down, with the prompt of the model's preset of Docling, which also says how the model writes, such as
DocTags; Docling turns that into Markdown. The daemon reads the other files itself, at once.
"""

from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

from f9_ai.compute.hosts import HostUnavailable, LocalModel, Server
from f9_ai.swarm.allocations import leaving_out

if TYPE_CHECKING:
    from f9_ai.config import Config

BLANK_SCALE = 0.5  # of the small image of a page that says whether it is blank, against 72 dots per inch
WHITE = 230  # the grey of a blank page's darkest pixel at least, of 0 to 255
# Files Docling reads besides PDFs and web pages, by suffix: images, of which the model reads the page, and documents,
# which Docling reads without it. A text or a TeX file is kept as it is.
IMAGES = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".gif")
DOCUMENTS = (".docx", ".pptx", ".xlsx", ".odt", ".ods", ".odp", ".csv", ".adoc", ".asciidoc")
MEDIA_TYPES = {  # the suffix of a file a server sends, by its media type, for an address without one
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.oasis.opendocument.presentation": ".odp",
    "text/csv": ".csv",
    "text/asciidoc": ".adoc",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/tiff": ".tiff",
    "image/bmp": ".bmp",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


@dataclass
class DoclingConfig:
    """Docling for the knowledge base's documents without a TeX source, from the `docling` section of the config."""

    enabled: bool = False  # write their text in Markdown, and take every file Docling reads
    model: str = ""  # the local model of kind document that reads the pages, on its hosts
    preset: str = ""  # Docling's preset of that model, such as granite_docling: what it is asked, and how it writes
    scale: float = 2.0  # of the images of the pages, against 72 dots per inch
    concurrency: int = 4  # pages at once on each pc: as many as the model's server has slots
    max_tokens: int = 4096  # the most a page may take
    page_seconds: float = 120.0  # how long a page may take
    max_pages: int = 1000  # a longer PDF keeps pdftotext's text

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


def suffix_of(name: str, media_type: str = "") -> str:
    """Return the suffix of file `name`, or of its media type, when Docling reads it besides PDFs and web pages,
    such as .docx or .png; else an empty one.
    """
    suffix = Path(name).suffix.lower()
    if suffix in IMAGES + DOCUMENTS:
        return suffix
    return MEDIA_TYPES.get(media_type.split(";")[0].strip().lower(), "")


def by_model(name: str) -> bool:
    """Return whether the model reads file `name` page by page, a runner for the daemon: a PDF or an image."""
    return Path(name).suffix.lower() in (".pdf", *IMAGES)


def export(document: Any) -> str:
    """Return a document of Docling in Markdown: its tables compact, its links as their words, without the
    placeholders of its images.
    """
    from docling_core.transforms.serializer.markdown import MarkdownDocSerializer, MarkdownParams

    params = MarkdownParams(include_hyperlinks=False, compact_tables=True, image_placeholder="")
    return str(MarkdownDocSerializer(doc=document, params=params).serialize().text).strip()


def page_markdown(markup: str, main_chars: int, skip: Collection[str]) -> str:
    """Return web page `markup` in Markdown, as a reader without JavaScript sees it, without the elements of `skip`,
    such as its menus and scripts, but with what it shows in <noscript>, such as the posts of a Discourse forum:
    its <main> alone when that holds `main_chars` of its text, else all of it. Raises RuntimeError when Docling
    cannot read it.
    """
    from bs4 import BeautifulSoup  # Docling reads web pages with it
    from docling.datamodel.base_models import DocumentStream, InputFormat
    from docling.document_converter import DocumentConverter

    soup = BeautifulSoup(markup, "html.parser")
    for tag in soup.find_all(list(skip)):
        tag.decompose()
    for tag in soup.find_all("noscript"):
        tag.unwrap()
    main = soup.find("main")
    shown = main if main is not None and len(main.get_text(" ", strip=True)) >= main_chars else soup.body or soup
    stream = DocumentStream(name="page.html", stream=BytesIO(f"<html><body>{shown}</body></html>".encode()))
    result = DocumentConverter(allowed_formats=[InputFormat.HTML]).convert(stream, raises_on_error=False)
    return _written(result, "the page")


def document_markdown(path: Path) -> str:
    """Return document `path` in Markdown: a file of DOCUMENTS, which Docling reads without the model. Raises
    RuntimeError when it cannot.
    """
    from docling.document_converter import DocumentConverter

    result = DocumentConverter().convert(str(path), raises_on_error=False)
    return _written(result, path.name)


def _written(result: Any, what: str) -> str:
    """Return the Markdown of `result`, a conversion of Docling; raise RuntimeError when it failed."""
    from docling.datamodel.base_models import ConversionStatus

    if result.status not in (ConversionStatus.SUCCESS, ConversionStatus.PARTIAL_SUCCESS) or result.document is None:
        why = "; ".join(error.error_message for error in result.errors[:3]) or result.status.value
        raise RuntimeError(f"Docling could not read {what}: {why}")
    return export(result.document)


def pages_of(path: Path) -> int:
    """Return how many pages PDF or image `path` has: 1 of an image. Raises RuntimeError, pdfium's, of a PDF that
    pdfium cannot open.
    """
    if path.suffix.lower() != ".pdf":
        return 1
    # Here: Docling takes a second to import, and only a runner converts, or the daemon that hands it a PDF.
    import pypdfium2
    from docling.utils.locks import pypdfium2_lock

    with pypdfium2_lock:  # pdfium is not thread-safe, and Docling uses it too
        document = pypdfium2.PdfDocument(str(path))
        try:
            return len(document)
        finally:
            document.close()


def blank_pages(path: Path, first: int, last: int) -> set[int]:
    """Return the pages from `first` to `last` of PDF `path` that are blank, white all over, such as the back of a
    title page, of which the model would make words up; of an image, none.
    """
    if path.suffix.lower() != ".pdf":
        return set()
    import pypdfium2
    from docling.utils.locks import pypdfium2_lock

    found = set()
    with pypdfium2_lock:  # pdfium is not thread-safe, and Docling uses it too
        document = pypdfium2.PdfDocument(str(path))
        try:
            for number in range(first, last + 1):
                darkest, _ = document[number - 1].render(scale=BLANK_SCALE).to_pil().convert("L").getextrema()
                if darkest >= WHITE:
                    found.add(number)
        finally:
            document.close()
    return found


def markdown(
    config: "Config", path: Path, out: dict[str, list[str]] | None = None, first: int = 1, last: int = 0
) -> str:
    """Return the text of PDF or image `path` in Markdown, as Docling reads it with the model of `docling.model`:
    its pages `first` to `last`, every one by default, but the blank ones, shared among the pcs that serve the model,
    one for each `docling.concurrency` pages at most. Raises HostUnavailable when no pc serves the model now, and RuntimeError
    when it cannot read them: pages it lacks, more than `docling.max_pages`, of which a page failed, as its text
    would lack it, or without text.
    """
    settings = config.docling
    model = config.models[settings.model]
    if not isinstance(model, LocalModel):
        raise RuntimeError(f"docling.model {settings.model} is no local model.")
    config = leaving_out(config, model.name, out or {})  # not on the pcs out of it now, as the daemon says
    pages = pages_of(path)
    last = last or pages
    if pages and not 1 <= first <= last <= pages:
        raise RuntimeError(f"{path.name} has {pages} page(s): pages {first} to {last} are not all among them.")
    count = last - first + 1
    if not 0 < count <= settings.max_pages:
        span = f"{pages} pages" if (first, last) == (1, pages) else f"{count} pages to read"
        raise RuntimeError(f"{path.name} has {span}: Docling reads 1 to {settings.max_pages} (docling.max_pages).")
    blank = blank_pages(path, first, last)
    numbers = [number for number in range(first, last + 1) if number not in blank]
    if not numbers:
        raise RuntimeError(f"Docling found no text in {path.name}: its pages are blank.")
    servers = servers_of(config, model, -(-len(numbers) // settings.concurrency))
    share = -(-len(numbers) // len(servers))
    parts: list[tuple[Server, list[tuple[int, int]]]] = []
    for index, server in enumerate(servers):
        spans: list[tuple[int, int]] = []  # its pages in runs of pages next to each other, as Docling reads a range
        for number in numbers[index * share : (index + 1) * share]:
            if spans and spans[-1][1] == number - 1:
                spans[-1] = (spans[-1][0], number)
            else:
                spans.append((number, number))
        if spans:
            parts.append((server, spans))
    with ThreadPoolExecutor(len(parts)) as pool:
        texts = list(
            pool.map(lambda part: "\n\n".join(read_pages(config, path, part[0], *span) for span in part[1]), parts)
        )
    text = "\n\n".join(texts).strip()
    if not text:
        raise RuntimeError(f"Docling found no text in {path.name}.")
    return text


def read_pages(config: "Config", path: Path, server: Server, first: int, last: int) -> str:
    """Return pages `first` to `last` of PDF or image `path` in Markdown, as Docling reads them with `server`.
    Raises RuntimeError when it could not, or when a page failed, as the text would lack it.
    """
    from docling.datamodel.base_models import ConversionStatus, InputFormat, VlmStopReason
    from docling.datamodel.pipeline_options import VlmConvertOptions, VlmPipelineOptions
    from docling.datamodel.vlm_engine_options import ApiVlmEngineOptions, VlmEngineType
    from docling.document_converter import DocumentConverter, FormatOption, ImageFormatOption, PdfFormatOption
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
        InputFormat.PDF: PdfFormatOption(pipeline_cls=VlmPipeline, pipeline_options=options),
        InputFormat.IMAGE: ImageFormatOption(pipeline_cls=VlmPipeline, pipeline_options=options),
    }
    converter = DocumentConverter(format_options=format_options)
    result = converter.convert(str(path), page_range=(first, last), raises_on_error=False)
    why = "; ".join(error.error_message for error in result.errors[:3]) or result.status.value
    pages = f"pages {first} to {last} of {path.name}"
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
    return export(result.document)
