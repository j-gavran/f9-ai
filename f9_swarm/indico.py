"""CERN's Indico as its users see it: the protected events too, with a personal token of theirs.

Each user who adds Indico at `f9-swarm login` keeps a personal token of theirs in their private folder, of the scope
"Everything (only GET)": it reads what they may read, and changes nothing. Their processes send it to Indico alone,
at every redirect. An agent reads Indico with it when the owner of its subforum added a token too, and the runner that
runs it belongs to a user who did, whose token it uses: nobody's token serves someone who did not. The daemon, which
cannot read anyone's private folder, has the runner of the user who adds a protected page to the knowledge base fetch
it, with their token.
"""

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

INDICO_VARIABLE = "F9_SWARM_INDICO"  # set in the environment of a process whose subforum's owner added Indico
SSO_HOSTS = ("auth.cern.ch", "login.cern.ch")  # where Indico sends who it does not know: a page it protects


@dataclass
class IndicoConfig:
    """Indico, from the `indico` section of the config."""

    url: str = "https://indico.cern.ch"  # the Indico its users' tokens are of
    tokens: str = "https://indico.cern.ch/user/tokens/"  # where a user makes a personal token
    token_file: str = "indico.token"  # noqa: S105  the name of the token's file in cern.private_dir
    timeout: float = 60.0  # seconds a request may take

    def __post_init__(self) -> None:
        self.url = str(self.url).rstrip("/")
        self.tokens = str(self.tokens)
        self.token_file = str(self.token_file)
        if not self.token_file or "/" in self.token_file:
            raise ValueError(f"indico.token_file must be a file name, in cern.private_dir, got {self.token_file!r}.")
        if not self.url.startswith("https://") or not self.host:
            raise ValueError(f"indico.url must be an https URL, got {self.url!r}.")
        self.timeout = float(self.timeout)
        if self.timeout <= 0:
            raise ValueError("indico.timeout must be positive.")

    @property
    def host(self) -> str:
        """Return the host of Indico, the one its token goes to."""
        return (urlsplit(self.url).hostname or "").lower()

    def token_path(self, private: Path) -> Path:
        """Return the path of the token in the private folder `private`."""
        return private / self.token_file

    def token(self, private: Path) -> str | None:
        """Return the token of the user this runs as, None when they did not add Indico."""
        path = self.token_path(private)
        try:
            found = path.read_text().strip() if path.is_file() else ""
        except OSError:  # such as AFS without its tokens
            return None
        return found or None

    def owns(self, url: str) -> bool:
        """Return whether `url` is an address of Indico: what its token may be sent with."""
        parts = urlsplit(url)
        return parts.scheme == "https" and (parts.hostname or "").lower() == self.host
