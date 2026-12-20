"""The requests to CERN models that the daemon relays from a user's session without a board to the runner of a pledge
with room, and their answers back: so that everyone, in every mode, uses the CERN models of the whole pool, in their
fair share, without a key of their own. The pledger's runner makes the answer on its own key and sends it in batches;
the daemon passes them on as they come, and records what the answer used on that pledge.

Claude is never relayed: a Claude login serves Claude Code alone. An agent on Claude runs whole on a pledger's runner,
as a board's agent does.
"""

import base64
import queue
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from f9_ai.config import Config
from f9_ai.swarm.board import CLIENT_CHARS, Board, BoardError, tool_counts
from f9_ai.swarm.pool import YOURS, Pool
from f9_ai.swarm.translate import called_tools

FIRST_SECONDS = 120.0  # the pledger's runner takes the request at its next poll, and answers within this
IDLE_SECONDS = 900.0  # a relayed answer that sends nothing for this long is over: its runner is gone


@dataclass
class Relay:
    """A request relayed to a pledger's runner, and the batches of its answer as they come."""

    id: str
    user: str  # whose session asked
    lease: str  # the lease of the pledge it runs on
    model: str
    runner: str  # the token of the pledger's runner
    pledger: str  # its user, whose pledge pays
    client: str = ""  # what asked, such as VS Code or Claude Code
    metered: bool = False  # the asker records what it uses itself, such as an Admin's session
    tools: dict[str, int] = field(default_factory=dict)  # the tool calls whose results the request brought back
    batches: "queue.Queue[dict[str, Any]]" = field(default_factory=queue.Queue)
    started: float = field(default_factory=time.time)


class Relays:
    """The relayed requests of the sessions without a board."""

    def __init__(self, pool: Pool, board: Board, config: Config) -> None:
        self.pool = pool
        self.board = board
        self.config = config
        self.items: dict[str, Relay] = {}
        self._lock = threading.Lock()

    def open(self, token: str, data: dict[str, Any]) -> Relay:
        """Relay the request of `data`, of the session of the user of runner `token`, on its lease, to the runner of
        that lease, and return it.
        """
        asker = self.pool.runner(token)
        if asker is None:
            raise BoardError("Unknown runner: say hello again.")
        lease = str(data.get("lease") or "")
        with self.pool._lock:
            process = self.pool.processes.get(f"{YOURS}{asker.user}/{lease}")
            held = process is not None and process.lease and process.code is None
            pledger = self.pool.runners.get(process.runner) if held and process is not None else None
        if process is None or pledger is None:  # not a lease of yours that runs
            raise BoardError(f"No lease {lease} of yours runs: ask for a route again.")
        relay = Relay(
            secrets.token_hex(8), asker.user, lease, process.model, pledger.token, pledger.user,
            client=str(data.get("client") or "")[:CLIENT_CHARS], metered=bool(data.get("metered")),
            tools=tool_counts(called_tools(dict(data.get("body") or {}))),
        )  # fmt: skip
        with self._lock:
            self.items[relay.id] = relay
        job = {
            "kind": "relay", "key": relay.id, "model": relay.model, "path": str(data.get("path") or ""),
            "body": dict(data.get("body") or {}),
        }  # fmt: skip
        if not self.pool.send(pledger.token, job):
            self.close(relay, {})
            raise BoardError("The runner of the pledge left: ask for a route again.")
        return relay

    def put(self, token: str, data: dict[str, Any]) -> dict[str, Any]:
        """Take a batch of an answer from the pledger's runner `token`."""
        with self._lock:
            relay = self.items.get(str(data.get("id") or ""))
        if relay is None or not secrets.compare_digest(relay.runner, token):
            raise BoardError("No such relayed request of this runner.")
        relay.batches.put({**data, "data": base64.b64decode(str(data.get("data") or ""))})
        return {"taken": True}

    def close(self, relay: Relay, usage: dict[str, int]) -> None:
        """End `relay`: its lease of the pledge ends, and what it used goes on that pledge, as its user's own use: free,
        as the gateway is, in tokens; with the tool calls whose results it brought back, once it was answered.
        """
        with self._lock:
            self.items.pop(relay.id, None)
        self.pool.end_lease(relay.user, relay.lease)
        if not usage or relay.metered:
            return
        board = self.board.scope(f"{YOURS}{relay.user}")
        board.record_usage(
            relay.user, relay.model, "cern",
            input_tokens=usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0),
            cached_tokens=usage.get("cache_read_input_tokens", 0), output_tokens=usage.get("output_tokens", 0),
            seconds=time.time() - relay.started, role="session", runner=relay.pledger, client=relay.client, requests=1,
        )  # fmt: skip
        board.record_tools(relay.user, relay.tools, "session", relay.client)
