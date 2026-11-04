"""Talk to the hub of a swarm over HTTP, with a token."""

import json
from pathlib import Path
from typing import Any, Self

import httpx

TIMEOUT = 60.0  # seconds, stopping a swarm stops its servers first


class HubError(RuntimeError):
    """The hub refused a call, or cannot be reached."""


class HubClient:
    """Calls to the hub on local `port`, as the caller whose token is `token`."""

    def __init__(self, port: int, token: str) -> None:
        self.port = port
        self.token = token
        self.base = f"http://127.0.0.1:{port}"

    @classmethod
    def admin(cls, directory: Path) -> Self:
        """Return a client of the swarm in `directory`, as its Admin."""
        try:
            port = int(json.loads((directory / "hub.json").read_text())["port"])
        except (OSError, ValueError, KeyError) as e:
            raise HubError(f"The hub of {directory.name} is not running.") from e
        return cls(port, (directory / "admin.token").read_text().strip())

    def get(self, path: str, **params: Any) -> Any:
        """Return the answer to GET `path`."""
        return self._call("GET", path, params=params)

    def post(self, path: str, data: dict[str, Any]) -> Any:
        """Return the answer to POST `path` with `data`."""
        return self._call("POST", path, data=data)

    def _call(
        self, method: str, path: str, params: dict[str, Any] | None = None, data: dict[str, Any] | None = None
    ) -> Any:
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            response = httpx.request(
                method, f"{self.base}{path}", params=params, json=data, headers=headers, timeout=TIMEOUT
            )
        except httpx.HTTPError as e:
            raise HubError(f"The hub on port {self.port} did not answer: {e}") from e
        try:
            answer = response.json()
        except ValueError as e:
            raise HubError(f"The hub answered {path} with HTTP {response.status_code}.") from e
        if response.status_code != 200:
            raise HubError(str(answer.get("error", answer)) if isinstance(answer, dict) else str(answer))
        return answer
