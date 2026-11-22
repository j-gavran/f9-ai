"""How fast each model server works: what it did between two readings of its llama.cpp counters, taken by the probes
of its pc, which the daemon keeps.
"""

# The counters of a llama.cpp server's /metrics that only grow while it runs. A request's tokens and time count once
# it ends; the prompts' as they are read.
COUNTERS = (
    "tokens_predicted_total", "tokens_predicted_seconds_total", "prompt_tokens_total", "prompt_seconds_total",
    "prompt_tokens_cached_total", "spec_decode_num_draft_tokens_total", "spec_decode_num_accepted_tokens_total",
)  # fmt: skip


def speed_between(before: dict[str, float], after: dict[str, float]) -> dict[str, float | None] | None:
    """Return what a server did between two readings of its counters, as `remote.metrics` takes them: from `since`
    until `until`, the tokens it `generated`, at `generation` tokens a second for each request; the prompt tokens it
    `read`, at `reading` a second, besides those it took from its `cached` prompts; and the tokens its draft model
    `drafted`, of which `accepted` were. None when it did nothing in between, or restarted, which sets them back.
    """
    grown = {}
    for name in COUNTERS:
        grown[name] = after.get(name, 0.0) - before.get(name, 0.0)
    if after["time"] <= before["time"] or min(grown.values()) < 0:
        return None
    generated, read = grown["tokens_predicted_total"], grown["prompt_tokens_total"]
    if generated <= 0 and read <= 0:
        return None
    generating, reading = grown["tokens_predicted_seconds_total"], grown["prompt_seconds_total"]
    return {
        "since": before["time"], "until": after["time"],
        "generated": generated, "generation": generated / generating if generating > 0 else None,
        "read": read, "reading": read / reading if reading > 0 else None,
        "cached": grown["prompt_tokens_cached_total"],
        "drafted": grown["spec_decode_num_draft_tokens_total"],
        "accepted": grown["spec_decode_num_accepted_tokens_total"],
    }  # fmt: skip


def since_start(metrics: dict[str, float]) -> str:
    """Return what a server did since it started, and how fast, from its counters, in a few words."""
    parts = []
    generated, seconds = metrics.get("tokens_predicted_total", 0.0), metrics.get("tokens_predicted_seconds_total", 0.0)
    if generated > 0 and seconds > 0:
        parts.append(f"{generated:.0f} tokens generated at {generated / seconds:.0f} tok/s")
    read, seconds = metrics.get("prompt_tokens_total", 0.0), metrics.get("prompt_seconds_total", 0.0)
    if read > 0 and seconds > 0:
        parts.append(f"{read:.0f} prompt tokens read at {read / seconds:.0f} tok/s")
    drafted = metrics.get("spec_decode_num_draft_tokens_total", 0.0)
    if drafted > 0:
        accepted = metrics.get("spec_decode_num_accepted_tokens_total", 0.0)
        parts.append(f"{100 * accepted / drafted:.0f} % of the drafted tokens accepted")
    return f"{', '.join(parts)}, since it started" if parts else "no request yet"


class Speeds:
    """The latest counters that the probes read of each model server, by pc and server, and what each did in the
    latest interval between two readings in which it worked, which it keeps while it idles.
    """

    def __init__(self) -> None:
        self.readings: dict[tuple[str, str], dict[str, float]] = {}
        self.latest: dict[tuple[str, str], dict[str, float | None]] = {}

    def observe(self, pc: str, server: str, reading: dict[str, float]) -> None:
        """Take `reading`, the counters a probe of `pc` read of `server`."""
        key = (pc, server)
        before = self.readings.get(key)
        if before is not None and reading["time"] <= before["time"]:
            return  # a probe that came later than one after it
        self.readings[key] = reading
        found = None if before is None else speed_between(before, reading)
        if found is not None:
            self.latest[key] = found
