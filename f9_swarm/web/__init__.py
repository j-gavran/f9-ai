"""The web pages: the monitor of the hosts and runs, the swarm's front page and the website of a subforum's board."""

from pathlib import Path

WEB = Path(__file__).resolve().parent


def page(name: str, **values: str) -> str:
    """Return page `name` of the website, with the shared styles, top bar and crew editor, and `values` in place of
    their {{key}}.
    """
    html = (WEB / name).read_text().replace("{{style}}", (WEB / "site.css").read_text())
    html = html.replace("{{header}}", (WEB / "header.html").read_text())
    html = html.replace("{{crew}}", (WEB / "crew.js").read_text())
    for key, value in values.items():
        html = html.replace("{{" + key + "}}", value)
    return html
