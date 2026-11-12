"""The Prompt optimization page of the swarm's masters, under their name in the top bar: how the swarm learns from its
board to write better instructions for its agents, without changing a model.

It learns from the board, its source of truth: the hub's check of each result, the inspectors' reviews, the
decisions, and the fixes that a challenged result needed. The masters distill the board into better prompts, review
them, and adopt them as versions (`distill`).
"""

import os
import pwd
from typing import TYPE_CHECKING, Any

from f9_swarm.compute.hosts import LocalModel
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.crew import efforts_of
from f9_swarm.swarm.distill import Distillations
from f9_swarm.swarm.hub import NotFound
from f9_swarm.swarm.subagents import tier_of

if TYPE_CHECKING:
    from f9_swarm.swarm.daemon import Swarm


def _int(value: Any, name: str) -> int:
    """Return `value` as a whole number, or say that `name` must be one."""
    try:
        return int(value)
    except (TypeError, ValueError):
        raise BoardError(f"{name} must be a whole number, not {value!r}.") from None


class Optimizer:
    """What the masters of `swarm` see and do on the Prompt optimization page."""

    def __init__(self, swarm: "Swarm") -> None:
        self.swarm = swarm
        self.distillations = Distillations(swarm)

    def master(self) -> str:
        """Return the master whose subagents distill: the first of the config, else the user the daemon runs as."""
        masters = self.swarm.settings.masters
        return masters[0] if masters else pwd.getpwuid(os.getuid()).pw_name

    def step(self) -> None:
        """Do one round: go on with a distillation whose passes ended."""
        self.distillations.step()

    def models(self) -> list[dict[str, Any]]:
        """Return the chat models of the swarm, which a distillation may run on, with where each runs, the efforts it
        takes, and why no runner takes an agent on it now, if none does.
        """
        return [
            {
                "name": name,
                "tier": tier_of(self.swarm.config, name),
                "efforts": efforts_of(model),
                "why": self.swarm.subagents.unusable(name),
            }
            for name, model in self.swarm.config.models.items()
            if not isinstance(model, LocalModel) or model.kind == "chat"
        ]

    def overview(self) -> dict[str, Any]:
        """Return all the page shows: the distillations and the versions, how each does, and the models to pick from."""
        return {
            "distill": self.distillations.overview(), "models": self.models(),
            "results": self.swarm.board.version_results(),
        }  # fmt: skip

    def get(self, parts: list[str]) -> dict[str, Any]:
        """Return what `parts` names: a distillation with what it proposes, or the files of a version."""
        if len(parts) == 2 and parts[0] == "distill":
            return self.distillations.review(_int(parts[1], "distillation"))
        if len(parts) == 2 and parts[0] == "versions":
            try:
                return {"name": parts[1], "files": self.swarm.library.version_files(parts[1])}
            except ValueError as e:
                raise NotFound(str(e)) from e
        raise NotFound(f"No page of the prompt optimization {'/'.join(parts)}.")

    def act(self, master: str, parts: list[str], data: dict[str, Any]) -> dict[str, Any]:
        """Do what master `master` asks, `parts` naming what, with the rest in `data`."""
        if parts == ["corpus"]:
            return self.distillations.export_only(master, data)
        if parts == ["distill"]:
            return self.distillations.start(master, data)
        if len(parts) == 3 and parts[0] == "distill":
            number = _int(parts[1], "distillation")
            if parts[2] == "stop":
                return self.distillations.stop(master, number)
            if parts[2] == "judge":
                text = data.get("text")
                return self.distillations.judge(
                    master, number, str(data.get("path") or ""), str(data.get("status") or ""),
                    None if text is None else str(text),
                )  # fmt: skip
            if parts[2] == "adopt":
                return self.distillations.adopt(master, number, str(data.get("note") or ""))
            if parts[2] == "reject":
                return self.distillations.reject(master, number)
        if len(parts) == 3 and parts[0] == "versions" and parts[2] == "activate":
            return self.distillations.activate(master, parts[1])
        raise NotFound(f"No action of the prompt optimization {'/'.join(parts)}.")
