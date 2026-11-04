# Documentation Guide

## Style

Code is documented with [numpy-style docstrings](https://numpydoc.readthedocs.io/en/latest/format.html).
The API pages are generated from them by [mkdocstrings](https://mkdocstrings.github.io/python/).

Pages are short, plain sentences for a first-time reader: what something does, why it is needed and how
to use it. When the command line or the behaviour other assistants rely on changes, update
`instructions/f9_swarm.md` too; the [For AI Assistants](../start/assistants.md) page includes it as it is.

## Zensical

The site is built with [Zensical](https://zensical.org/), the static site generator by the creators of
Material for MkDocs. The pages are Markdown files in `docs/`, configured with `zensical.toml` at the
root of the checkout.

## Building

```bash
uv sync --group docs
uv run zensical build
```

builds the site into `public/`, and

```bash
uv run zensical serve -a localhost:8000
```

serves it locally while you edit. The site is not published anywhere: the documentation lives in
`docs/`, and GitLab renders its pages too.

!!! note "Zensical cache"
    You may need to clear Zensical's cache in `.cache` to see your changes. If you see stale content,
    delete `.cache` and build again.
