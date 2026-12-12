"""Talk to the hub of a swarm over HTTP, with a token: the hub's own server, or the F9 AI daemon."""

import copy
import json
import os
from pathlib import Path
from typing import Any, Self

import httpx

TIMEOUT = 60.0  # seconds, stopping a swarm stops its servers first
API_VARIABLE = "F9_AI_API"  # the URL of the API, for the processes a runner starts


class HubError(RuntimeError):
    """The hub refused a call, or cannot be reached."""


class HubClient:
    """Calls to the hub on local `port`, or at URL `base`, as the caller whose token is `token`, with `headers`,
    such as the subforum a user acts in.
    """

    def __init__(self, port: int, token: str, base: str | None = None, headers: dict[str, str] | None = None) -> None:
        self.port = port
        self.token = token
        self.base = base or f"http://127.0.0.1:{port}"
        self.headers = headers or {}

    @classmethod
    def admin(cls, directory: Path) -> Self:
        """Return a client of the swarm in `directory`, as its Admin."""
        try:
            port = int(json.loads((directory / "hub.json").read_text())["port"])
        except (OSError, ValueError, KeyError) as e:
            raise HubError(f"The hub of {directory.name} is not running.") from e
        return cls(port, (directory / "admin.token").read_text().strip())

    def acting(self, token: str, headers: dict[str, str]) -> Self:
        """Return a client the same way to the hub, as the caller whose token is `token`, with `headers`."""
        found = copy.copy(self)
        found.token, found.headers = token, headers
        return found

    def get(self, path: str, /, *, timeout: float = TIMEOUT, **params: Any) -> Any:
        """Return the answer to GET `path` within `timeout` seconds, with the query `params`: one named path too, as
        code_grep's folder.
        """
        return self._call("GET", path, params=params, timeout=timeout)

    def post(self, path: str, data: dict[str, Any], timeout: float = TIMEOUT) -> Any:
        """Return the answer to POST `path` with `data`, within `timeout` seconds."""
        return self._call("POST", path, data=data, timeout=timeout)

    def _call(
        self, method: str, path: str, params: dict[str, Any] | None = None, data: dict[str, Any] | None = None,
        timeout: float = TIMEOUT,
    ) -> Any:  # fmt: skip
        headers = {"Authorization": f"Bearer {self.token}", **self.headers}
        try:
            response = httpx.request(
                method, f"{self.base}{path}", params=params, json=data, headers=headers, timeout=timeout
            )
        except httpx.HTTPError as e:
            raise HubError(f"The hub at {self.base} did not answer: {e}") from e
        try:
            answer = response.json()
        except ValueError as e:
            raise HubError(f"The hub answered {path} with HTTP {response.status_code}.") from e
        if response.status_code != 200:
            raise HubError(str(answer.get("error", answer)) if isinstance(answer, dict) else str(answer))
        return answer


def api_client(directory: Path, token: str) -> HubClient:
    """Return a client of the API of the swarm in `directory`, as the caller whose token is `token`: at
    $F9_AI_API in a process a runner started for the F9 AI daemon, else on the port of the swarm's hub.
    """
    base = os.environ.get(API_VARIABLE)
    if base:
        return HubClient(0, token, base=base)
    try:
        port = int(json.loads((directory / "hub.json").read_text())["port"])
    except (OSError, ValueError, KeyError) as e:
        raise HubError(f"The hub of {directory.name} is not running.") from e
    return HubClient(port, token)


def api_env() -> dict[str, str]:
    """Return the environment that tells a process this one starts where the API is, for an MCP server."""
    base = os.environ.get(API_VARIABLE)
    return {API_VARIABLE: base} if base else {}
