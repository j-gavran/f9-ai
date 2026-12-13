"""CERN's CDS as its users see it, ATLAS's internal notes too, with a Kerberos ticket of their CERN account.

CDS has no tokens: who reads what it restricts signs in through CERN's single sign-on. Each user who adds CDS at
`f9-ai login` types their CERN password into kinit, which keeps a Kerberos ticket of their CERN account in their
private folder, renewable for a week: the password goes to CERN alone, and nothing of it is kept. Their runner renews
the ticket every hour, and their processes sign in to CDS with it as a browser would, see `f9_ai.swarm.cds`. The
ticket serves their work alone: their own sessions, and the agents of their subforums and their subagents, whose calls
go through the daemon to that user's runner, as with Indico.
"""

import contextlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

KERBEROS_SECONDS = 30.0  # seconds klist, a renewal or kdestroy may take
LIFETIME = re.compile(r"\d+[smhd]?")  # a lifetime as kinit -r takes it, such as 7d
PRINCIPAL = re.compile(r"^Default principal: (\S+)", re.MULTILINE)  # in what klist says of a ticket's file
USER_NAME = re.compile(r"[^\s@/]+")  # a CERN user name, such as jdoe: no spaces, no @, no /


@dataclass
class CdsConfig:
    """CDS, from the `cds` section of the config."""

    url: str = "https://cds.cern.ch"  # the CDS its users sign in to
    sso: str = "auth.cern.ch"  # CERN's single sign-on: the one host the ticket signs in to
    realm: str = "CERN.CH"  # the Kerberos realm of CERN's accounts
    ticket_file: str = "cern.krb5cc"  # the name of the ticket's file, in cern.private_dir
    renewable: str = "7d"  # how long kinit asks the ticket to be renewable for: CERN may allow less
    timeout: float = 60.0  # seconds a request may take

    def __post_init__(self) -> None:
        self.url = str(self.url).rstrip("/")
        self.sso = str(self.sso).strip().lower()
        self.realm = str(self.realm).strip()
        self.ticket_file = str(self.ticket_file)
        self.renewable = str(self.renewable).strip()
        if not self.url.startswith("https://") or not self.host:
            raise ValueError(f"cds.url must be an https URL, got {self.url!r}.")
        if not self.sso or "/" in self.sso:
            raise ValueError(f"cds.sso is the host of the single sign-on, got {self.sso!r}.")
        if not self.realm:
            raise ValueError("cds.realm must name the Kerberos realm of the CERN accounts.")
        if not self.ticket_file or "/" in self.ticket_file:
            raise ValueError(f"cds.ticket_file must be a file name, in cern.private_dir, got {self.ticket_file!r}.")
        if not LIFETIME.fullmatch(self.renewable):
            raise ValueError(f"cds.renewable is a lifetime as kinit -r takes it, such as 7d, not {self.renewable!r}.")
        self.timeout = float(self.timeout)
        if self.timeout <= 0:
            raise ValueError("cds.timeout must be positive.")

    @property
    def host(self) -> str:
        """Return the host of CDS, the one its session's cookies go to."""
        return (urlsplit(self.url).hostname or "").lower()

    def ticket_path(self, private: Path) -> Path:
        """Return the path of the ticket in the private folder `private`."""
        return private / self.ticket_file

    def owns(self, url: str) -> bool:
        """Return whether `url` is an address of CDS."""
        parts = urlsplit(url)
        return parts.scheme == "https" and (parts.hostname or "").lower() == self.host


def has_ticket(path: Path) -> bool:
    """Return whether `path` holds a Kerberos ticket that holds now."""
    if not os.path.isfile(path):  # never raises, such as on AFS without its tokens
        return False
    try:
        done = subprocess.run(
            ["klist", "-s", "-c", f"FILE:{path}"], capture_output=True, timeout=KERBEROS_SECONDS, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def principal_of(path: Path) -> str:
    """Return the account whose ticket `path` holds, such as jdoe@CERN.CH, even when it ended; "" for none."""
    try:
        done = subprocess.run(
            ["klist", "-c", f"FILE:{path}"], capture_output=True, text=True, timeout=KERBEROS_SECONDS, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    found = PRINCIPAL.search(done.stdout)
    return found.group(1) if found else ""


def principal(settings: CdsConfig, account: str) -> str:
    """Return the Kerberos principal of CERN account `account`, by its user name, such as jdoe, or its principal, such
    as jdoe@CERN.CH; raise ValueError for anything else, such as an email address.
    """
    given = account.strip()
    name, at, realm = given.partition("@")
    if not given:
        raise ValueError("Give your CERN user name, the one you use for lxplus, such as jdoe.")
    if not USER_NAME.fullmatch(name) or (at and realm != settings.realm):
        raise ValueError(
            f"{given} is not a CERN user name: give the name alone, the one you use for lxplus, such as jdoe, not your "
            "email."
        )
    return f"{name}@{settings.realm}"


def sign_in(settings: CdsConfig, private: Path, account: str) -> str | None:
    """Have kinit ask the password of CERN account `account`, its user name, such as jdoe, on the terminal, and keep its
    ticket in the private folder `private`; return why not, None when done.
    """
    try:
        found = principal(settings, account)
    except ValueError as e:
        return str(e).rstrip(".")
    command = ["kinit", "-r", settings.renewable, "-c", f"FILE:{settings.ticket_path(private)}", found]
    try:
        done = subprocess.run(command, check=False)  # its prompt and its errors on the terminal
    except OSError as e:
        return f"kinit could not run: {e}"
    return None if done.returncode == 0 else f"kinit did not sign in {found}"


def renew(path: Path) -> str | None:
    """Renew the ticket in `path`, with kinit -R, and return why not, None when done."""
    try:
        done = subprocess.run(
            ["kinit", "-R", "-c", f"FILE:{path}"], capture_output=True, text=True, timeout=KERBEROS_SECONDS, check=False
        )
    except subprocess.TimeoutExpired:
        return f"`kinit -R` took more than {KERBEROS_SECONDS:g} s"
    except OSError as e:
        return f"kinit could not run: {e}"
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip().splitlines()
        return "`kinit -R` failed" + (f": {said[-1]}" if said else f" with code {done.returncode}")
    return None


def forget(path: Path) -> None:
    """Remove the ticket in `path`: kdestroy, then its file, in case kdestroy left it."""
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(["kdestroy", "-c", f"FILE:{path}"], capture_output=True, timeout=KERBEROS_SECONDS, check=False)
    path.unlink(missing_ok=True)
