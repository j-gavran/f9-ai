"""The web pages: the swarm's front page and the website of a subforum's board."""

from pathlib import Path

WEB = Path(__file__).resolve().parent


def page(name: str, **values: str) -> str:
    """Return page `name` of the website, with the shared styles, top bar and scripts, the crew editor, the
    sortable tables, the pages of long lists, the sorts of the threads, the math, the Timeline tab, the reviews, and
    `values` in place of their {{key}}.
    """
    style = (WEB / "site.css").read_text()
    html = (WEB / name).read_text().replace("{{style}}", style)
    html = html.replace("{{header}}", (WEB / "header.html").read_text())
    scripts = "".join(
        (WEB / name).read_text()
        for name in ("math.js", "crew.js", "tables.js", "pages.js", "sorts.js", "timeline.js", "reviews.js")
    )
    html = html.replace("{{scripts}}", scripts)
    for key, value in values.items():
        html = html.replace("{{" + key + "}}", value)
    return html
