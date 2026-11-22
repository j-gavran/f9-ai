"""`f9-ai complain`: keep F9 AI off the GPU of a pc you need, from now on for COMPLAINT_MINUTES: a reservation
of the pc, as the Compute page of the website makes from and until a day and hour you pick.
"""

import argparse
import sys
from typing import Any

from f9_ai.config import Config
from f9_ai.swarm.client import HubError
from f9_ai.swarm.link import DaemonLink, user_token
from f9_ai.swarm.reservations import COMPLAINT_MINUTES, reserved_lines


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `complain` to `commands`."""
    complain = commands.add_parser(
        "complain",
        parents=[common],
        help=f"keep F9 AI off the GPU of a pc you need, for {COMPLAINT_MINUTES} minutes from now",
    )
    complain.add_argument("--pc", required=True, help="the pc, by its number, such as 12 for pc12, or by its name")


def _print(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def main(args: argparse.Namespace, config: Config) -> int:
    """Reserve the pc of `args` for COMPLAINT_MINUTES, say what F9 AI does, and return the exit code."""
    link = DaemonLink.of(config)
    try:
        return complain(args.pc, link, user_token(config, sign=False))
    except (HubError, OSError) as e:
        sys.stderr.write(f"{e}\n")
        return 1
    finally:
        link.close()


def complain(pc: str, link: DaemonLink, token: str) -> int:
    """Reserve pc `pc` for COMPLAINT_MINUTES through `link` with your `token`, say what F9 AI does, and return the
    exit code: 1 when the daemon refuses, such as for a pc it does not have.
    """
    try:
        found = link.call("POST", "/api/reservations", token, {"pc": pc, "minutes": COMPLAINT_MINUTES})
    except HubError as e:
        sys.stderr.write(f"{e}\n")
        return 1
    for line in reserved_lines(found):
        _print(line)
    _print("The Compute page of the website reserves a pc for longer, or for later, and releases it early.")
    return 0
