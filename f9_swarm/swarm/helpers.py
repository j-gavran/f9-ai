"""The Haiku staff: single-shot Claude calls of the hub, for what local models cannot judge reliably.

The hub assembles each case itself and puts several cases of one job in one call. A helper cannot call tools or
spawn agents, and never accepts a conclusion or retires an agent: it passes its cases up to the Admin, already
judged. The jobs are second opinions on disputed conclusions, audits of local decisions and of the deputy's
acceptances, appeals of penalties, and reviews before retirement.
"""

import dataclasses
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from f9_swarm.agents.claude import ClaudeConfig, ClaudeModel
from f9_swarm.config import Config
from f9_swarm.log import logger
from f9_swarm.swarm import cases
from f9_swarm.swarm.board import Board, BoardError
from f9_swarm.swarm.cases import JOB_OF_ITEM, JOBS
from f9_swarm.swarm.crew import Crew
from f9_swarm.swarm.records import config_key
from f9_swarm.swarm.roles import DeskModels

CALL_TIMEOUT = 300.0  # seconds for one call
RETRY_SECONDS = 300.0  # after a failed call
HIGH_STAKES = ("appeal", "retire")  # jobs about an agent's penalties, for the helper's last model
REVIEW_OF_VERDICT = {"holds": "endorse", "fails": "challenge", "unsure": "flag"}
AUDITED_KEPT = 500  # decisions remembered as audited
MODERATION = ("hidden", "lock", "mute")  # the moderation events an audit may check


def ask(
    config: ClaudeConfig,
    model: ClaudeModel,
    effort: str | None,
    rules: str,
    text: str,
    cwd: Path,
    verdicts: tuple[str, ...],
) -> dict[str, Any]:
    """Return the result of one single-shot call of `model` at `effort`, with `rules` as its system prompt.

    The call has no tools and no settings files; its answer, a verdict per case, is in `structured_output`.
    """
    command = [
        config.command, "-p", "--model", model.id,
        "--output-format", "json", "--json-schema", json.dumps(cases.schema(verdicts)),
        "--tools", "", "--restricted", "--strict-mcp-config", "--no-session-persistence",
        "--permission-prompts", "none", "--max-budget-usd", f"{config.run_usd:g}",
        "--system-prompt", rules,
    ]  # fmt: skip
    if effort:
        command += ["--effort", effort]
    done = subprocess.run([*command, text], cwd=cwd, capture_output=True, text=True, timeout=CALL_TIMEOUT)
    try:
        result = json.loads(done.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Claude Code exited with code {done.returncode}: {done.stderr.strip()[-300:]}") from e
    if not isinstance(result, dict):
        raise RuntimeError(f"Claude Code answered {done.stdout[:200]!r}.")
    return result


class HelperDesk:
    """Judge the cases of the helpers' jobs, several per call, within a quota per hour."""

    def __init__(self, config: Config, board: Board, crew: Crew, directory: Path) -> None:
        self.config = config
        self.settings = config.swarm
        self.board = board
        self.crew = crew
        self.reputation = crew.reputation
        self.directory = directory
        self._thread: threading.Thread | None = None

    @property
    def role(self) -> DeskModels | None:
        """Return the helpers' models and effort, from the crew file, if it names them."""
        return self.config.crew.helper

    @property
    def busy(self) -> bool:
        """Return whether a call runs now."""
        return self._thread is not None and self._thread.is_alive()

    def handled_last_hour(self) -> int:
        """Return how many escalated cases the helpers answered in the last hour."""
        count = 0
        for item in self.board.inbox("helper", resolved=True):
            if time.time() - item["resolved"] < 3600 and not str(item["resolution"]).startswith("passed up"):
                count += 1
        return count

    def audited_last_hour(self) -> int:
        """Return how many decisions the helpers audited in the last hour."""
        count = 0
        for event in self.board.events(limit=500):
            if event["kind"] == "audit" and time.time() - event["created"] < 3600:
                count += 1
        return count

    def pass_up(self) -> None:
        """Pass the cases no helper answered in time on to the Admin, as they are."""
        for item in self.board.inbox("helper"):
            if time.time() - item["created"] >= self.settings.helper_wait_minutes * 60:
                why = f"passed up: no helper answered within {self.settings.helper_wait_minutes:g} minutes"
                self.board.resolve(item["id"], why)
                self.board.raise_item(
                    "admin", item["kind"], item["subject"], stakes=item["stakes"], post=item["post"],
                    agent=item["agent"], event=item["event"],
                )  # fmt: skip

    def audit_candidates(self) -> list[dict[str, Any]]:
        """Return the decisions of local agents not audited yet: those of the least checked configurations first."""
        audited = set(json.loads(self.board.get("audited") or "[]"))
        found = []
        for post in self.board.latest_posts("review", limit=100):
            if post["state"] != "visible" or f"post:{post['id']}" in audited:
                continue
            task = self.board.get_task(post["task"]) if post["task"] else None
            job = "second_opinion" if task is not None and task["kind"] == "opinion" else "review"
            found.append({"what": "review", "id": f"post:{post['id']}", "post": post, "decider": post["author"],
                          "model": task["model"] if task else "", "job": job, "about": post["id"]})  # fmt: skip
        for post in self.board.latest_posts("decision", limit=100):
            # The deputy's acceptances, on whatever model: the Admin's own decisions are not audited.
            if post["author"] == "admin" or f"post:{post['id']}" in audited:
                continue
            decider = self.board.actor(post["author"])
            found.append({"what": "acceptance", "id": f"post:{post['id']}", "post": post, "decider": post["author"],
                          "model": decider["model"] if decider else "", "job": "accept", "about": post["parent"]})  # fmt: skip
        for event in self.board.events(limit=300):
            if event["kind"] in MODERATION and f"event:{event['id']}" not in audited:
                found.append({"what": event["kind"], "id": f"event:{event['id']}", "event": event, "decider": event["actor"],
                              "model": "", "job": "moderate", "about": event["post"]})  # fmt: skip
        local = []
        for decision in found:
            spec = self.reputation.spec(decision["decider"])
            model = self.config.models.get(decision["model"] or (spec.model if spec else ""))
            if spec is None or model is None or (isinstance(model, ClaudeModel) and decision["job"] != "accept"):
                continue  # the audits check local agents, and every deputy
            decision["key"] = config_key(spec, model.name)
            local.append(decision)
        # Configurations still earning their place are checked most; the sort keeps a floor for the others.
        local.sort(key=lambda decision: self.reputation.records.agreement(decision["key"], decision["job"])[1])
        return local

    def tick(self) -> None:
        """Pass up what waited too long, then start a call on the next cases when the quotas and the budget allow."""
        if self.busy:
            return
        self.pass_up()
        role = self.role
        left = float(self.board.get("budget_usd", "0")) - self.board.spend()["usd"]
        if role is None or left <= 0 or time.time() < float(self.board.get("helper_retry", "0")):
            return
        waiting = self.board.inbox("helper")
        quota = self.settings.helper_per_hour - self.handled_last_hour()
        if waiting and quota > 0:
            job = JOB_OF_ITEM[waiting[0]["kind"]]  # the most important case decides which job is next
            items = [item for item in waiting if JOB_OF_ITEM.get(item["kind"]) == job][
                : min(self.settings.helper_batch, quota)
            ]
            text = {"dispute": cases.dispute, "appeal": cases.appeal, "retire": cases.retirement}[job]
            batch = {int(item["id"]): (text(self.board, item), item) for item in items}
            self.start(role, job, batch, left)
            return
        quota = self.config.reputation.audits_per_hour - self.audited_last_hour()
        if quota > 0:
            decisions = self.audit_candidates()[: min(self.settings.helper_batch, quota)]
            batch = {}
            for number, decision in enumerate(decisions, start=1):
                batch[number] = (cases.audit(self.board, number, decision), decision)
            if batch:
                self.start(role, "audit", batch, left)

    def start(self, role: DeskModels, job: str, batch: dict[int, tuple[str, dict[str, Any]]], left: float) -> None:
        """Start the call of `job` on the cases of `batch`, by number, with what is left of the budget as its cap."""
        model = self.config.models[role.models[-1] if job in HIGH_STAKES else role.models[0]]
        if not isinstance(model, ClaudeModel):
            raise RuntimeError(f"The helpers' model {model.name} is not a Claude model.")
        if self.board.actor("helper") is None:
            self.board.add_actor("helper", "helper", role="helper", model=model.name)
        claude = dataclasses.replace(self.config.claude, run_usd=min(self.config.claude.run_usd, left))
        self._thread = threading.Thread(target=self._call, args=(claude, model, job, batch), daemon=True)
        self._thread.start()

    def _call(
        self, claude: ClaudeConfig, model: ClaudeModel, job: str, batch: dict[int, tuple[str, dict[str, Any]]]
    ) -> None:
        role = self.role
        effort = role.effort if role is not None and role.effort else model.effort
        text = "\n\n".join(case for case, _ in batch.values())
        started = time.monotonic()
        try:
            result = ask(claude, model, effort, JOBS[job].rules, text, self.directory, JOBS[job].verdicts)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
            logger.warning(f"The helpers' call failed: {e}")
            self.board.log("error", "hub", "helper", f"The helpers' call failed: {str(e)[:300]}")
            self.board.set("helper_retry", str(time.time() + RETRY_SECONDS))
            return
        usage = result.get("usage") or {}
        self.board.record_usage(
            "helper", model.name, "helper",
            input_tokens=int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0),
            cached_tokens=int(usage.get("cache_read_input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0), usd=float(result.get("total_cost_usd") or 0.0),
            seconds=time.monotonic() - started, role="helper",
        )  # fmt: skip
        left = dict(batch)
        for answer in (result.get("structured_output") or {}).get("cases") or []:
            found = left.pop(int(answer.get("case", 0)), None)
            if found is not None and answer.get("verdict") in JOBS[job].verdicts:
                reason = str(answer.get("reason", "")).strip() or "No reason given."
                getattr(self, f"_{job}")(found[1], str(answer["verdict"]), reason)
        if left:
            self.board.set("helper_retry", str(time.time() + RETRY_SECONDS))  # the rest wait for the next call

    def _dispute(self, item: dict[str, Any], verdict: str, reason: str) -> None:
        """Post the second opinion on the conclusion's thread, and pass the case up to the Admin with it."""
        post = int(item["post"])
        title = (
            f"Second opinion: #{post} {verdict}" if verdict != "unsure" else f"Second opinion: #{post} needs the Admin"
        )
        try:
            self.board.post(
                "helper",
                "review",
                title,
                reason[: self.settings.body_chars],
                reply_to=post,
                review=REVIEW_OF_VERDICT[verdict],
            )
        except BoardError as e:  # a locked thread: the opinion still reaches the Admin
            logger.info(f"The second opinion on #{post} is not on the board: {e}")
        self.board.resolve(item["id"], f"{verdict}: {reason}"[:500])
        self.crew.ladder.compare(post)
        subject = f"helper: #{post} {verdict}: {reason}"[: self.settings.title_chars * 2]
        if verdict == "unsure":
            self.board.raise_item("admin", "contested", subject, stakes=3, post=post)
        else:
            self.board.raise_item("admin", "conclusion", subject, stakes=2, post=post)

    def _audit(self, decision: dict[str, Any], verdict: str, reason: str) -> None:
        """Record the audit of a local decision; a wrong one costs its decider and reaches the Admin."""
        audited = json.loads(self.board.get("audited") or "[]")
        self.board.set("audited", json.dumps([*audited, decision["id"]][-AUDITED_KEPT:]))
        self.board.log("audit", "helper", decision["decider"], f"{verdict}: {reason}", post=decision["about"])
        if verdict != "unsure":
            self.reputation.records.check(decision["key"], decision["job"], verdict == "agree")
            if decision["job"] == "second_opinion":
                self.crew.ladder.update(decision["key"])
        if verdict == "disagree":
            self.reputation.apply("audit_miss", "helper", decision["decider"], reason, post=decision["about"])
            subject = f"helper: an audit disagrees with {decision['decider']}'s {decision['what']}: {reason}"
            self.board.raise_item(
                "admin", "audit", subject[: self.settings.title_chars * 2], stakes=2, post=decision["about"]
            )

    def _appeal(self, item: dict[str, Any], verdict: str, reason: str) -> None:
        """Give the points of an overturned penalty back, or record that it stands."""
        self.board.resolve(item["id"], f"{verdict}: {reason}"[:500])
        if verdict == "overturned":
            self.reputation.overturn("helper", int(item["event"]), reason)
        else:
            self.board.log("upheld", "helper", str(item["agent"]), f"Event {item['event']} stands: {reason}")

    def _retire(self, item: dict[str, Any], verdict: str, reason: str) -> None:
        """Pass the helper's view of an agent whose score fell low up to the Admin, who decides."""
        self.board.resolve(item["id"], f"{verdict}: {reason}"[:500])
        subject = f"helper: {verdict} {item['agent']}: {reason}"[: self.settings.title_chars * 2]
        self.board.raise_item("admin", "retire", subject, stakes=2, agent=item["agent"])

    def join(self, timeout: float) -> None:
        """Wait at most `timeout` seconds for a running call to end."""
        if self._thread is not None:
            self._thread.join(timeout)
