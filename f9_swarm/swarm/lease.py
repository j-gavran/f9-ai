"""The lease on the GPUs: one swarm at a time for the whole group, held in a file on a shared filesystem."""

import getpass
import json
import os
import socket
import time
from pathlib import Path
from typing import Any


class LeaseTaken(RuntimeError):
    """Someone else's swarm holds the lease."""


def describe(holder: dict[str, Any]) -> str:
    """Return who holds a lease, in a few words."""
    since = time.strftime("%H:%M", time.localtime(float(holder["started"])))
    return f"{holder['user']}'s swarm {holder['swarm']} on {holder['host']}, since {since}"


class Lease:
    """A lease file that the hub of a running swarm renews.

    A lease whose holder has not renewed it for `stale_after` seconds is free again, so a swarm whose hub
    died does not block everyone.
    """

    def __init__(self, path: Path, stale_after: float) -> None:
        self.path = path
        self.stale_after = stale_after

    def holder(self) -> dict[str, Any] | None:
        """Return the live holder of the lease, or None when it is free."""
        try:
            holder: dict[str, Any] = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return None
        if time.time() - float(holder.get("renewed", 0)) > self.stale_after:
            return None
        return holder

    def held_by_other(self) -> dict[str, Any] | None:
        """Return the holder of the lease when it is another user, None when it is free or yours."""
        holder = self.holder()
        if holder is None or holder["user"] == getpass.getuser():
            return None
        return holder

    def acquire(self, swarm: str) -> None:
        """Take the lease for `swarm`, or raise `LeaseTaken` when another swarm holds it."""
        holder = self.holder()
        if holder is not None and holder["swarm"] != swarm:
            raise LeaseTaken(f"The GPUs are taken by {describe(holder)}. Only one swarm runs at a time.")
        now = time.time()
        started = holder["started"] if holder is not None else now
        self._write(
            {
                "user": getpass.getuser(),
                "host": socket.gethostname(),
                "pid": os.getpid(),
                "swarm": swarm,
                "started": started,
                "renewed": now,
            }
        )

    def renew(self, swarm: str) -> None:
        """Renew the lease of `swarm`, which must hold it."""
        holder = self.holder()
        if holder is None or holder["swarm"] != swarm:
            self.acquire(swarm)  # it went stale, take it again
            return
        self._write({**holder, "renewed": time.time()})

    def release(self, swarm: str) -> None:
        """Give the lease up, if `swarm` holds it."""
        holder = self.holder()
        if holder is not None and holder["swarm"] == swarm:
            self.path.unlink(missing_ok=True)

    def _write(self, holder: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}")
        tmp.write_text(json.dumps(holder))
        tmp.chmod(0o664)  # the group may take over a stale lease
        tmp.replace(self.path)
