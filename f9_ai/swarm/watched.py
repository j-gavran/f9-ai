"""A lock that the log names whenever a thread held it, or waited for it, long: the board's, which every request and
round of the daemon shares, so that a daemon that answers slowly shows where it waited.
"""

import threading
import time
import traceback
from types import TracebackType

from f9_ai.log import logger

SLOW_LOCK = 2.0  # seconds of holding the lock, or of waiting for it, that the log names, with the callers
CALLERS = 6  # frames of the callers that the log shows


class WatchedLock:
    """A lock, used in a `with` as a `threading.Lock`, that logs each hold or wait longer than SLOW_LOCK: the
    thread, both times, and its callers.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._since = 0.0
        self._waited = 0.0

    def __enter__(self) -> "WatchedLock":
        start = time.monotonic()
        self._lock.acquire()
        self._since = time.monotonic()
        self._waited = self._since - start
        return self

    def __exit__(
        self, kind: type[BaseException] | None, value: BaseException | None, trace: TracebackType | None
    ) -> None:
        held = time.monotonic() - self._since
        waited = self._waited
        self._lock.release()
        if held > SLOW_LOCK or waited > SLOW_LOCK:  # logged after the release: a slow log holds no one up
            callers = "".join(traceback.format_stack(limit=CALLERS + 1)[:-1])
            logger.warning(
                f"{threading.current_thread().name} waited {waited:.1f} s for the lock of {self.name} and held it "
                f"{held:.1f} s, from:\n{callers}"
            )


class WatchedRLock:
    """A reentrant lock, used in a `with` as a `threading.RLock`, that logs as WatchedLock does: the time from its
    first acquire by a thread to its last release, once, when the thread no longer holds it.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.RLock()
        self._depth = 0  # of the thread that holds it: only that thread changes it
        self._since = 0.0
        self._waited = 0.0

    def __enter__(self) -> "WatchedRLock":
        start = time.monotonic()
        self._lock.acquire()
        self._depth += 1
        if self._depth == 1:
            self._since = time.monotonic()
            self._waited = self._since - start
        return self

    def __exit__(
        self, kind: type[BaseException] | None, value: BaseException | None, trace: TracebackType | None
    ) -> None:
        self._depth -= 1
        if self._depth:
            self._lock.release()
            return
        held = time.monotonic() - self._since
        waited = self._waited
        self._lock.release()
        if held > SLOW_LOCK or waited > SLOW_LOCK:
            callers = "".join(traceback.format_stack(limit=CALLERS + 1)[:-1])
            logger.warning(
                f"{threading.current_thread().name} waited {waited:.1f} s for the lock of {self.name} and held it "
                f"{held:.1f} s, from:\n{callers}"
            )
