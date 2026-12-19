"""`f9-ai benchmark`: measure chat models of the GPU pcs one after another, and print a table of what each did.

Each model runs on a pc whose GPU is free, which F9 AI keeps off meanwhile: the benchmark reserves it. Its server
starts as F9 AI starts it, with the args of its config, but on a port of its own, where no run comes, and it stops
once measured.
"""

import argparse
import copy
import sys
import time
from typing import Any

import httpx
import openai

from f9_ai.agents.model import ModelClient
from f9_ai.cli.chat import LOG_IN
from f9_ai.compute.benchmark import TASK_TOKENS, Bench, Result, table
from f9_ai.compute.hosts import PROBE_EVERY, STARTABLE, Host, HostState, HostUnavailable, LocalModel, Server, probe_all
from f9_ai.config import Config
from f9_ai.log import logger
from f9_ai.swarm.allocations import taken_out, why_out
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.resources import user_client

PORT = 8199  # of the benchmark's servers on the pcs: no model of the config has it, so that no run comes to them
RESERVE_MINUTES = 60  # F9 AI keeps off the pc of a model this long at most, until its benchmark ends
FULL_MINUTES = 180  # with the full-context check
REQUEST_TIMEOUT = 4 * 3600.0  # seconds: a whole context of a million tokens takes long to read


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `benchmark` to `commands`."""
    benchmark = commands.add_parser(
        "benchmark",
        parents=[common],
        help="measure chat models of the GPU pcs one after another: speeds, GPU memory, tool calls",
    )
    benchmark.add_argument("models", nargs="+", metavar="MODEL", help="a chat model of the GPU pcs, by its name")
    benchmark.add_argument(
        "--pc",
        help="run every model on this pc, once F9 AI's servers there stopped (default: for each model, the first of "
        "its pcs whose GPU is free)",
    )
    benchmark.add_argument(
        "--full-context",
        action="store_true",
        help="also fill about 90%% of each model's context and check that it finds three codes hidden there: up to an "
        "hour a model",
    )


def main(args: argparse.Namespace, config: Config) -> int:
    """Measure the models of `args` one after another, print the table of results, and return the exit code: 1 when
    one failed, 130 when interrupted.
    """
    models = chat_models(config, args.models)
    hosts = config.make_hosts()
    if args.pc is not None and args.pc not in [host.name for host in hosts]:
        raise ValueError(f"Host '{args.pc}' is not in the config.")
    client = user_client(config)
    if client is None and config.daemon.login_first:
        raise ValueError(f"{LOG_IN} The benchmark reserves the pcs it uses.")
    me = str(client.get("/api/user")["user"]) if client is not None else ""
    results: list[Result] = []
    try:
        for model in models:
            result = Result(model.name)
            results.append(result)
            try:
                measure(config, hosts, model, args, client, me, result)
            except (HostUnavailable, HubError, openai.APIError, httpx.HTTPError) as e:
                result.error = str(e)
                logger.error(f"{model.name}: {e}")
    except KeyboardInterrupt:
        results[-1].error = "interrupted"
        sys.stdout.write(table(results))
        return 130
    sys.stdout.write(table(results))
    return 1 if any(result.error for result in results) else 0


def chat_models(config: Config, names: list[str]) -> list[LocalModel]:
    """Return the models called `names`, which must be chat models of the GPU pcs."""
    models = []
    for name in names:
        model = config.model(name)
        if not isinstance(model, LocalModel) or model.kind != "chat":
            raise ValueError(f"{name} is not a chat model of the GPU pcs, the only kind the benchmark measures.")
        models.append(model)
    return models


def measure(
    config: Config,
    hosts: list[Host],
    model: LocalModel,
    args: argparse.Namespace,
    client: HubClient | None,
    me: str,
    result: Result,
) -> None:
    """Measure `model` into `result` on its pc, reserved meanwhile unless you hold it already, and stop its server."""
    out: dict[str, Any] = client.get("/api/out") if client is not None else {}
    host = pick(hosts, model, args.pc, out, me)
    result.pc = host.name
    measured = copy.copy(model)
    measured.port = PORT
    bench_host = Host(host.config, [measured], config.ssh_options, config.state_dir)
    server = bench_host.servers[model.name]
    held = reserve(client, host.name, out, FULL_MINUTES if args.full_context else RESERVE_MINUTES)
    try:
        server.stop()  # one of yours left on the port, by a benchmark that was killed
        before = free_gpu(bench_host, measured)
        start = time.monotonic()
        server.ensure(before)
        result.load_s = time.monotonic() - start
        result.slots = bench_host.probe().servers[model.name].capacity
        bench = Bench(
            result,
            lambda: ModelClient(server, TASK_TOKENS, model.effort, REQUEST_TIMEOUT, place=stopped),
            lambda: used_since(bench_host, before),
        )
        bench.run(args.full_context)
    finally:
        try:
            server.stop()
        except HostUnavailable as e:
            logger.warning(f"{model.name} may still run on {host.name}: {e}")
        if held is not None and client is not None:
            release(client, held)


def pick(hosts: list[Host], model: LocalModel, pc: str | None, out: dict[str, Any], me: str) -> Host:
    """Return the pc to measure `model` on: `pc` when given, else the first of its pcs whose GPU is free now; never a
    pc that another user reserved or F9 AI's masters took out, by `out`, the pcs out now as the daemon gives them.
    """
    if pc is not None:
        for host in hosts:
            if host.name == pc:
                if not open_to(out, pc, model.name, me):
                    raise HostUnavailable(f"{why_out(out, pc, model.name)}.")
                return host
    candidates = []
    for name in model.hosts:
        for host in hosts:
            if host.name == name:
                candidates.append(host)
    for host, state in zip(candidates, probe_all(candidates), strict=True):
        free = state.rank(model, host.settings.max_gpu_used_mib) == STARTABLE
        if free and open_to(out, host.name, model.name, me):
            return host
    raise HostUnavailable(
        f"No pc of {model.name} has a free GPU now: name one with --pc, and the benchmark waits for it."
    )


def open_to(out: dict[str, Any], pc: str, model: str, me: str) -> bool:
    """Return whether the benchmark may use pc `pc` for `model`, by `out`: you reserved it, or no one is in its way."""
    held = (out.get("reserved") or {}).get(pc)
    if held:
        return str(held["user"]) == me
    return not taken_out(out.get("out") or {}, pc, model)


def reserve(client: HubClient | None, pc: str, out: dict[str, Any], minutes: int) -> str | None:
    """Reserve pc `pc` for `minutes`, which stops F9 AI's servers there and keeps F9 AI off it, and return the id of the
    reservation; None without a login, or when you hold the pc already: that reservation stays as it is.
    """
    if client is None or (out.get("reserved") or {}).get(pc):
        return None
    found = client.post("/api/reservations", {"pc": pc, "minutes": minutes})
    logger.info(f"Reserved {pc} for the benchmark, for {minutes} minutes at most")
    return str(found["reservation"]["id"])


def release(client: HubClient, ident: str) -> None:
    """Release reservation `ident`: the pc is F9 AI's again."""
    try:
        client.post("/api/reservations/release", {"id": ident})
    except HubError as e:
        logger.warning(f"The benchmark's reservation stays until it ends: {e}")


def free_gpu(host: Host, model: LocalModel) -> HostState:
    """Return the state of `host` once its GPU is free for `model`, as F9 AI's servers there stop for the reservation;
    raise HostUnavailable when it is not within the startup timeout, or when the pc does not answer.
    """
    max_used = host.settings.max_gpu_used_mib
    deadline = time.monotonic() + host.settings.startup_timeout
    while True:
        state = host.probe()
        if state.error is not None:
            raise HostUnavailable(f"{host.name} is unreachable: {state.error}")
        if state.rank(model, max_used) == STARTABLE:
            return state
        if time.monotonic() > deadline:
            raise HostUnavailable(f"{host.name} cannot start {model.name}: {state.why_not(model, max_used)}.")
        logger.info(f"Waiting for the GPU of {host.name}: {state.describe(max_used)}")
        time.sleep(PROBE_EVERY)


def used_since(host: Host, before: HostState) -> int | None:
    """Return the GPU memory used on `host` now more than at `before`: what the benchmark's server takes. None when
    the pc does not answer.
    """
    state = host.probe()
    if state.error is not None:
        return None
    return state.gpu_used_mib - before.gpu_used_mib


def stopped(server: Server) -> Server:
    """Raise HostUnavailable: the benchmark measures a server as it runs, and does not start one that stopped again."""
    raise HostUnavailable(f"{server.name} stopped on {server.host.name}: {server.log_tail(3)}")
