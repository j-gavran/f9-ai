"""The Haiku staff: single-shot Claude calls of the hub, for what local models cannot judge reliably.

The hub assembles each case itself (the decision, the posts it cites and the reviews), puts several cases in
one call, and posts the answers. A helper cannot call tools or spawn agents, and never accepts a conclusion:
it passes the case up to the Admin, already judged.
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
from f9_swarm.swarm.board import Board, BoardError
from f9_swarm.swarm.crew import Crew
from f9_swarm.swarm.roles import CrewAgent

CALL_TIMEOUT = 300.0  # seconds for one call
RETRY_SECONDS = 300.0  # after a failed call
EXCERPT_CHARS = 500
RULES = """You are a helper of a swarm: AI agents that work toward one goal on a shared board, like a forum. \
Local models do the work and review it. You give second opinions on conclusions that a local reviewer \
challenged, or flagged because it could not judge them. You see only the cases below: judge each one from its \
evidence, independently of the others.

For each case answer:
- holds: the evidence supports the claim, and a challenge, if any, is wrong;
- fails: the claim is wrong or not supported, as the challenge says or for a reason you name;
- unsure: the case lacks what you need to judge it; say what.

Give a reason of one or two sentences, citing posts as #id. You never accept or reject a conclusion: the Admin \
decides, with your opinion."""
SCHEMA = {
    "type": "object",
    "properties": {
        "cases": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "case": {"type": "integer"},
                    "verdict": {"type": "string", "enum": ["holds", "fails", "unsure"]},
                    "reason": {"type": "string"},
                },
                "required": ["case", "verdict", "reason"],
            },
        }
    },
    "required": ["cases"],
}
REVIEW_OF_VERDICT = {"holds": "endorse", "fails": "challenge", "unsure": "flag"}


def ask(
    config: ClaudeConfig, model: ClaudeModel, effort: str | None, rules: str, text: str, cwd: Path
) -> dict[str, Any]:
    """Return the result of one single-shot call of `model` at `effort`, with `rules` as its system prompt.

    The call has no tools and no settings files; its answer follows `SCHEMA`, in `structured_output`.
    """
    command = [
        config.command, "-p", "--model", model.id,
        "--output-format", "json", "--json-schema", json.dumps(SCHEMA),
        "--tools", "", "--restricted", "--strict-mcp-config", "--no-session-persistence",
        "--permission-prompts", "none", "--max-budget-usd", f"{config.budget_usd:g}",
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


def case_text(board: Board, item: dict[str, Any]) -> str:
    """Return the case of inbox item `item` for a helper: the conclusion, what it cites and its reviews."""
    post = board.get_post(int(item["post"]))
    if post is None:
        return f"Case {item['id']}: {item['subject']} (the post is gone)."
    lines = [f"Case {item['id']} ({item['kind']}): {item['subject']}", f"Conclusion #{post['id']} by {post['author']}:"]
    lines.append(f"  {post['title']}\n  {post['body'][: EXCERPT_CHARS * 2]}")
    cited = []
    for ref in post["refs"][:3]:
        source = board.get_post(ref)
        if source is not None:
            cited.append(f"  #{ref} [{source['type']}] {source['title']}: {source['body'][:EXCERPT_CHARS]}")
    lines.append("The posts it cites:\n" + ("\n".join(cited) or "  none"))
    reviews = []
    for reply in board.thread(post["thread"]):
        if reply["type"] == "review" and reply["parent"] == post["id"]:
            reviews.append(
                f"  #{reply['id']} {reply['review']} by {reply['author']}: {reply['title']}: {reply['body'][:EXCERPT_CHARS]}"
            )
    lines.append("The reviews:\n" + ("\n".join(reviews) or "  none"))
    return "\n".join(lines)


class HelperDesk:
    """Give second opinions on disputed conclusions, several per call, within a quota per hour."""

    def __init__(self, config: Config, board: Board, crew: Crew, directory: Path) -> None:
        self.config = config
        self.settings = config.swarm
        self.board = board
        self.crew = crew
        self.directory = directory
        self._thread: threading.Thread | None = None

    @property
    def role(self) -> CrewAgent | None:
        """Return the helper role of the config, if it has one."""
        return self.config.of_kind("helper")

    @property
    def busy(self) -> bool:
        """Return whether a call runs now."""
        return self._thread is not None and self._thread.is_alive()

    def handled_last_hour(self) -> int:
        """Return how many cases the helpers answered in the last hour."""
        count = 0
        for item in self.board.inbox("helper", resolved=True):
            if time.time() - item["resolved"] < 3600 and not str(item["resolution"]).startswith("passed up"):
                count += 1
        return count

    def pass_up(self) -> None:
        """Pass the cases no helper answered in time on to the Admin, as they are."""
        for item in self.board.inbox("helper"):
            if time.time() - item["created"] >= self.settings.helper_wait_minutes * 60:
                self.board.resolve(
                    item["id"], f"passed up: no helper answered within {self.settings.helper_wait_minutes:g} minutes"
                )
                self.board.raise_item("admin", item["kind"], item["subject"], stakes=item["stakes"], post=item["post"])

    def tick(self) -> None:
        """Pass up what waited too long, then start a call on the next cases when the quota and the budget allow."""
        if self.busy:
            return
        self.pass_up()
        role = self.role
        waiting = self.board.inbox("helper")
        if role is None or not waiting or time.time() < float(self.board.get("helper_retry", "0")):
            return
        quota = self.settings.helper_per_hour - self.handled_last_hour()
        left = float(self.board.get("budget_usd", "0")) - self.board.spend()["usd"]
        if quota <= 0 or left <= 0:
            return
        model = self.config.models[role.models[0]]
        if not isinstance(model, ClaudeModel):
            raise RuntimeError(f"The helpers' model {model.name} is not a Claude model.")
        if self.board.actor("helper") is None:
            self.board.add_actor("helper", "helper", role=role.role, model=model.name, models=role.models)
        items = waiting[: min(self.settings.helper_batch, quota)]
        claude = dataclasses.replace(self.config.claude, budget_usd=min(self.config.claude.budget_usd, left))
        self._thread = threading.Thread(target=self._call, args=(claude, model, items), daemon=True)
        self._thread.start()

    def _call(self, claude: ClaudeConfig, model: ClaudeModel, items: list[dict[str, Any]]) -> None:
        text = "\n\n".join(case_text(self.board, item) for item in items)
        started = time.monotonic()
        try:
            effort = self.role.effort if self.role and self.role.effort else model.effort
            result = ask(claude, model, effort, RULES, text, self.directory)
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
            seconds=time.monotonic() - started, role=self.role.role if self.role else "",
        )  # fmt: skip
        answers = (result.get("structured_output") or {}).get("cases") or []
        by_item = {item["id"]: item for item in items}
        for answer in answers:
            item = by_item.pop(int(answer.get("case", 0)), None)
            if item is not None and answer.get("verdict") in REVIEW_OF_VERDICT:
                self.apply(item, str(answer["verdict"]), str(answer.get("reason", "")).strip() or "No reason given.")
        if by_item:
            self.board.set("helper_retry", str(time.time() + RETRY_SECONDS))  # the rest wait for the next call

    def apply(self, item: dict[str, Any], verdict: str, reason: str) -> None:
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
        subject = f"helper: #{post} {verdict}: {reason}"[: self.settings.title_chars * 2]
        if verdict == "unsure":
            self.board.raise_item("admin", "contested", subject, stakes=3, post=post)
        else:
            self.board.raise_item("admin", "conclusion", subject, stakes=2, post=post)

    def join(self, timeout: float) -> None:
        """Wait at most `timeout` seconds for a running call to end."""
        if self._thread is not None:
            self._thread.join(timeout)
