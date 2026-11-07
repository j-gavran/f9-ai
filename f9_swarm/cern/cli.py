"""The commands of `f9-swarm cern`: your API key of the CERN AI Gateway, the eduVPN tunnel that reaches it, and a
check of both.
"""

import argparse
import datetime as dt
import getpass
import socket
import sys
import time
from typing import Any

from f9_swarm.cern import gateway, vpn
from f9_swarm.cern.gateway import CernConfig, CernModel, GatewayError
from f9_swarm.config import Config


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `cern` and its subcommands to `commands`."""
    cern = commands.add_parser(
        "cern", parents=[common], help="agents on the CERN AI Gateway: your API key, the eduVPN tunnel, a check"
    )
    actions = cern.add_subparsers(dest="cern_command", required=True, metavar="ACTION")
    key = actions.add_parser("key", help="store your API key of the gateway, read from stdin or typed unseen")
    key.add_argument("--model", help="store the key of this model, which has a key file of its own")
    check = actions.add_parser("check", help="check your key, the tunnel and the gateway, and list your models")
    check.add_argument("--chat", metavar="MODEL", help="also ask this model of the config for one short reply")
    vpn_parser = actions.add_parser("vpn", help="the eduVPN tunnel to CERN, which the gateway needs from outside")
    vpn_parser.add_argument(
        "vpn_command",
        choices=["login", "up", "down", "status"],
        help="login: sign in in a browser, every 12 hours, and start the tunnel; up: start the tunnel; down: stop "
        "it; status: the session and the tunnel",
    )


def main(args: argparse.Namespace, config: Config) -> int:
    """Run `f9-swarm cern` and return its exit code."""
    settings = config.cern
    try:
        if args.cern_command == "key":
            return store_key(settings, cern_model(config, args.model) if args.model else None)
        if args.cern_command == "check":
            return check(settings, config, args.chat)
        if args.vpn_command == "login":
            ends = vpn.login(settings, _print)
            _print(
                f"Signed in: the session ends {_when(ends)}. Renew it any time before, the same way, for 12 hours from then."
            )
            return tunnel_up(settings)
        if args.vpn_command == "up":
            return tunnel_up(settings)
        if args.vpn_command == "down":
            _print("Tunnel stopped." if vpn.down(settings) else "No tunnel ran on this machine.")
            return 0
        return status(settings)
    except GatewayError as e:
        sys.stderr.write(f"{e}\n")
        return 1
    except KeyboardInterrupt:
        return 130


def cern_model(config: Config, name: str) -> CernModel:
    """Return the CERN model of the config called `name`."""
    model = config.model(name)
    if not isinstance(model, CernModel):
        raise GatewayError(f"{name} is not a model of the CERN AI Gateway.")
    return model


def store_key(settings: CernConfig, model: CernModel | None) -> int:
    """Read the API key from stdin, unseen when typed, and keep it in the private folder."""
    path = settings.key_path(model.key_file if model is not None else "")
    if path.parent != settings.private():
        raise GatewayError(f"{path} is outside the private folder {settings.private()}: put the key there yourself.")
    if sys.stdin.isatty():
        key = getpass.getpass(f"API key of the CERN AI Gateway, from {gateway.KEYS_PAGE} (not shown): ")
    else:
        key = sys.stdin.readline()
    key = key.strip()
    if not key or any(char.isspace() for char in key) or not key.isprintable():
        raise GatewayError("That is not an API key: one word, without spaces.")
    vpn.write_private(settings, path.name, f"{key}\n")
    _print(f"Stored in {path}, which only you can read. `f9-swarm cern check` tries it.")
    return 0


def tunnel_up(settings: CernConfig) -> int:
    """Start the tunnel on this machine, unless none is used, and say where it listens."""
    if settings.proxy != "tunnel":
        _print("The cern section uses no eduVPN tunnel (proxy is not `tunnel`): nothing to start.")
        return 0
    state = vpn.up(settings)
    reached = "and the gateway answers" if vpn.reachable(settings) else "but the gateway does not answer yet"
    _print(f"Tunnel up on {_host()}, port {state['port']}, {reached}. It lasts until the session ends.")
    return 0


def status(settings: CernConfig) -> int:
    """Print the eduVPN session and the tunnel of this machine; exit 1 when the gateway cannot be reached."""
    session = vpn.session(settings)
    if session is None:
        _print("session  none: sign in with `f9-swarm cern vpn login`")
    elif float(session["ends"]) <= time.time():
        _print(f"session  over since {_when(float(session['ends']))}: sign in again with `f9-swarm cern vpn login`")
    else:
        left = int(float(session["ends"]) - time.time()) // 60
        _print(f"session  ends {_when(float(session['ends']))}, in {left // 60} h {left % 60} min")
    state = vpn.tunnel(settings)
    if state is None:
        _print(f"tunnel   not running on {_host()}: `f9-swarm cern vpn up`")
    else:
        _print(f"tunnel   running on {_host()}, process {state['pid']}, port {state['port']}")
    reached = vpn.reachable(settings)
    _print(f"gateway  {'answers' if reached else 'does not answer'}")
    return 0 if reached else 1


def check(settings: CernConfig, config: Config, chat: str | None) -> int:
    """Check every key the config's CERN models use, the way to the gateway, and the models each key may use."""
    if settings.proxy == "tunnel":
        status(settings)
    by_key: dict[str, list[CernModel]] = {}
    for model in config.models.values():
        if isinstance(model, CernModel):
            by_key.setdefault(gateway.key_source(settings, model), []).append(model)
    if not by_key:
        by_key[gateway.key_source(settings)] = []
    failed = False
    for where, models in by_key.items():
        try:
            ids = gateway.models(settings, models[0] if models else None)
        except GatewayError as e:
            _print(f"\nkey {where}: {e}")
            failed = True
            continue
        _print(f"\nkey {where}: the gateway offers it {len(ids)} model(s)")
        for found in ids:
            names = [model.name for model in models if model.id == found]
            _print(f"  {found:<32} {', '.join(names)}")
        for model in models:
            if model.id not in ids:
                _print(f"  {model.name}: {model.id} is not among them, so its agents would fail")
                failed = True
    if chat is not None:
        failed = try_chat(settings, cern_model(config, chat)) or failed
    return 1 if failed else 0


def try_chat(settings: CernConfig, model: CernModel) -> bool:
    """Ask `model` for one short reply and print it with what it took; return whether it failed."""
    started = time.monotonic()
    try:
        reply = gateway.CernClient(settings, model, max_tokens=1024).chat(
            [{"role": "user", "content": "Reply with the single word OK."}], []
        )
    except GatewayError as e:
        _print(f"\n{model.name}: {e}")
        return True
    thought = f", {len(reply.reasoning)} characters of reasoning" if reply.reasoning else ""
    _print(
        f"\n{model.name} at effort {model.effort or 'none'}: {reply.content.strip()!r} in {time.monotonic() - started:.1f} s, "
        f"{reply.prompt_tokens} tokens in and {reply.completion_tokens} out{thought}"
    )
    return False


def _when(epoch: float) -> str:
    """Return `epoch` as a local time, with the hours from now."""
    hours = (epoch - time.time()) / 3600
    moment = dt.datetime.fromtimestamp(epoch).astimezone()
    return f"{moment:%Y-%m-%d %H:%M %Z} ({hours:+.1f} h)"


def _host() -> str:
    """Return the name of this machine."""
    return socket.gethostname()


def _print(text: str) -> None:
    sys.stdout.write(f"{text}\n")
