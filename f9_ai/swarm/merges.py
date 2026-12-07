"""The merges of accepted work into a swarm's integration branch, one at a time, after the decisions.

A decision is answered before the merge of the work it accepts ends: git on a slow file system took minutes a merge,
the Admin's calls timed out meanwhile, and the Admin decided the same conclusions again. The hub merges in a thread of
its own instead, in the order of the decisions, and keeps the merges still to do on the board, so that a hub that
starts again does them.
"""

import json
import threading
import time
from collections.abc import Callable
from typing import Any

from f9_ai.log import logger
from f9_ai.swarm.board import Board

WAITING = "merges"  # the key of the board that keeps the merges still to do, the next first


class Merges:
    """The merges still to do, kept on the board, and the thread that does them in turn."""

    def __init__(self, board: Board, merge: Callable[[dict[str, Any]], None]) -> None:
        self.board = board
        self._merge = merge
        self._changed = threading.Condition()
        self._waiting: list[dict[str, Any]] = json.loads(board.get(WAITING) or "[]")
        self._thread: threading.Thread | None = None

    def add(self, post: int, decider: str, closes: list[str] | None) -> None:
        """Merge the work of conclusion `post`, which `decider` accepted, once the merges before it are done."""
        with self._changed:
            self._waiting.append({"post": post, "decider": decider, "closes": closes})
            self._keep()
            self._start()

    def wait(self, timeout: float, posts: list[int] | None = None) -> list[int]:
        """Wait up to `timeout` seconds for the merges of conclusions `posts`, or of every one to do when None, and
        return the conclusions whose merges are still to do.
        """
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                left = [job["post"] for job in self._waiting if posts is None or job["post"] in posts]
                if not left or time.monotonic() >= deadline:
                    return left
                self._changed.wait(deadline - time.monotonic())

    def resume(self) -> None:
        """Do the merges that the board keeps from a hub that stopped before it did them."""
        with self._changed:
            if self._waiting:
                self._start()

    def _keep(self) -> None:
        self.board.keep(WAITING, json.dumps(self._waiting) if self._waiting else "")

    def _start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name=f"merges-{self.board.forum}", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while True:
            with self._changed:
                if not self._waiting:
                    self._thread = None
                    return
                job = self._waiting[0]
            try:
                self._merge(job)
            except Exception as e:  # noqa: BLE001  one merge that fails must not stop the ones after it
                logger.warning(f"The merge of #{job['post']} failed: {type(e).__name__}: {e}")
            with self._changed:
                self._waiting.remove(job)
                self._keep()
                self._changed.notify_all()
