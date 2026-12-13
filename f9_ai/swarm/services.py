"""The tools of ATLAS Search, Indico, GitLab and CDS for an agent of a subforum or a user's subagent: through the
daemon, which has each call made on the runner of the user whose work it does, with that user's own token, or the
ticket of their CERN account for CDS. So a token serves its user's work alone, whichever runner runs the agent, and
the runner's user needs none. A user's own sessions, such as their Claude Code's, call the services with their
token directly.
"""

from typing import Any, Protocol

from f9_ai.atlas.search import McpError
from f9_ai.gitlab import GitLabError
from f9_ai.log import logger
from f9_ai.swarm.cds import CdsError
from f9_ai.swarm.client import HubError
from f9_ai.swarm.indico import IndicoError

RELAY_SECONDS = 300.0  # a call's answer, through the daemon and the user's runner, at most this long
# What a failed call of each service raises.
ERRORS: dict[str, type[RuntimeError]] = {
    "atlas": McpError,
    "indico": IndicoError,
    "gitlab": GitLabError,
    "cds": CdsError,
}


class Service(Protocol):
    """The tools of a service that an agent calls: what each is, by name, and their calls."""

    specs: dict[str, tuple[str, dict[str, Any]]]

    def call(self, name: str, arguments: dict[str, Any]) -> str: ...


class Relayed:
    """The tools of `service`, atlas, indico, gitlab or cds, that the agent or subagent of `client` calls through the
    daemon.
    """

    def __init__(self, client: Any, service: str, specs: dict[str, tuple[str, dict[str, Any]]]) -> None:
        self.client = client
        self.service = service
        self.specs = specs  # by name: the description and the JSON schema of the arguments

    @classmethod
    def of(cls, client: Any, service: str) -> "Relayed | None":
        """Return the tools of `service` for the caller of `client`: None when the user whose work it does added no
        token, or no runner of theirs runs, or the daemon does not answer.
        """
        try:
            found = client.get(f"/api/relay/{service}")
        except HubError as e:  # the agent goes on without them
            logger.warning(f"The tools of {service} are left out: {e}")
            return None
        tools = found.get("tools") if isinstance(found, dict) else None
        specs = {
            str(name): (str(spec[0]), dict(spec[1]))
            for name, spec in (tools if isinstance(tools, dict) else {}).items()
            if isinstance(spec, list | tuple) and len(spec) == 2 and isinstance(spec[1], dict)
        }
        return cls(client, service, specs) if specs else None

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Return what tool `name` answered with `arguments`, on the runner of the user whose work it is."""
        if name not in self.specs:
            raise ERRORS[self.service](f"{name} is no tool of {self.service} here.")
        data = {"name": name, "arguments": arguments}
        try:
            return str(self.client.post(f"/api/relay/{self.service}", data, timeout=RELAY_SECONDS)["text"])
        except HubError as e:
            raise ERRORS[self.service](str(e)) from None


def relayed(client: Any) -> tuple[Relayed | None, Relayed | None, Relayed | None, Relayed | None]:
    """Return the tools of ATLAS Search, of Indico, of GitLab and of CDS for the caller of `client`, each None when
    it has none.
    """
    return (
        Relayed.of(client, "atlas"), Relayed.of(client, "indico"), Relayed.of(client, "gitlab"),
        Relayed.of(client, "cds"),
    )  # fmt: skip
