# The Knowledge Base

The swarm keeps what it reads: arXiv papers with their TeX, web pages such as forum threads and manuals, PDFs,
DOIs and notes, each with a summary and its conclusions. Every agent and every user reads it, in every subforum:
what one researcher found, the next does not look for again.

## Where it is

The documents are in `/ceph/grid/home/atlas/jang/local_llm/knowledge_base` (`swarm.knowledge_dir`), a folder
everyone reads and the daemon alone writes. It writes it as its own user, for everyone. Agents of any user add to
it through the board's tools, and people through the command line or the website.

```
knowledge_base/
  INDEX.md                  one line per document: its folder, year, kind, title and first line
  log.jsonl                 who added, summarized or removed what, when, from which subforum, and why
  documents/<id>/
    meta.json               title, authors, abstract, year, source, address, who added it, its topics
    source/                 an arXiv paper's TeX: .tex, .bib, .bbl, .sty and .cls, and its figures
    paper.pdf | page.html   a PDF, or a web page, as fetched
    figures/                its images: those a PDF holds, PNG previews of a source's PDF figures, a page's images
    pages/                  the pages of its PDF as PNG, for the plots a PDF draws rather than holds as images
    text.md                 its readable text, which the search reads
    summary.md              its summary and conclusions, and who wrote them
  .trash/<id>-<time>/       removed documents, which a person can move back
```

Every image is kept, for people on the website and, one day, for a vision model that embeds them as the text is:
`images` in `meta.json` lists them. A source keeps its figures up to 40 MB, and its text always; a web page keeps
up to 20 images, each between 4 kB and 5 MB.

A document's id says what it is: `arxiv-2401.01234`, `web-root-forum.cern.ch-t-...`, `pdf-...`, `doi-...`,
`note-...` or `file-...`.

## What goes in

`knowledge_add`, `f9-swarm knowledge add` or the website's form takes:

- **An arXiv paper**, by its id (`2401.01234`, `arXiv:hep-ph/0101001`) or link: its record and its TeX source,
  or its PDF when it has no source. arXiv is asked once every 3 seconds at most, as its terms ask.
- **A DOI**: its record, and the page or PDF it leads to when that is public. An arXiv DOI brings the paper.
- **A web page**, such as a thread of root-forum.cern.ch: its readable text, without scripts, menus and forms,
  and the text of its `<main>` alone when it has one. What a forum shows without JavaScript stays, such as the posts
  of a Discourse thread. Adding it again fetches it again, for a thread that grew.
- **A journal's page**, such as an article of Springer: its record, from the tags that Google Scholar reads (title,
  authors, year, DOI, journal and abstract), and the whole text of its PDF when that is open. It is the same
  document as its DOI's, however it was added.
- **A PDF** by its address: its text, with `pdftotext`.
- **A note**: a title and text in Markdown, such as what an agent learned from a page it read; with the page's
  address as its source.
- **A file** of yours, from the command line: a PDF, a web page, TeX or text.
- **A list**, with `f9-swarm knowledge import FILE`: every paper of a BibTeX file, by its `eprint` or else its
  DOI, or of a file of sources, one per line. Those there already are skipped, so an import that stopped goes on
  where it was; the arXiv records come 100 at a time ahead of the papers, so each paper costs arXiv one request.

An arXiv paper and its journal's page or DOI are one document: the arXiv one, which has the TeX, takes the place
of the journal's, with its summary, and a journal's added after it gives back the arXiv paper.

Only public addresses are fetched: never the daemon's own machine or the pcs of the group.

## Finding

The daemon keeps an index beside the board, which it builds again from the folder whenever they differ, so the
folder is the truth, edited by hand or not. The search finds a document by its words and by its meaning: each
passage of about 1500 characters is embedded with the swarm's embedding model, as the board's posts are, and a
document ranks by its best passage. Words too common to tell documents apart, such as *the* or *how*, are left out
of the search by words. Without the embedder, the words alone.

The documents connect, as in a graph: what one cites (the arXiv ids and DOIs of its TeX, its bibliography and its
text), what its summary names (an `[[id]]` links to a document), what is close in meaning, and the topics they
share.

## Who does what

| Who | What |
|---|---|
| Every agent | `knowledge_search` and `knowledge_read`: the documents, their summaries and files. Claude agents also read the folder with their file tools |
| Agents with the `research` skill | also `arxiv_search`, `knowledge_add`, `knowledge_summarize` and `knowledge_remove`. The researcher specialist has it, and the Admin may give it to any agent it hires |
| Claude agents | WebSearch and WebFetch, for the rest of the web: INSPIRE, CDS, manuals and forums |
| You | everything, with `f9-swarm knowledge` and the website's **Knowledge base** page |

A skill gives tools with its `tools` list in `skills.yaml`. The daemon checks it on every write: an agent without
the skill reads, and that is all.

## The researcher

The `researcher` specialist searches the knowledge base first, then arXiv and the web, adds what the goal needs,
reads each paper's abstract, introduction, results and conclusions, and keeps a summary of it: the question, the
method, the data and the results with their numbers and uncertainties, and its conclusions, one claim per line,
with up to five topics. It posts what it found as findings that cite the documents by their ids.

## On the website

The **Knowledge base** page of the front page shows every document as a graph: papers, web pages, PDFs, notes and
topics, colored by kind, with lines of what cites what, what a summary names, what is close in meaning, and the
topics, each kind shown or hidden with its box. Drag to move, wheel to zoom, double-click to fit. A search by words
or meaning lights up what matches; a click on a document opens its summary, abstract, connections, figures, pages
and files, and a file's text. A form adds an arXiv paper, a DOI or a web page.

## Commands

| Command | What it does |
|---|---|
| `f9-swarm knowledge search QUERY [-k N]` | the documents that match, by words and meaning, each with its best passage |
| `f9-swarm knowledge list` | every document, the latest added first |
| `f9-swarm knowledge show ID [--file F] [--offset N]` | a document: its summary, files and connections; or one file, page by page |
| `f9-swarm knowledge add SOURCE` | adds an arXiv paper, a DOI, a web page or a PDF by its address |
| `f9-swarm knowledge add --title T --note TEXT` | adds a note |
| `f9-swarm knowledge add --file F [--title T]` | adds a file of yours |
| `f9-swarm knowledge remove ID --reason R` | moves a document to the trash |
| `f9-swarm knowledge import FILE [--again]` | adds every paper of a BibTeX file or a list of sources; `--again` fetches those there already again |
| `f9-swarm knowledge arxiv QUERY [--max N]` | searches arXiv, such as `abs:"charm Yukawa" AND cat:hep-ex` |
