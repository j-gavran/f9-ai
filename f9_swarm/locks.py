"""Locks between the processes of a machine, and how long anyone waits for one.

A lock on a network filesystem, such as the home on AFS, can stay held after the process that held it is gone:
then every later process that waits for it waits forever. So the locks of one machine's processes live on its local
disk, where the kernel releases a lock with its process, and nobody waits for a lock longer than it should be held.
"""

import fcntl
import getpass
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

POLL_SECONDS = 0.2  # between two tries of a lock that is held


def local_locks() -> Path:
    """Return the folder of the locks of this machine's processes, on its local disk, its user's alone."""
    path = Path(tempfile.gettempdir()) / f"f9-swarm-{getpass.getuser()}" / "locks"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


@contextmanager
def held(path: Path, timeout: float) -> Iterator[None]:
    """Hold an exclusive lock on the file at `path` while the block runs, waiting at most `timeout` seconds for it.

    Raises TimeoutError when another process held it all that time.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:  # closing the file releases the lock
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{path} stayed locked by another process for {timeout:g} s.") from None
                time.sleep(POLL_SECONDS)
        yield
