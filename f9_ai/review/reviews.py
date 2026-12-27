"""Reviews of the merge requests of the code base's projects on CERN's GitLab, by agents that run the code.

The daemon keeps a list of the merge requests of every project of the code base on GitLab, open, merged and closed,
brought up to date once a day and when a user asks. A user picks one, the agents that review it and their limits. A
runner then makes a copy of the repository for each agent, at the merge request's last commit, and the pool places
the agents as it places those that users hire, on the pledges, in the fair share of the user. One agent's report is
the review; of several, a lead checks the reports and writes one review. When their user wants it, the agents and their
lead talk in a subforum of the review as they work: the lead gives each its role, and they check each other. The service
account of F9 AI posts the review on the merge request, and the copies are deleted.

A user may also have the new merge requests of a project reviewed by themselves, with settings they keep: the daemon
asks GitLab for new ones every few minutes.

A review goes through waiting, preparing, reviewing, merging (with a lead) and posting, to done, failed or stopped.
Every step is kept, so one that a restart of the daemon cut goes on after it, with the reports that came already.
"""

import json
import secrets
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from f9_ai.config import Config
from f9_ai.gitlab import REQUEST_DETAILS, REQUESTS_PAGE, GitLabError
from f9_ai.log import logger
from f9_ai.review.copies import ACTION
from f9_ai.review.forum import Forums, names_of
from f9_ai.review.lines import left_of, parts_of, place_of, shown
from f9_ai.review.plan import (
    AGENT,
    FOCUS_CHARS,
    GUIDANCE_CHARS,
    LEAD,
    Plan,
    counted,
    covered,
    listed,
    part_of,
    plan_of,
)
from f9_ai.review.prompts import (
    again,
    comment,
    joined,
    lead_task,
    leading,
    pc_part,
    review_task,
    safe,
    tidy,
    together,
)
from f9_ai.review.service_account import ServiceAccount
from f9_ai.review.store import OPEN, STATES, ReviewStore
from f9_ai.review.watch import DRAFT_CHARS
from f9_ai.swarm.board import Board, BoardError
from f9_ai.swarm.codebase import GIT_SECONDS, CodeBase, folder_of
from f9_ai.swarm.copies import copies_of, discard
from f9_ai.swarm.hub import NotFound
from f9_ai.swarm.pool import Pool
from f9_ai.swarm.powers import Forbidden
from f9_ai.swarm.subagents import LASTING, Subagent, Subagents

KIND = "review"  # the kind of the board's events that keep who set up, posted and stopped what
OPEN_AGENT = ("waiting", "running")  # the states of an agent that is not over
CLIENT = "Reviews"  # what started the agents, in the books
FULL, READ = "full", "read"  # the modes of the agents: with the shell that changes their copy, or reading
USABLE = ("done", "stopped", "full", "max_turns")  # how the run of an agent ended whose report counts
TRIES = 3  # times a review starts, when restarts of the daemon cut it
LEADS = 5  # times that another lead takes the place of one that ended early, while the others work
DIFF_WAIT = 20.0  # seconds between two looks at a new merge request whose diff GitLab still prepares
DIFF_SECONDS = 900.0  # from the start of a review to the end of its wait for that diff
MAX_THREADS = 30  # comments of a review on lines of the change: the rest go in the comment under them
CLEAN_SECONDS = 20.0  # from the stop of the agents to the end of their copies: their processes end meanwhile
LOOK_SECONDS = 30.0  # between two looks for lists of merge requests to bring up to date
SWEEP_SECONDS = 3600.0  # between two looks for copies of reviews that are over, such as after a restart of the daemon
EVENT_SECONDS = 30 * 24 * 3600.0  # what an agent did is kept this long
STEPS = 8  # events of an agent at work on the page of its review, each with no more than STEP_CHARS of a text
STEP_CHARS = 700
KINDS = ("user", "assistant", "tool", "harness")  # of the events of a transcript, see run_events and with_lines
RETRY_SECONDS = 1800.0  # after which a list that did not come, such as while no runner ran, is asked for again


def moment(when: float) -> str:
    """Return the time `when` as GitLab takes it."""
    return datetime.fromtimestamp(when, UTC).isoformat()


def titles_of(found: dict[str, Any]) -> dict[int, str]:
    """Return the title of each agent of review `found`, by its position: its name in the forum, with its role."""
    if len(found["agents"]) == 1:
        return {found["agents"][0]["position"]: "Agent"}
    titles, names = {}, names_of(found)
    for agent in found["agents"]:
        name = names[agent["position"]].replace("-", " ").capitalize()
        titles[agent["position"]] = f"{name}: {agent['part']}" if agent["part"] else name
    return titles


def lead_of(found: dict[str, Any]) -> dict[str, Any] | None:
    """Return the lead of review `found`, None when one agent alone reviews."""
    for agent in found["agents"]:
        if agent["role"] == LEAD:
            return dict(agent)
    return None


def holders(found: dict[str, Any], but: int = -1) -> dict[str, list[str]]:
    """Return who has each file of the change of review `found` that somebody has, but the agent at position `but`: not
    who ended without a report.
    """
    names, held = names_of(found), dict[str, list[str]]()
    for agent in found["agents"]:
        if agent["position"] != but and (agent["status"] in OPEN_AGENT or agent["report"]):
            for file in agent["files"]:
                held.setdefault(file, []).append(names[agent["position"]])
    return held


def joining(found: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the agents of review `found` that join those at work and do not run yet: started by one of them, or a lead
    in place of one that ended early. The lead of agents that do not talk starts after them.
    """
    talks = found["plan"].get("discuss")
    return [agent for agent in found["agents"] if agent["status"] == "waiting" and (talks or agent["role"] != LEAD)]


def shorter(event: dict[str, Any]) -> dict[str, Any]:
    """Return `event` of a transcript with its texts cut, for the page of a review: its log has them whole."""
    found = {**event, "calls": [{**call, "arguments": ""} for call in event.get("calls") or []]}
    for key in ("text", "reasoning", "output"):
        if len(str(event.get(key) or "")) > STEP_CHARS:
            found[key] = f"{event[key][:STEP_CHARS]} ..."
    return found


def stats_of(live: Subagent) -> dict[str, float]:
    """Return what `live`, an agent of a review, used so far: its speeds and handoff notes come with its report."""
    prompt, cached, completion, _, turns, _ = live.used
    ended = live.ended or time.time()
    return {
        "prompt": prompt, "cached": cached, "cache_told": live.cache_told, "completion": completion, "turns": turns, "tools": sum(live.tools.values()),
        "seconds": round(live.spent + (ended - live.started if live.started else 0)),
        **{key: live.result.get(key) or 0 for key in ("compactions", "read_s", "write_s")},
    }  # fmt: skip


def spent_of(agent: dict[str, Any], live: Subagent) -> dict[str, Any]:
    """Return the `usd` and `stats` of `agent` of a review, which `live` runs: those of a lead with what the leads
    before it used, which ended early.
    """
    usd, stats, before = live.used[3], stats_of(live), agent["stats"]
    if agent["role"] == LEAD and before:
        usd += agent["usd"]
        stats = {key: value if key == "cache_told" else before[key] + value for key, value in stats.items()}
    return {"usd": usd, "stats": stats}


class Reviews:
    """The reviews on the daemon: the lists of merge requests, the reviews that run, and the automatic ones."""

    def __init__(
        self, config: Config, directory: Path, code: CodeBase, pool: Pool, board: Board, subagents: Subagents,
        forums: Forums,
    ) -> None:  # fmt: skip
        self.config = config
        self.settings = config.review
        self.code = code
        self.pool = pool
        self.board = board
        self.subagents = subagents
        self.forums = forums
        self.store = ReviewStore(directory / "reviews.db")
        self.account = ServiceAccount(config.gitlab, directory / "gitlab-service.json")
        self.clean_seconds = CLEAN_SECONDS  # which tests shorten
        self._lock = threading.Lock()
        self._busy: set[str] = set()  # the reviews that a thread prepares or posts now
        self._crew = threading.RLock()  # held as the agents of a review change: by its lead, or as they end
        self._leads = Counter[str]()  # by review, how often another lead took the place of one that ended early
        self._refreshing: set[str] = set()  # the projects whose list is brought up to date now
        self._polling = False
        self._looked = 0.0
        self._swept = 0.0

    # The projects and their merge requests.

    def projects(self) -> dict[str, dict[str, Any]]:
        """Return the projects of the code base on GitLab, by their path, such as atlas/athena: each with the entry
        of the code base whose clone its reviews start from, the one of the repository before those of its branches.
        """
        host = urlsplit(self.config.gitlab.url).netloc
        found: dict[str, dict[str, Any]] = {}
        for repo in sorted(self.code.listing(), key=lambda repo: ("@" in repo["name"], repo["name"])):
            if f"@{host}" in repo["remote"]:  # as the runners clone everything of CERN's GitLab: over ssh
                found.setdefault(repo["name"].partition("@")[0], repo)
        return found

    def listing(self) -> list[dict[str, Any]]:
        """Return the projects for the website: how many merge requests each has, when its list is from, its
        instructions, and its automatic reviews, if any.
        """
        counts = self.store.counts()
        rules = {rule["project"]: rule for rule in self.store.rules()}
        listed = []
        for project in self.projects():
            kept = self.store.project(project)
            listed.append({
                "project": project, "url": f"{self.config.gitlab.url}/{project}", "counts": counts.get(project, {}),
                "checked": kept["checked"], "error": kept["error"], "guidance": kept["guidance"],
                "refreshing": project in self._refreshing, "rule": rules.get(project),
            })  # fmt: skip
        return listed

    def requests(self, project: str, state: str, text: str, page: int) -> dict[str, Any]:
        """Return page `page` of the merge requests of `project`, or of every one, in `state`, or in any, that match
        `text`, each with its latest review.
        """
        if state and state not in STATES:
            raise BoardError(f"A merge request is {', '.join(STATES)}, not {state}.")
        projects = list(self.projects())
        if project:
            projects = [self._project(project)]
        rows, count = self.store.requests(projects, state, text, page)
        latest = self.store.latest_of(rows)
        for row in rows:
            row["review"] = latest.get((row["project"], row["iid"]))
        return {"requests": rows, "count": count, "page": page}

    def _project(self, project: str) -> str:
        if project not in self.projects():
            raise NotFound(f"The code base has no project {project or '(none given)'} on GitLab.")
        return project

    def ask(self, users: Iterable[str], name: str, arguments: dict[str, Any]) -> Any:
        """Return what GitLab says to `name` with `arguments`: read by the service account, else by the first of
        `users` with a runner that has their GitLab token.
        """
        why = ""
        reader = self.account.reader()
        if reader is not None:
            try:
                return json.loads(reader.call(name, arguments))
            except GitLabError as e:  # it may not see the project
                why = f"The service account: {e}"
        for user in dict.fromkeys(users):
            if not user or not self.pool.serves(user, "gitlab"):
                continue
            status, output = self.pool.through_tool(user, "gitlab", name, arguments, 2 * self.config.gitlab.timeout)
            if status == "done":
                return json.loads(output)
            why = f"{user}: {output}"
        raise BoardError(
            why
            or "Nobody reads this project on GitLab now: a master adds a service account, or you add your GitLab token "
            "with `f9-ai login` and start your runner."
        )

    def readers(self, project: str, user: str = "") -> list[str]:
        """Return the users whose token may read `project` for everyone, `user` first, who asks: those who added its
        repository to the code base and updated it last.
        """
        repo = self.projects()[project]
        return [user, str(repo["added_by"]), str(repo["updated_by"])]

    def refresh(self, user: str, project: str = "") -> list[str]:
        """Bring the list of `project`, or of every one, up to date for `user`, in the background; return which."""
        return self._refresh_all(user, [self._project(project)] if project else list(self.projects()))

    def _refresh_all(self, user: str, wanted: list[str]) -> list[str]:
        """Bring the lists of `wanted` up to date, one after the other in a thread, but those that are already."""
        with self._lock:
            wanted = [name for name in wanted if name not in self._refreshing]
            self._refreshing.update(wanted)
        if wanted:
            threading.Thread(target=self._refresh, args=(user, wanted), daemon=True, name="merge-requests").start()
        return wanted

    def _refresh(self, user: str, projects: list[str]) -> None:
        for project in projects:
            started, error = time.time(), ""
            try:
                since = self.store.project(project)["synced"]
                self._fetch(user, project, {"updated_after": moment(since)} if since else {})
            except (BoardError, NotFound, KeyError, ValueError) as e:
                error = str(e)
                logger.info(f"The merge requests of {project} did not come: {error[:300]}")
            self.store.refreshed(project, started, error)
            with self._lock:
                self._refreshing.discard(project)

    def _fetch(self, user: str, project: str, which: dict[str, Any]) -> list[dict[str, Any]]:
        """Keep the merge requests of `project` that `which` names, page by page, and return them."""
        found: list[dict[str, Any]] = []
        page: int | None = 1
        while page:
            answer = self.ask(self.readers(project, user), REQUESTS_PAGE, {"project": project, "page": page, **which})
            self.store.keep(project, answer["items"])
            found += answer["items"]
            page = answer["next"]
        return found

    def guide(self, user: str, project: str, text: str) -> dict[str, Any]:
        """Keep `text`, the instructions of `user` for every review of `project`."""
        text = text.strip()
        if len(text) > GUIDANCE_CHARS:
            raise BoardError(f"The instructions for a project are at most {GUIDANCE_CHARS} characters.")
        self.store.guide(self._project(project), text)
        self.board.log(KIND, user, project, f"{user} changed what every review of {project} is told")
        return self.store.project(project)

    # A review.

    def pledges_claude(self, user: str) -> bool:
        """Return whether `user` pledges some of their Claude subscription: a review of theirs may run on Claude."""
        return float(self.board.pledge_of(user)["quota_pct"]) > 0

    def check(self, user: str, data: Any) -> Plan:
        """Return the settings `data` of a review of `user`, checked, each of its models one that agents run on."""
        plan = plan_of(data, self.config, self.pledges_claude(user))
        supply = self.pool.supply()
        for model in plan.models():
            why = self.subagents.unusable(model, supply)
            if why in LASTING:
                raise BoardError(f"No agent runs on {model}: {why}. Pick another model.")
        for model, count in plan.at_once().items():
            most = supply.get(model, {}).get("agents", count)
            if count > most:
                lead = ", its lead too" if plan.discuss and plan.lead and plan.lead["model"] == model else ""
                hire = ", with those for hire" if model in [agent["model"] for agent in plan.extra] else ""
                raise BoardError(
                    f"F9 AI runs at most {most} agents at once on {model}, and this review has {count}{lead}{hire}."
                )
        return plan

    def start(self, user: str, project: str, iid: int, data: Any, auto: bool = False) -> dict[str, Any]:
        """Review merge request `iid` of `project` for `user` with the settings `data`; return the review."""
        plan = self.check(user, data)
        request = self.store.request(self._project(project), iid)
        if request is None:
            raise NotFound(f"No merge request !{iid} of {project} in the list: refresh it.")
        review = {
            "id": secrets.token_hex(5), "project": project, "iid": iid, "title": request["title"],
            "url": request["url"], "user": user, "auto": int(auto), "status": "waiting",
            "plan": json.dumps(asdict(plan)), "created": time.time(),
        }  # fmt: skip
        agents = [{"role": AGENT, **agent} for agent in plan.agents]
        if plan.lead is not None:
            agents.append({"role": LEAD, "focus": "", **plan.lead})
        self.store.add(review, agents)
        logger.info(f"Review {review['id']} of !{iid} of {project} for {user}, by {len(agents)} agent(s)")
        return self.shown(review["id"])

    def shown(self, review: str) -> dict[str, Any]:
        """Return review `review` for the website, with its agents and texts."""
        found = self.store.review(review)
        if found is None:
            raise NotFound(f"No review {review}.")
        found.pop("change")
        found["usd"] = sum(agent["usd"] for agent in found["agents"])
        talks = found["forum"] and found["status"] == "reviewing"
        found["hire"] = counted(Plan(**found["plan"]).left(found["agents"])) if talks else ""
        titles = titles_of(found)
        found["agents"].sort(key=lambda agent: agent["role"] == LEAD)  # last, after those it started
        for agent in found["agents"]:
            agent["title"] = titles[agent["position"]]
            live = self.subagents.agents.get(agent["agent"])
            agent["events"] = self.store.count_events(agent["agent"])
            if agent["status"] == "running" and live is not None:
                agent.update(status=live.status, runner=live.runner, **spent_of(agent, live))
                agent["now"] = live.now
                agent["steps"] = [shorter(event) for event in self.store.events(live.id, agent["events"] - STEPS)]
        return found

    def log(self, review: str, position: int, start: int) -> dict[str, Any]:
        """Return what the agent at `position` of review `review` did, from event `start` on, for the website."""
        found = self.shown(review)
        for agent in found["agents"]:
            if agent["position"] == position:
                break
        else:
            raise NotFound(f"Review {review} has no agent {position}.")
        return {
            "review": {key: found[key] for key in ("id", "project", "iid", "title", "status")},
            "agent": {key: value for key, value in agent.items() if key not in ("report", "steps")},
            "events": self.store.events(agent["agent"], start),
        }  # fmt: skip

    def hear(self, agent: Subagent, data: dict[str, Any]) -> None:
        """Take what `agent`, of a review, tells: the events of its transcript from a position on, and what it does
        now.
        """
        start, events, now = data.get("from"), data.get("events"), data.get("now")
        if not isinstance(start, int) or start < 0 or not isinstance(events, list) or not isinstance(now, dict):
            raise BoardError("An agent tells its events, from which on, and what it does now.")
        if not all(isinstance(event, dict) and event.get("kind") in KINDS for event in events):
            raise BoardError(f"An event is one of {', '.join(KINDS)}.")
        if events:
            self.store.hear(agent.id, start, events)
        since, count = now.get("since"), now.get("compactions")
        count = count if isinstance(count, int) else 0
        if count > agent.now.get("compactions", 0):
            self.forums.compacted(agent.forum, agent.actor)
        agent.now = {
            "line": str(now.get("line") or "")[:STEP_CHARS], "draft": str(now.get("draft") or "")[-DRAFT_CHARS:],
            "since": float(since) if isinstance(since, int | float) else time.time(), "compactions": count,
        }  # fmt: skip

    def _own(self, user: str, master: bool, review: str) -> dict[str, Any]:
        """Return review `review`, which `user` steers: theirs, or anyone's for a master."""
        found = self.store.review(review)
        if found is None:
            raise NotFound(f"No review {review}.")
        if found["user"] != user and not master:
            raise Forbidden(f"{found['user']} asked for this review: they steer it, or a master does.")
        return found

    def stop(self, user: str, master: bool, review: str) -> dict[str, Any]:
        """Stop review `review` for `user`, with its agents."""
        found = self._own(user, master, review)
        over = found["status"] not in OPEN or found["status"] == "posting"
        if over or not self._end(found, "stopped", f"{user} stopped it."):
            raise BoardError("This review is over.")
        return self.shown(review)

    def kill(self, user: str, master: bool, review: str, position: int) -> dict[str, Any]:
        """Stop the agent at `position` of review `review` for `user`, at once and without a report. The others go on,
        and nobody takes its place, not even that of the lead: the review is then the reports of the others.
        """
        with self._crew:
            found = self._own(user, master, review)
            if found["status"] not in ("reviewing", "merging"):
                raise BoardError("No agent of this review works now.")
            if not 0 <= position < len(found["agents"]):
                raise NotFound(f"This review has no agent {position}.")
            agent = found["agents"][position]
            live = self.subagents.agents.get(agent["agent"]) if agent["status"] == "running" else None
            if agent["status"] not in OPEN_AGENT or (live is not None and live.status not in OPEN_AGENT):
                raise BoardError(f"{titles_of(found)[position]} has ended already.")
            why = f"{user} killed it."
            if agent["role"] == LEAD:
                why += " No other lead takes its place."
            self._cut(found, agent, live, "killed", why)
        return self.shown(review)

    def _cut(self, found: dict[str, Any], agent: dict[str, Any], live: Subagent | None, status: str, why: str) -> None:
        """Stop `agent` of review `found` at once, as `status` for `why`; `live` is its run, None before it has one."""
        if live is not None:
            self.subagents.stop(found["user"], live.id)
            self._take(found, agent, status, "", why, live)
        else:  # its copy is not made yet
            self.store.change_agent(found["id"], agent["position"], status=status, why=why, ended=time.time())
            self.forums.leave(found["forum"], names_of(found)[agent["position"]], "", "", why)

    # What the lead of a review whose agents talk does with them.

    def _review_of(self, agent: Subagent) -> dict[str, Any]:
        """Return the review that `agent` works on."""
        for review in self.store.open_reviews():
            found = self.store.review(review)
            if found is not None and found["forum"] == agent.forum and found["status"] in ("reviewing", "merging"):
                return found
        raise BoardError("This review is over.")

    def free(self, by: Subagent) -> list[str]:
        """Return the files of the change of the review of `by` that no agent has."""
        found = self._review_of(by)
        held = holders(found)
        return [file for file in found["change"].get("files") or [] if file not in held]

    def say(self, by: Subagent, data: dict[str, Any]) -> dict[str, Any]:
        """Post `data` for `by` in the subforum of its review: see `Forums.post`."""
        return self.forums.post(by, data, holders(self._review_of(by)))

    def hire(self, by: Subagent, data: dict[str, Any]) -> dict[str, Any]:
        """Start another agent for `by`, an agent of a review, in the role and on the task that `data` gives: one of
        those that its user put up for hire, or one in place of one that ended without a report. Return its name on
        their forum. Its copy is made at the next round.
        """
        part, task, model = part_of(data), str(data.get("task") or "").strip(), str(data.get("model") or "").strip()
        if not task or len(task) > FOCUS_CHARS:
            raise BoardError(f"Say what it does, in at most {FOCUS_CHARS} characters.")
        with self._crew:
            found = self._review_of(by)
            plan = Plan(**found["plan"])
            if self.forums.closes(by.forum):
                raise BoardError("The time of this review runs out: no agent starts any more.")
            left = plan.left(found["agents"])
            chosen = next((agent for agent in left if model in ("", agent["model"])), None)
            if chosen is None:
                which = f"You may start {counted(left)}, not {model}" if left else "No agent is left to start"
                raise BoardError(
                    f"{which}: {found['user']} chose the agents of this review. Have one whose report is in go on with "
                    "wake_agent, or do it yourself."
                )
            self._check_room(found, chosen["model"], by)
            self._check_new(found, part)
            files = covered(data.get("files"), found["change"].get("files") or [])
            position = self.store.add_agent(found["id"], {"role": AGENT, "focus": task, **chosen})
            self.store.change_agent(found["id"], position, part=part, files=files)
            found = self.store.review(found["id"]) or found
            name = names_of(found)[position]
            self.forums.enter(by.forum, name, found["agents"][position])
            self.forums.tell(by.forum, by.actor, f"{name} joins, on {chosen['model']}: {part}", task)
            # The others may have reported all: with a new one, the lead has somebody to wait for again.
            self.store.change_review(found["id"], was="merging", status="reviewing")
        return {"name": name}

    def assign(self, lead: Subagent, name: str, data: dict[str, Any]) -> dict[str, Any]:
        """Give agent `name` of the review of `lead` the role, the task and the files that `data` has, and the `partner`
        with whom it is to `settle` a question, which all of them read. Return which agents have no role yet and which
        files of the change are nobody's.
        """
        part, task = part_of(data), str(data.get("task") or "").strip()
        if not task or len(task) > FOCUS_CHARS:
            raise BoardError(f"Say what it finds out, in at most {FOCUS_CHARS} characters.")
        partner, settle = (str(data.get(key) or "").strip() for key in ("partner", "settle"))
        if bool(partner) != bool(settle) or partner == name or len(settle) > FOCUS_CHARS:
            raise BoardError(f"Name another agent as partner, and what {name} settles with it.")
        with self._crew:
            found = self._review_of(lead)
            agent = self._named(found, name)
            if partner:
                self._named(found, partner)
            if agent["status"] not in OPEN_AGENT:
                raise BoardError(f"{name} has ended: have it go on with wake_agent, or ask another.")
            self._check_new(found, part)
            files = covered(data.get("files"), found["change"].get("files") or [])
            if not files and found["change"].get("files"):
                raise BoardError(f"Name the files of the change that {name} looks at, or their folders.")
            self._give(found, agent, part, files)
            live = self.subagents.agents.get(agent["agent"])
            if live is not None and partner:
                live.partner = (partner, settle)
            where = f"\n\nIts files: {listed(files)}" if files else ""
            where += f"\n\nIt settles with @{partner}: {settle}" if partner else ""
            self.forums.tell(lead.forum, lead.actor, f"@{name}: {part}", f"{task}{where}")
            now = self._review_of(lead)
        names, left = names_of(now), []
        for other in now["agents"]:
            if other["role"] != LEAD and other["status"] in OPEN_AGENT and not other["part"]:
                left.append(names[other["position"]])
        return {"left": left, "free": listed(self.free(lead))}

    def claim(self, by: Subagent, data: dict[str, Any]) -> dict[str, Any]:
        """Give `by`, an agent of a review, the part of the change that it names in `data`, in a few words and with its
        files, and return which are its own, who has the others, and which nobody has. Each file is one agent's: who
        names only what others have is refused, while there are files that nobody has. One whose lead is about to give
        it a role is told to wait for that, and one that names its own role or files hears that it has them.
        """
        part = part_of(data)
        if by.leads:
            raise BoardError("You lead this review: give the others their roles, with assign.")
        if self.forums.role_comes(by):
            return {"wait": True}
        with self._crew:
            found = self._review_of(by)
            files, names = found["change"].get("files") or [], names_of(found)
            [agent] = [agent for agent in found["agents"] if names[agent["position"]] == by.actor]
            held = holders(found, but=agent["position"])
            wanted = covered(data.get("files"), files)
            free = [file for file in files if file not in held and file not in agent["files"]]
            if files and not wanted:
                raise BoardError(f"Name the files of the change that it is about. Nobody has {listed(free) or 'none'}.")
            mine = [file for file in wanted if file not in held]
            has = part.lower() in agent["part"].lower().split("; ")
            if set(mine) <= set(agent["files"]) and (has or mine):
                return {"yours": agent["part"], "free": listed(free)}
            taken = "; ".join(f"{file}: {', '.join(held[file])}" for file in wanted if file in held)[:FOCUS_CHARS]
            if taken and not mine and free:
                raise BoardError(f"Others have that ({taken}). Claim what nobody has: {listed(free)}.")
            self._give(found, agent, part, mine or wanted)
            self.forums.tell(by.forum, by.actor, f"{by.actor} takes on: {part}", listed(mine or wanted))
        return {"files": listed(mine), "taken": taken, "free": listed([file for file in free if file not in mine])}

    def _give(self, found: dict[str, Any], agent: dict[str, Any], part: str, files: list[str]) -> None:
        """Keep that `agent` of review `found` has the role `part`, after those it had, and `files` of the change."""
        parts = agent["part"]
        if part.lower() not in parts.lower().split("; "):
            parts = f"{parts}; {part}" if parts else part
        every = list(dict.fromkeys([*agent["files"], *files]))
        self.store.change_agent(found["id"], agent["position"], part=parts, files=every)
        live = self.subagents.agents.get(agent["agent"])
        if live is not None:
            live.part = parts

    @staticmethod
    def _check_new(found: dict[str, Any], part: str) -> None:
        """Raise BoardError when an agent of review `found` that works or has reported has the role `part`."""
        names = names_of(found)
        for agent in found["agents"]:
            if agent["status"] not in OPEN_AGENT and not agent["report"]:
                continue
            if part.lower() in agent["part"].lower().split("; "):
                raise BoardError(f"{names[agent['position']]} has that role already: give another.")

    def _check_room(self, found: dict[str, Any], model: str, by: Subagent) -> None:
        """Raise BoardError when review `found` has as many agents at work on `model` as F9 AI runs at once, or when no
        place on it is free now for the one that `by` wants, unless `by` leads the review: its lead's may wait for one.
        """
        if by.ending:
            raise BoardError("You were asked for your report: write it, and leave the rest to the others.")
        busy = [agent for agent in found["agents"] if agent["model"] == model and agent["status"] in OPEN_AGENT]
        supply = self.pool.supply().get(model, {})
        most = supply.get("agents")
        if most is not None and len(busy) >= most:
            raise BoardError(
                f"F9 AI runs at most {most} agents at once on {model}, and this review has {len(busy)}: start one on "
                "another of its models, or wait until one has ended."
            )
        lives = [self.subagents.agents.get(agent["agent"]) for agent in busy]
        coming = [live for live in lives if live is None or live.status == "waiting"]  # they take the next free ones
        if not by.leads and len(coming) >= supply.get("free", 0):
            raise BoardError(f"No place is free on {model} now: do it yourself, or say in a post what is left to do.")

    @staticmethod
    def _named(found: dict[str, Any], name: str) -> dict[str, Any]:
        """Return the agent of review `found` that is `name` on its forum, not its lead."""
        names = names_of(found)
        others = {names[agent["position"]]: dict(agent) for agent in found["agents"] if agent["role"] != LEAD}
        if name not in others:
            raise BoardError(f"This review has no agent {name}: it has {', '.join(others)}.")
        return others[name]

    def wake(self, by: Subagent, name: str, task: str) -> dict[str, Any]:
        """Have agent `name` of the review of `by`, whose report is in, go on with `task`: it knows all it did."""
        task = task.strip()
        if not task or len(task) > FOCUS_CHARS:
            raise BoardError(f"Say what you ask of it, in at most {FOCUS_CHARS} characters.")
        with self._crew:
            found = self._review_of(by)
            agent = self._named(found, name)
            if agent["status"] in OPEN_AGENT:
                raise BoardError(f"{name} works still: ask it with message.")
            live = self.subagents.agents.get(agent["agent"])
            if agent["status"] != "done" or live is None or not self.subagents.lasts(live):
                why = "F9 AI restarted since" if live is None else f"it runs on {agent['model']}"
                why = why if agent["status"] == "done" else "it ended without a report"
                raise BoardError(f"{name} cannot go on, as {why}: ask another agent.")
            if self.forums.closes(by.forum):
                raise BoardError("The time of this review runs out: no agent goes on any more.")
            self._check_room(found, agent["model"], by)
            self.forums.enter(by.forum, name, agent)
            self.forums.tell(by.forum, by.actor, f"{name} goes on", task)
            asks = f"{by.actor}, who {'leads it' if by.leads else 'reviews it too'},"
            self.subagents.wake(live, again(asks, task, self.forums.due(by.forum, False)))
            self.store.change_agent(found["id"], agent["position"], status="running", why="", ended=0.0)
            self.store.change_review(found["id"], was="merging", status="reviewing")  # its lead has it to wait for
        return {"name": name}

    def dismiss(self, lead: Subagent, name: str, reason: str) -> dict[str, Any]:
        """Stop agent `name` of the review of `lead` for `reason`: one at work is asked for its report, and reminded
        until it is in, and one that did nothing yet ends at once. Return whether it reports.
        """
        if not reason.strip():
            raise BoardError("Say why it stops: all of them read it.")
        with self._crew:
            found = self._review_of(lead)
            agent = self._named(found, name)
            live = self.subagents.agents.get(agent["agent"])
            if agent["status"] not in OPEN_AGENT or (live is not None and live.status not in OPEN_AGENT):
                raise BoardError(f"{name} has ended already.")
            if live is not None and live.ending:
                raise BoardError(f"{name} was asked for its report, and is reminded until it is in: wait for it.")
            why = f"{lead.actor} stopped it: {reason.strip()}"
            if live is not None and live.status == "running" and live.used[4]:  # it took turns
                self.store.change_agent(found["id"], agent["position"], why=why)
                self.forums.tell(lead.forum, lead.actor, f"{name} writes its report now", reason.strip())
                live.ending = f"{lead.actor} asks for your report: {reason.strip().rstrip('.')}."
                return {"name": name, "reports": True}
            self._cut(found, agent, live, "stopped", why)
        return {"name": name, "reports": False}

    def _end(self, found: dict[str, Any], status: str, why: str) -> bool:
        """End review `found` as `status`, stop its agents that still run and remove its copies; return whether it
        still was where `found` has it.
        """
        with self._crew:  # its lead starts none meanwhile
            going = self.store.change_review(
                found["id"], was=found["status"], status=status, why=why, ended=time.time()
            )
            if not going:
                return False
            found = self.store.review(found["id"]) or found
            self._halt(found)
        self.forums.close(found["forum"])
        self._clean(found["user"], [agent["copy"] for agent in found["agents"]])
        return True

    def _halt(self, found: dict[str, Any]) -> None:
        """Stop the agents of review `found` that still wait or run."""
        for agent in found["agents"]:
            if agent["status"] not in OPEN_AGENT:
                continue
            live = self.subagents.agents.get(agent["agent"])
            if live is not None and live.status in OPEN_AGENT:
                self.subagents.stop(found["user"], live.id)
            self.store.change_agent(found["id"], agent["position"], status="stopped", ended=time.time())

    def _clean(self, user: str, copies: list[str]) -> None:
        """Delete the copies `copies` of a review of `user`, once the processes that worked in them ended."""
        folder = copies_of(Path(self.config.daemon.subagents), user)

        def remove() -> None:
            time.sleep(self.clean_seconds)
            self.pool.drop_copies(copies)  # a runner may have files there that are its user's alone
            for copy in copies:
                if copy and not discard(folder / copy):  # the next sweep tries again
                    logger.warning(f"The copy {folder / copy} of a review that is over is not all deleted")

        threading.Thread(target=remove, daemon=True, name="review-copies").start()

    def _sweep(self) -> None:
        """Delete the copies that the reviews which are over left behind, such as when the daemon stopped meanwhile, and
        forget what the agents did long ago.
        """
        self.store.forget_events(time.time() - EVENT_SECONDS)
        for user, copy in self.store.copies_left():
            if (copies_of(Path(self.config.daemon.subagents), user) / copy).exists():
                self._clean(user, [copy])
            else:
                self.store.forget_copy(copy)

    # The rounds.

    def step(self) -> None:
        """Do one round: each review that is not over goes on, and the lists and new merge requests are asked for when
        they are due. Whatever waits for GitLab, git or a model does so in a thread or on a runner.
        """
        for review in self.store.open_reviews():
            found = self.store.review(review)
            if found is None:
                continue
            try:
                self._advance(found)
            except Exception as e:  # noqa: BLE001  one review that fails must not stop the others
                logger.exception(f"Review {review} failed")
                self._end(found, "failed", f"{type(e).__name__}: {e}")
        now = time.time()
        if now - self._looked < LOOK_SECONDS:
            return
        self._looked = now
        self.forums.sweep(self.store.open_reviews())
        if now - self._swept >= SWEEP_SECONDS:
            self._swept = now
            self._sweep()
        if self.settings.update_hours > 0:
            seconds, due = 3600 * self.settings.update_hours, []
            for name in self.projects():
                kept = self.store.project(name)
                if now - kept["checked"] >= (min(RETRY_SECONDS, seconds) if kept["error"] else seconds):
                    due.append(name)
            self._refresh_all("", due)
        if self.settings.poll_minutes > 0 and not self._polling:
            rules = [rule for rule in self.store.rules() if now - rule["polled"] >= 60 * self.settings.poll_minutes]
            if rules:
                self._polling = True
                threading.Thread(target=self._poll, args=(rules,), daemon=True, name="review-poll").start()

    def _advance(self, found: dict[str, Any]) -> None:
        """Take review `found` a step on, if it can."""
        status = found["status"]
        with self._lock:
            busy = found["id"] in self._busy
        if busy:
            return
        if status in ("waiting", "preparing"):  # preparing with no thread: the daemon restarted meanwhile
            if found["after"] <= time.time():
                self._in_thread(found["id"], self._prepare)
        elif status == "posting":
            self._in_thread(found["id"], self._post)
        else:
            with self._crew:  # its lead starts or stops none meanwhile
                now = self.store.review(found["id"])
                if now is not None and now["status"] == status:
                    self._collect(now)
                    now = self.store.review(found["id"])
            if now is not None and now["status"] == "reviewing" and joining(now):
                self._in_thread(found["id"], self._join)

    def _in_thread(self, review: str, work: Callable[[dict[str, Any]], None]) -> None:
        """Do `work` on review `review` in a thread, one at a time."""

        def run() -> None:
            found = self.store.review(review)
            try:
                if found is not None:
                    work(found)
            except Exception as e:  # noqa: BLE001  the review says why, and the daemon goes on
                logger.exception(f"Review {review} failed")
                found = self.store.review(review) or found
                if found is not None:
                    self._end(found, "failed", f"{type(e).__name__}: {e}")
            finally:
                with self._lock:
                    self._busy.discard(review)

        with self._lock:
            if review in self._busy:
                return
            self._busy.add(review)
        threading.Thread(target=run, daemon=True, name=f"review-{review}").start()

    def _prepare(self, found: dict[str, Any]) -> None:
        """Read the merge request, have a runner make a copy of the repository for each agent that has no report yet,
        and start them.
        """
        review, user, project = found["id"], found["user"], found["project"]
        if found["status"] == "waiting" and not self.store.change_review(review, was="waiting", status="preparing"):
            return
        plan = Plan(**found["plan"])
        try:
            details = self.ask(
                self.readers(project, user), REQUEST_DETAILS, {"project": project, "merge_request": str(found["iid"])}
            )
        except (BoardError, KeyError) as e:
            self._end({**found, "status": "preparing"}, "failed", f"GitLab did not give the merge request: {e}")
            return
        if not details["head"] or not details["base"]:  # a new one: GitLab still works out what it changes
            if time.time() - found["created"] > DIFF_SECONDS:
                self._end({**found, "status": "preparing"}, "failed", "GitLab prepared no diff of it: has it commits?")
                return
            self.store.change_review(
                review, was="preparing", status="waiting", after=time.time() + DIFF_WAIT,
                why="GitLab still prepares its diff.",
            )  # fmt: skip
            return
        pending = [agent for agent in found["agents"] if agent["status"] in OPEN_AGENT]
        self._clean(user, [agent["copy"] for agent in pending])  # of a start that a restart of the daemon cut
        for agent in pending:
            agent["copy"] = secrets.token_hex(6)
            self.store.change_agent(review, agent["position"], copy=agent["copy"], status="waiting", agent="", why="")
        copies = [agent["copy"] for agent in pending]
        status, output = self._copy({**found, "request": details}, copies)
        if status != "done":
            self._end({**found, "status": "preparing"}, "failed", f"The copy of the repository failed: {output}")
            return
        merging = all(agent["role"] == LEAD for agent in pending)
        going = self.store.change_review(
            review, was="preparing", status="merging" if merging else "reviewing", request=details,
            change=json.loads(output), started=found["started"] or time.time(), why="",
        )  # fmt: skip
        if not going:  # stopped meanwhile
            self._clean(user, copies)
            return
        with self._crew:  # its user kills none meanwhile
            now = self.store.review(review)
            if now is not None:
                ours = [agent for agent in now["agents"] if plan.discuss or (agent["role"] == LEAD) == merging]
                self._launch(now, ours)

    def _copy(self, found: dict[str, Any], copies: list[str]) -> tuple[str, str]:
        """Have a runner make the `copies` of the repository for agents of review `found`; return how that ended, and
        what it says.
        """
        user, details = found["user"], found["request"]
        repo = self.projects()[found["project"]]
        running = [str(runner["user"]) for runner in self.pool.listing()]
        worker = user if user in running else self.code.runner_for(self.code.repos[repo["name"]])
        job = {
            "kind": "code", "action": ACTION, "dir": str(self.code.folder / folder_of(repo["name"])),
            "remote": repo["remote"], "user": user, "copies": copies, "iid": found["iid"],
            "head": details["head"], "base": details["base"], "target": details["target"],
            "submodules": found["plan"]["submodules"], "skip": self.settings.skip_submodules,
        }  # fmt: skip
        status, _, output = self.pool.git(worker or user, job, GIT_SECONDS)
        return status, output

    def _join(self, found: dict[str, Any]) -> None:
        """Make the copies of the agents that join review `found`, and start them."""
        copies = {agent["position"]: secrets.token_hex(6) for agent in joining(found)}
        for position, copy in copies.items():
            self.store.change_agent(found["id"], position, copy=copy)
        status, output = self._copy(found, list(copies.values()))
        with self._crew:  # its lead stops none meanwhile
            now = self.store.review(found["id"])
            if now is None or now["status"] not in OPEN:  # stopped meanwhile
                self._clean(found["user"], list(copies.values()))
                return
            agents = [now["agents"][position] for position in copies]
            if status == "done":
                self._launch(now, agents)
                return
            why = f"The copy of the repository failed: {output}"
            for agent in agents:
                if agent["status"] == "waiting":
                    self.store.change_agent(now["id"], agent["position"], status="failed", why=why, ended=time.time())
                    self.forums.leave(now["forum"], names_of(now)[agent["position"]], "", "", why)

    def _launch(self, found: dict[str, Any], agents: list[dict[str, Any]]) -> None:
        """Start those of `agents`, of review `found`, that are to run, each on its copy."""
        plan, project, request, change = Plan(**found["plan"]), found["project"], found["request"], found["change"]
        guidance = [self.store.project(project)["guidance"], plan.guidance]
        common = (plan.run_code, int(plan.command_minutes * 60), guidance)
        pc = pc_part(self.settings.pc_share, plan.gpu)
        agents = [agent for agent in agents if agent["status"] == "waiting"]
        names, forum, said = names_of(found), found["forum"], []
        # A lead that starts once all have reported needs no forum.
        joins = plan.discuss and found["status"] != "merging"
        if plan.discuss:
            if not forum:
                forum = self.forums.open(found)
                self.store.change_review(found["id"], forum=forum)
                found["forum"] = forum
            said = self.forums.said(forum)  # before a restart, or for a lead that starts last
            for agent in agents:  # all of them before the first starts, which may write to any
                self.forums.enter(forum, names[agent["position"]], agent)
        crew = [(names[agent["position"]], agent) for agent in found["agents"]]
        for agent in agents:
            name, leads, told = names[agent["position"]], agent["role"] == LEAD, ""
            if joins:
                due = self.forums.due(forum, leads)
                hire = counted(plan.left(found["agents"]))
                told = (leading if leads else together)(name, crew, found["user"], due, hire)
            if leads:
                task = lead_task(project, request, change, self._reports(found), *common, plan.on_lines, told, said, pc)
            else:
                on_lines = plan.on_lines and plan.lead is None  # with a lead, the lead's report is the review
                task = review_task(project, request, change, agent["focus"], *common, on_lines, told, said, pc)
            copy = copies_of(Path(self.config.daemon.subagents), found["user"]) / agent["copy"]
            asked = {
                "task": task, "model": agent["model"], "effort": agent["effort"], "copy": str(copy), "client": CLIENT,
                "mode": FULL if plan.run_code else READ, "workdir": f"{project}!{found['iid']}",
                "confine": True, **plan.limits(),  # it runs others' code, and reaches no cluster as its user
            }  # fmt: skip
            if leads:
                asked["compact_tokens"] = plan.lead_compact_tokens
            try:
                room, actor = (forum, name) if joins else ("", "")
                started = self.subagents.start(found["user"], asked, room, actor, joins and leads, True, plan.gpu)
                self.subagents.agents[started["id"]].part = agent["part"]
            except BoardError as e:
                self.store.change_agent(found["id"], agent["position"], status="failed", why=str(e), ended=time.time())
                self.forums.leave(forum, name, "", "", str(e))
                continue
            self.store.change_agent(found["id"], agent["position"], status="running", agent=started["id"])
        now = self.store.review(found["id"])
        if now is not None and now["status"] not in OPEN:  # stopped while they started
            self._halt(now)

    def _reports(self, found: dict[str, Any]) -> list[tuple[str, str]]:
        """Return the reports of the agents of review `found`, its lead's not, each with its title."""
        reports, titles = [], titles_of(found)
        for agent in found["agents"]:
            if agent["role"] != LEAD and agent["report"]:
                reports.append((titles[agent["position"]], agent["report"]))
        return reports

    def _collect(self, found: dict[str, Any]) -> None:
        """Take in the reports of the agents of review `found` that ended, and go on once all did."""
        if found["forum"] and not self.forums.is_open(found["forum"]):
            self._end(found, "stopped", f"Its subforum {found['forum']} was closed.")
            return
        review, plan, now = found["id"], Plan(**found["plan"]), time.time()
        merging = found["status"] == "merging"
        ours = [agent for agent in found["agents"] if plan.discuss or (agent["role"] == LEAD) == merging]
        late = plan.time_minutes > 0 and now - found["started"] > 60 * plan.time_minutes
        late = late or (not merging and self._wrote_in_time(found))
        lost = False
        for agent in ours:
            if agent["status"] != "running":
                continue
            live = self.subagents.agents.get(agent["agent"])
            if live is None and agent["report"]:  # a restart cut it as it went on: what it reported before stands
                self.store.change_agent(review, agent["position"], status="done", ended=now)
                self.forums.leave(found["forum"], names_of(found)[agent["position"]], "", "", "F9 AI restarted.")
                agent["status"] = "done"
                continue
            if live is None:
                lost = True
                continue
            self.forums.begin(found["forum"], names_of(found)[agent["position"]], live)
            if live.status in OPEN_AGENT:
                if late:
                    self.subagents.stop(found["user"], live.id)
                    self._take(found, agent, "stopped", "", f"Stopped after {plan.time_minutes:g} minutes.", live)
                continue
            if agent["role"] == LEAD and not merging and not late and self._wrote_in_time(found):
                continue  # it ended since this round began: the next one takes its review, and stops the others
            final = str(live.result.get("final") or "").strip()
            if agent["role"] == LEAD and not merging and not late:  # it has not read every report: another writes
                why = "It ended before the others had reported. Another lead takes its place."
                self._take(found, agent, "failed", "", f"{why} It said last: {final[:2000] or 'nothing'}", live)
            elif live.status != "stopped" and live.result.get("status") in USABLE and final:
                self._take(found, agent, "done", tidy(final), "", live)
            else:
                self._take(found, agent, live.status, "", final[:2000] or "It gave no report.", live)
        if lost:  # the daemon restarted, and its agents went with it: those without a report start again
            tries = found["tries"] + 1
            if tries > TRIES:
                self._end(found, "failed", "Restarts of F9 AI cut it several times: run it again.")
                return
            self._clean(found["user"], [agent["copy"] for agent in ours])
            self.store.change_review(review, was=found["status"], status="waiting", tries=tries, why="F9 AI restarted.")
            return
        lead = lead_of(found)
        if any(agent["status"] in OPEN_AGENT for agent in ours if merging or agent["role"] != LEAD):
            ended = plan.discuss and lead is not None and lead["status"] == "failed"
            if lead is not None and ended and self._leads[review] < LEADS and not self.forums.closes(found["forum"]):
                self._leads[review] += 1
                self.store.change_agent(review, lead["position"], status="waiting", why="")
            return
        reports = self._reports(found)
        written = lead["report"] if lead is not None else ""
        if not (written or reports) and (lead is None or lead["status"] != "running"):
            whys = " ".join(dict.fromkeys(agent["why"] for agent in ours if agent["why"]))
            self._end(found, "failed", f"No agent gave a report. {whys}"[:3000])
        elif lead is not None and (merging or written):
            why = "" if written else f"Its lead gave no review ({lead['why'][:300]}): these are its agents' reports."
            self._finish(found, written or joined(reports), why)
        elif lead is None or late:
            only = reports[0][1] if len(found["agents"]) == 1 else joined(reports)
            self._finish(found, only, "Its time was over: it has no lead's review." if late and plan.lead else "")
        elif lead["status"] == "failed":  # it ended too early, and its copy went with it
            self.store.change_agent(review, lead["position"], status="waiting")
            self.store.change_review(review, was="reviewing", status="waiting")
        elif self.store.change_review(review, was="reviewing", status="merging") and not plan.discuss:
            self._launch(found, [lead])

    def _wrote_in_time(self, found: dict[str, Any]) -> bool:
        """Return whether the lead of review `found` ended once its time to write was over, while others still run: what
        it wrote is the review.
        """
        lead = lead_of(found)
        live = self.subagents.agents.get(lead["agent"]) if lead is not None else None
        if lead is None or lead["status"] != "running" or live is None or not live.leads:
            return False
        return live.status not in OPEN_AGENT and self.forums.is_over(live)

    def _take(
        self, found: dict[str, Any], agent: dict[str, Any], status: str, report: str, why: str, live: Subagent
    ) -> None:
        """Keep how `agent` of review `found` ended, and what `live`, its run, used; the others read its report where
        they talk. One that went on after a report has that one too.
        """
        reports = "\n\n---\n\n".join(text for text in (agent["report"], report) if text)
        values = {"status": status, "report": reports, "why": why, "ended": time.time(), **spent_of(agent, live)}
        agent.update(values)
        self.store.change_agent(found["id"], agent["position"], **values)
        title = "The review" if agent["role"] == LEAD else f"Report: {titles_of(found)[agent['position']]}"
        self.forums.leave(found["forum"], names_of(found)[agent["position"]], title, report, why)

    def _finish(self, found: dict[str, Any], final: str, why: str) -> None:
        """Keep `final`, the review of `found`, and post it when its user wants that and there is a service account."""
        posts = found["plan"]["post"] and self.account.state() is not None
        status = "posting" if posts else "done"
        going = self.store.change_review(
            found["id"], was=found["status"], status=status, final=final, why=why, ended=time.time()
        )
        if going:
            self.forums.close(found["forum"])
            self._clean(found["user"], [agent["copy"] for agent in found["agents"]])

    # The comment on GitLab.

    def post(self, user: str, master: bool, review: str) -> dict[str, Any]:
        """Post review `review` on its merge request, as `user` asks who had it made."""
        found = self._own(user, master, review)
        if found["note"]:
            raise BoardError("This review is on its merge request already.")
        if self.account.state() is None:
            raise BoardError("F9 AI has no service account on GitLab: a master adds one on the Master page.")
        if not found["final"] or not self.store.change_review(review, was="done", status="posting", why=""):
            raise BoardError("There is no finished review to post.")
        self._in_thread(review, self._post)
        return self.shown(review)

    def _post(self, found: dict[str, Any]) -> None:
        """Post review `found` as the service account."""
        titles = titles_of(found)
        agents = [{**agent, "title": titles[agent["position"]]} for agent in found["agents"]]
        agents.sort(key=lambda agent: agent["role"] == LEAD)
        try:
            final = self._on_lines(found) if found["plan"]["on_lines"] else found["final"]
            body = comment(final, agents, found["ended"] - found["started"])
            note = self.account.comment(found["project"], found["iid"], body)
        except GitLabError as e:
            self.store.change_review(found["id"], was="posting", status="done", why=f"It is not on GitLab: {e}")
            return
        self.store.change_review(found["id"], was="posting", status="done", note=note, why=found["why"])
        self.board.log(
            KIND, found["user"], found["project"], f"Review {found['id']} went on !{found['iid']} of {found['project']}"
        )

    def _on_lines(self, found: dict[str, Any]) -> str:
        """Post the findings of review `found` on their lines of the change, and return the rest of it, for the comment
        under them. Each is kept as it is posted, so that a review which a restart or GitLab cut posts none twice. What
        GitLab shows no line for stays in the rest, as does all of a review that no one agent wrote.
        """
        project, iid, final = found["project"], found["iid"], found["final"]
        writer = lead_of(found) or found["agents"][0]
        if writer["report"] != final:  # the reports of several agents, whose lead gave none
            return str(final)
        parts, posted = parts_of(final), {int(index): note for index, note in found["threads"].items()}
        version = self.account.version(project, iid, found["request"]["head"])
        if version is None:
            return left_of(parts, posted)
        files = shown(version["diffs"])
        commits = {f"{side}_sha": version[f"{side}_commit_sha"] for side in ("base", "start", "head")}
        for index, part in enumerate(parts):
            place = place_of(part, files)
            if place is None or index in posted or len(posted) >= MAX_THREADS:
                continue
            note = self.account.thread(project, iid, safe(part.body), {**commits, **place})
            if note:
                posted[index] = note
                self.store.change_review(found["id"], threads=posted)
        if not posted:
            return str(final)
        many = "1 comment is" if len(posted) == 1 else f"{len(posted)} comments are"
        verdict, _, rest = left_of(parts, posted).partition("\n\n")
        return f"{verdict}\n\n{many} on the lines of the change.\n\n{rest}".strip()

    # The automatic reviews.

    def set_rule(self, user: str, master: bool, project: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        """Have the new merge requests of `project` reviewed by themselves for `user`, with the settings of `data`, or
        no more; one who set it up, or a master, changes it.
        """
        self._project(project)
        old = next((rule for rule in self.store.rules() if rule["project"] == project), None)
        if old is not None and old["user"] != user and not master:
            raise Forbidden(
                f"{old['user']} set up the automatic reviews of {project}: they change it, or a master does."
            )
        if not data.get("on"):
            self.store.drop_rule(project)
            self.board.log(KIND, user, project, f"{user} turned the automatic reviews of {project} off")
            return self.listing()
        owner = old["user"] if old is not None else user  # a master's change leaves them on the pledge they were on
        plan = self.check(owner, data.get("plan") or {})
        since = old["since"] if old is not None else time.time()
        self.store.set_rule(project, owner, asdict(plan), bool(data.get("drafts")), since)
        self.board.log(KIND, user, project, f"{user} set up the automatic reviews of {project}")
        return self.listing()

    def _poll(self, rules: list[dict[str, Any]]) -> None:
        """Ask GitLab for the new merge requests of the projects of `rules`, and review those that had no automatic
        review yet.
        """
        try:
            for rule in rules:
                project, user, error = rule["project"], rule["user"], ""
                try:
                    self._project(project)
                    self.check(user, rule["plan"])  # such as a pledge of Claude that its user took back
                    self._review_new(rule)
                except (BoardError, NotFound, KeyError, ValueError) as e:
                    error = str(e)
                self.store.polled(project, time.time(), error)
                if error:
                    logger.info(f"The automatic reviews of {project} for {user} wait: {error[:300]}")
        except Exception:  # noqa: BLE001  the next round asks again
            logger.exception("The automatic reviews failed")
        finally:
            self._polling = False

    def _review_new(self, rule: dict[str, Any]) -> None:
        """Start a review of each open merge request that came since `rule` was set up and had none by itself."""
        project, which = rule["project"], {"state": "opened", "created_after": moment(rule["since"])}
        for request in self._fetch(rule["user"], project, which):
            if request["draft"] and not rule["drafts"]:
                continue  # once it is ready
            if not self.store.reviewed(project, request["iid"]):
                self.start(rule["user"], project, request["iid"], rule["plan"], auto=True)

    def close(self) -> None:
        """Close the tables, as the daemon stops."""
        self.store.close()
