"""What an agent of a review does, told to the daemon as it works, for the page of the review on the website."""

import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from f9_ai.agents.runs import Run, RunStore
from f9_ai.agents.transcript import run_events, with_lines
from f9_ai.log import listeners, logger
from f9_ai.swarm.client import HubClient, HubError

TELL_SECONDS = 3.0  # between two looks for something new to tell
DRAFT_CHARS = 2000  # of what the model writes now: its end
LINE_CHARS = 500  # of a line of the log that is a step
STEP_LINE = re.compile(r"\s|turn \d+:")  # how the log starts a line on a turn or a tool call, which are steps already


class WatchedStore(RunStore):
    """The run records of an agent whose user watches it: the daemon hears what each save of the run adds, what F9 AI
    does with the agent, as the log says it, such as loading its model or having it write handoff notes, and between two
    saves what the model writes.
    """

    def __init__(self, directory: Path, client: HubClient) -> None:
        super().__init__(directory)
        self.client = client
        self.events: list[dict[str, Any]] = []  # of the run, as last saved
        self.lines: list[list[Any]] = []  # of the log, as the run keeps them
        self.now: dict[str, Any] = {"line": "", "draft": "", "since": time.time(), "compactions": 0}
        self.run: Run | None = None
        self._told: list[dict[str, Any]] = []  # the steps as the daemon has them
        self._before = 0  # the compactions of the run before it went on in this process
        self._heard: dict[str, Any] = {}  # what it heard of now
        self._lock = threading.Lock()
        self._telling = threading.Lock()

    def save(self, run: Run) -> None:
        run.lines = self.lines
        super().save(run)
        self.run = run
        events = run_events(run)
        with self._lock:
            self.events = events
            count = run.compactions - self._before
            self.now = {**self.now, "draft": "", "since": time.time(), "compactions": count}

    def go_on(self, run: Run) -> None:
        """Take `run`, which goes on: the daemon has its events but for its new task, the last one."""
        self._before = run.compactions
        self.events = run_events(run)
        self._told = with_lines(self.events[:-1], run.lines)
        self.lines = [*run.lines, *([len(self.events), text] for _, text in self.lines)]

    def watch(self) -> None:
        """Tell the daemon what is new from now on, until the process ends."""
        listeners.append(self._writes)
        logger.addFilter(self._logs)

        def tell_on() -> None:
            while True:
                time.sleep(TELL_SECONDS)
                self.tell()

        threading.Thread(target=tell_on, daemon=True, name="review-watch").start()

    def forget(self) -> None:
        """Delete the record of the run: the daemon has what the website shows."""
        if self.run is not None:
            self.remove(self.run)

    def _writes(self, text: str) -> None:
        """Take in `text`, which the model just wrote."""
        with self._lock:
            self.now["draft"] = (self.now["draft"] + text)[-DRAFT_CHARS:]

    def _logs(self, record: logging.LogRecord) -> bool:
        """Take in a line of the log, which goes on to the log as it is."""
        text = record.getMessage()
        with self._lock:
            self.now["line"], self.now["since"] = text.strip(), time.time()
            if record.levelno >= logging.INFO and not STEP_LINE.match(text):
                self.lines.append([max(len(self.events), 1), text[:LINE_CHARS]])  # after the task at the earliest
        return True

    def tell(self) -> None:
        """Send the daemon what is new, if anything is: what does not reach it goes with the next."""
        with self._telling:
            with self._lock:
                steps, now = with_lines(self.events, self.lines), dict(self.now)
            start = 0
            for told, step in zip(self._told, steps, strict=False):
                if told != step:  # such as a turn of Claude Code, which comes block by block
                    break
                start += 1
            if start == len(steps) and now == self._heard:
                return
            try:
                self.client.post("/api/subagents/events", {"from": start, "events": steps[start:], "now": now})
            except HubError as e:
                logger.debug(f"The daemon did not hear what the agent does: {e}")
                return
            self._told, self._heard = steps, now
