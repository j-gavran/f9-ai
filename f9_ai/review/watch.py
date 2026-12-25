"""What an agent of a review does, told to the daemon as it works, for the page of the review on the website."""

import logging
import threading
import time
from pathlib import Path
from typing import Any

from f9_ai.agents.runs import Run, RunStore
from f9_ai.agents.transcript import run_events
from f9_ai.log import listeners, logger
from f9_ai.swarm.client import HubClient, HubError

TELL_SECONDS = 3.0  # between two looks for something new to tell
DRAFT_CHARS = 2000  # of what the model writes now: its end


class WatchedStore(RunStore):
    """The run records of an agent whose user watches it: the daemon hears what each save of the run adds, and between
    two saves what the model writes and the latest line of the log, such as the one of a server that loads.
    """

    def __init__(self, directory: Path, client: HubClient) -> None:
        super().__init__(directory)
        self.client = client
        self.events: list[dict[str, Any]] = []  # of the run, as last saved
        self.now: dict[str, Any] = {"line": "", "draft": "", "since": time.time()}
        self.run: Run | None = None
        self._told = 0  # how many of the events the daemon has
        self._last: dict[str, Any] = {}  # the last of those, as it has it: a turn of Claude Code comes block by block
        self._heard: dict[str, Any] = {}  # what it heard of now
        self._lock = threading.Lock()
        self._telling = threading.Lock()

    def save(self, run: Run) -> None:
        super().save(run)
        self.run = run
        events = run_events(run)
        with self._lock:
            self.events = events
            self.now = {**self.now, "draft": "", "since": time.time()}

    def go_on(self, run: Run) -> None:
        """Take `run`, which goes on: the daemon has its events but for its new task, the last one."""
        self.events = run_events(run)
        self._told = len(self.events) - 1
        self._last = self.events[self._told - 1]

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
        with self._lock:
            self.now["line"], self.now["since"] = record.getMessage().strip(), time.time()
        return True

    def tell(self) -> None:
        """Send the daemon what is new, if anything is: what does not reach it goes with the next."""
        with self._telling:
            with self._lock:
                events, now = self.events, dict(self.now)
            start = min(self._told, len(events))
            if start and events[start - 1] != self._last:
                start -= 1
            if start == len(events) and now == self._heard:
                return
            try:
                self.client.post("/api/subagents/events", {"from": start, "events": events[start:], "now": now})
            except HubError as e:
                logger.debug(f"The daemon did not hear what the agent does: {e}")
                return
            self._told, self._heard = len(events), now
            self._last = events[-1] if events else {}
