"""The website's calls to the reviews, at /api/reviews."""

from typing import Any

from f9_ai.review.plan import defaults
from f9_ai.review.prompts import ROLES
from f9_ai.review.reviews import Reviews
from f9_ai.swarm.hub import NotFound, crew_options

LATEST = 30  # reviews of the page of them all


def review_api(
    reviews: Reviews,
    user: str,
    master: bool,
    method: str,
    parts: list[str],
    query: dict[str, str],
    data: dict[str, Any],
) -> Any:
    """Answer `user` at /api/reviews/`parts`: the merge requests of the code base's projects, the reviews of them, what
    a new one may have, and the projects reviewed by themselves.
    """
    action = "/".join(parts)
    if method == "GET":
        if action == "":
            return {"projects": reviews.listing(), "latest": reviews.store.latest(LATEST), "account": account(reviews)}
        if action == "requests":
            page = int(query.get("page") or 1)
            return reviews.requests(query.get("project", ""), query.get("state", ""), query.get("text", ""), page)
        if action == "request":  # one, with every review of it
            project, iid = query.get("project", ""), int(query.get("iid") or 0)
            request = reviews.store.request(project, iid)
            if request is None:
                raise NotFound(f"No merge request !{iid} of {project} in the list: refresh it.")
            return {"request": request, "reviews": reviews.store.latest(LATEST, project, iid)}
        if action == "options":
            return options(reviews, user)
        if len(parts) == 1:
            return reviews.shown(parts[0])
        if len(parts) == 3 and parts[1] == "log" and parts[2].isdecimal():
            return reviews.log(parts[0], int(parts[2]), int(query.get("start") or 0))
    if method == "POST":
        project = str(data.get("project") or "")
        if action == "":
            return reviews.start(user, project, int(data.get("iid") or 0), data.get("plan") or {})
        if action == "refresh":
            return {"refreshing": reviews.refresh(user, project)}
        if action == "rule":
            return {"projects": reviews.set_rule(user, master, project, data)}
        if action == "guidance":
            return reviews.guide(user, project, str(data.get("text") or ""))
        if len(parts) == 2 and parts[1] == "stop":
            return reviews.stop(user, master, parts[0])
        if len(parts) == 2 and parts[1] == "post":
            return reviews.post(user, master, parts[0])
    raise NotFound(f"No {method} /api/reviews/{action}.")


def account(reviews: Reviews) -> str:
    """Return the name of the service account that posts, "" without one."""
    found = reviews.account.state()
    return str(found["username"]) if found is not None else ""


def options(reviews: Reviews, user: str) -> dict[str, Any]:
    """Return what the form of a new review offers `user`."""
    return {
        **crew_options(reviews.config, reviews.pool.supply()), "defaults": defaults(reviews.config),
        "roles": [
            {"name": name, "title": role.title, "about": role.about, "group": role.group}
            for name, role in ROLES.items()
        ],
        "claude": reviews.pledges_claude(user),
        "account": account(reviews), "poll_minutes": reviews.settings.poll_minutes,
        "pc_share": reviews.settings.pc_share,
    }  # fmt: skip
