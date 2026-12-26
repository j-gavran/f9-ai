#!/usr/bin/env python3
"""Start Strata's server with llama.cpp's options: the `binary` of a model that one of Strata's engines runs.

Strata (https://github.com/Niko1221/Strata) has an engine, a program of its own, for each family of models, and one
server in front of them all, which answers as llama.cpp's does. The server reads its model from a run config: this
writes one from the options and becomes the server, so that a model of Strata is an entry of config.yaml like any
other. Standard library only, as it runs with the Python of the pc.

Usage: strata_server.py --engine PROGRAM --alias NAME --port PORT -c CONTEXT --tokenizer FOLDER
           [--host HOST] [--parallel N] [--env NAME=VALUE ...] -- OPTIONS OF THE ENGINE

The engine is in the `engines` folder of the installation, next to `terminal`, the server, and `venv`, its Python.
What follows `--` goes to the engine, its model's file too, as each engine names its options its own way; {context} in
it becomes the context.
"""

import argparse
import json
import os
import sys
from pathlib import Path


def parse(argv: list[str]) -> argparse.Namespace:
    """Return the options in `argv`, with those of the engine, after the `--`, as `engine_args`."""
    end = argv.index("--") if "--" in argv else len(argv)
    parser = argparse.ArgumentParser(description="Start Strata's server with llama.cpp's options.", allow_abbrev=False)
    parser.add_argument("--engine", type=Path, required=True, help="program of the model's engine")
    parser.add_argument("--alias", "-a", required=True, help="name the server gives the model")
    parser.add_argument("--tokenizer", required=True, help="folder of the model's tokenizer and chat template")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--ctx-size", "-c", type=int, required=True, help="tokens of context of each request")
    parser.add_argument("--parallel", "-np", type=int, default=1, help="requests at once, for an engine that can")
    parser.add_argument("--env", action="append", default=[], help="NAME=VALUE for the server and engine, repeatable")
    options = parser.parse_args(argv[:end])
    options.engine_args = argv[end + 1 :]
    return options


def engine_log(port: int, folder: Path) -> Path:
    """Return the log in `folder` of the engine whose server is on `port`."""
    return folder / f"strata-{port}.log"


def run_config(options: argparse.Namespace, folder: Path) -> dict[str, object]:
    """Return the run config of Strata's server for `options`, its engine working in `folder`."""
    engine_args = []
    for arg in options.engine_args:
        engine_args.append(arg.replace("{context}", str(options.ctx_size)))
    config: dict[str, object] = {
        "exe": str(options.engine),
        "args": engine_args,
        "user_args": engine_args,  # its memory planner leaves alone what is set by hand
        "env": dict(setting.split("=", 1) for setting in options.env),
        "cwd": str(folder),
        "log": str(engine_log(options.port, folder)),  # what the engine says, of which the server repeats a part
        "tokenizer": options.tokenizer,
        "model_name": options.alias,
        "open_browser": False,
    }
    if options.parallel > 1:
        config["parallel"] = options.parallel
    return config


def main(argv: list[str]) -> None:
    """Write the run config in the working folder and become Strata's server."""
    options = parse(argv)
    folder = Path.cwd()
    config = folder / f"strata-{options.port}.json"
    config.write_text(json.dumps(run_config(options, folder), indent=2))
    engine_log(options.port, folder).write_text("")  # Strata's server appends to it
    for setting in options.env:
        name, value = setting.split("=", 1)
        os.environ[name] = value  # the server's own settings are read from its environment, not from the run config
    home = options.engine.resolve().parent.parent
    python = str(home / "venv/bin/python")
    # --offline: it fetches no picture of an address and starts no tool of its own.
    command = [python, str(home / "terminal/serve/server.py"), "--engine", "strata", "--config", str(config),
               "--host", options.host, "--port", str(options.port), "--offline"]  # fmt: skip
    os.execv(python, command)  # noqa: S606  the server of the installation, no shell


if __name__ == "__main__":
    main(sys.argv[1:])
