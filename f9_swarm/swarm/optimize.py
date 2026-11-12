"""The Prompt optimization page of the swarm's masters, under their name in the top bar: how the swarm learns from its
board to write better instructions for its agents, without changing a model.

It starts with the labels that the learning trusts, strongest first: the audits, an independent re-check of a result
the swarm accepted (`audits`); and what became of the accepted work in its owner's own branch, which the owner says
on the subforum's Final report tab. Where an audit and a decision disagree, the audit wins. Then the masters distill
the board into better prompts, review them, and adopt them as versions (`distill`).
"""

from typing import TYPE_CHECKING, Any

from f9_swarm.compute.hosts import LocalModel
from f9_swarm.swarm.audits import Audits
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
        self.audits = Audits(swarm)
        self.distillations = Distillations(swarm)

    def step(self) -> None:
        """Do one round: finish and start audits, and go on with a distillation whose passes ended."""
        self.audits.step()
        self.distillations.step()

    def models(self) -> list[dict[str, Any]]:
        """Return the chat models of the swarm, which an auditor may run on, with where each runs, the efforts it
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
        """Return all the page shows: the audits and the merge outcomes, the distillations and the versions, and the
        models to pick from.
        """
        return {
            "audits": self.audits.overview(), "distill": self.distillations.overview(), "models": self.models(),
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
        if parts == ["audits", "run"]:  # Audit now
            return self.audits.start_run(master, data)
        if parts == ["audits", "stop"]:
            return self.audits.stop(master)
        if len(parts) == 3 and parts[0] == "audits" and parts[2] == "judge":
            return self.audits.judge(master, _int(parts[1], "audit"), str(data.get("verdict") or ""))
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
