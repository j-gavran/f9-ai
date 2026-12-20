"""`f9-ai chat`, Claude Code's terminal on a model of F9 AI, `f9-ai endpoint`, the endpoint of your runner
for your editor, and a run on a pledge of Claude: F9 AI's resources used the classical way, without a board.
"""

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

from f9_ai.agents.claude import ClaudeModel
from f9_ai.agents.runs import Run
from f9_ai.cern.gateway import CernModel
from f9_ai.compute.hosts import LocalModel
from f9_ai.config import Config, Model
from f9_ai.log import logger
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.copies import give_back
from f9_ai.swarm.endpoint import (
    AGENT,
    ANSWER_WAIT_MS,
    chat_models,
    default_model,
    efforts_of,
    endpoint_env,
    endpoint_of,
    window,
)
from f9_ai.swarm.resources import fetch_patch, start_subagent, user_client
from f9_ai.swarm.runner import claude_login

LOG_IN = (
    "Log in first, with `f9-ai login`: it sets your pledge and starts your runner, and F9 AI then shares its "
    "models, yours among them, fairly."
)
NOTE = (
    "You run in f9-ai chat, on {model}, a model of F9 AI of the F9 group, in place of Claude. The f9-ai "
    "tools give you the group's shared sources, its knowledge base and arXiv, and ATLAS Search when the user added "
    "it, and agents of the F9 group: ask the user how many of which kinds to hire, from what models shows, hire them "
    "with hire_agent to work side by side, wait for them with agent_status, and check what they report. Your own "
    "subagents run on F9 AI's models too."
)
NO_CLAUDE = (
    "Claude in the chat runs on your own Claude Code login, and this machine has none: run `claude`, then /login, or "
    "pick a local or CERN model. A Claude login serves Claude Code alone, so no pledge serves your chat; the chat's "
    "agents on Claude do come from the pledges, as a board's do: hire them with hire_agent."
)
POLL_SECONDS = 5.0  # how often a run on a pledge looks at its agent
# Claude Code's tools that no model of the endpoint runs: Anthropic's own search, on its servers.
NO_ENDPOINT = ("WebSearch",)
# And those of its own background work, cron, worktrees and teams, some 10,000 tokens in every request: on a local
# model, whose request holds few, the chat leaves them out.
NOT_LOCAL = (
    "Monitor", "SendMessage", "Workflow", "ScheduleWakeup", "CronCreate", "CronDelete", "CronList", "EnterWorktree",
    "ExitWorktree", "ReportFindings", "ListAgents", "TaskStop", "NotebookEdit",
)  # fmt: skip
REPLY_TOKENS = 16_384  # the most a reply of a local model takes: Claude Code keeps that much of the window free
VSCODE = "F9 AI"  # the provider of F9 AI's models in VS Code's chatLanguageModels.json
ANY_KEY = "f9"  # the key VS Code asks for: any word, as the endpoint knows you by your user on this machine
VSCODE_FILE = "chatLanguageModels.json"
VSCODE_HERE = Path.home() / ".config" / "Code" / "User"  # VS Code's settings, when it runs on this machine
VSCODE_SERVER = Path.home() / ".vscode-server"  # VS Code's side here, when it runs elsewhere over Remote-SSH
# The MCP servers of VS Code's chat connected to this machine, and of Copilot's other tools here: in Copilot's format.
COPILOT_MCP = Path.home() / ".copilot" / "mcp-config.json"
LAPTOP = {
    "a Mac": "~/Library/Application Support/Code/User/",
    "Windows": "%APPDATA%\\Code\\User\\",
    "Linux": "~/.config/Code/User/",
}  # fmt: skip: where VS Code keeps chatLanguageModels.json on the machine it runs on
DEFAULT_TOKENS = 32_768  # of a model whose args set no context
OPENCODE = "f9"  # the provider of F9 AI's models in opencode's config: they are f9/MODEL there
OPENCODE_BIN = Path.home() / ".opencode" / "bin" / "opencode"  # where opencode's installer puts it, on PATH or not
OPENCODE_FILES = ("opencode.jsonc", "opencode.json")  # its config in its folder, the first when neither is there
OPENCODE_AGENTS = Path("agents") / "f9-ai"  # F9 AI's subagents in opencode's config folder, a folder of its own
# Versions of opencode 1, as opencode's installer tells them, in what --version prints, such as opencode v2.6.4.
OPENCODE_1 = re.compile(r"(?<![\d.])(1\.|0\.[1-9]|0\.0\.[1-9])")
THINKING_OFF = ("off", "none")  # the lowest effort of a model when it thinks not at all at it


def add_commands(subcommands: Any, common: argparse.ArgumentParser) -> None:
    """Add `chat` and `endpoint` to the command line."""
    chat = subcommands.add_parser(
        "chat",
        parents=[common],
        help="Claude Code's terminal on a model of F9 AI, local, CERN or Claude, with its shared sources and agents",
    )
    chat.add_argument("--model", help="the model of the chat (default: you pick it from a list)")
    chat.add_argument(
        "--small-model", help="the model of Claude Code's quick tasks, such as titles (default: the chat's model)"
    )
    chat.add_argument("-C", "--workdir", help="the folder it works in (default: cwd)")
    chat.add_argument(
        "--window",
        type=int,
        help="the tokens of one request of the chat's model, which Claude Code compacts before (default: those of its "
        "servers that run now, else a free GPU's)",
    )
    chat.add_argument("claude_args", nargs=argparse.REMAINDER, help="after --, options passed on to claude")
    endpoint = subcommands.add_parser(
        "endpoint",
        parents=[common],
        help="show your runner's endpoint of F9 AI's models, and how your editor uses it",
    )
    endpoint.add_argument(
        "--show-key", action="store_true", help="print its key too, for a program of another user, which needs it"
    )
    endpoint.add_argument(
        "--vscode",
        nargs="?",
        const=str(VSCODE_HERE),
        metavar="PATH",
        help="add F9 AI's models to VS Code's own chat: its chatLanguageModels.json, or the User folder that holds "
        f"it, at PATH (default: {VSCODE_HERE}, when VS Code runs here)",
    )
    endpoint.add_argument(
        "--json", action="store_true", help="print F9 AI's models for VS Code's chatLanguageModels.json, to paste"
    )
    endpoint.add_argument(
        "--tools",
        nargs="?",
        const=str(COPILOT_MCP),
        metavar="PATH",
        help="give VS Code's chat connected to this machine F9 AI's tools: their server in Copilot's "
        f"mcp-config.json at PATH (default: {COPILOT_MCP})",
    )
    endpoint.add_argument(
        "--opencode",
        action="store_true",
        help="add F9 AI's models and tools to the config of opencode 2 here, ~/.config/opencode/opencode.jsonc, and "
        "a general subagent on each model you pick",
    )


def offered(config: Config, budget: dict[str, int] | None = None) -> list[Model]:
    """Return the models a chat may run on: those of the endpoint, local and of CERN, then Claude's; of them those the
    masters' agent budget, `budget`, turns on, when it is known: a Claude or CERN model it gives agents, a local
    model it does not turn off with 0.
    """
    claude = [model for model in config.models.values() if isinstance(model, ClaudeModel)]
    found = []
    for model in [*chat_models(config), *claude]:
        count = None if budget is None else budget.get(model.name)
        if budget is None or (count is None and isinstance(model, LocalModel)) or (count or 0) > 0:
            found.append(model)
    return found


def budget_of(client: Any) -> dict[str, int] | None:
    """Return the masters' agent budget, as the daemon gives it to `client`; None when it cannot be read."""
    try:
        return dict(client.get("/api/pledge")["budget"])
    except (HubError, KeyError, TypeError):
        return None


def model_line(model: Model) -> str:
    """Return a model as the list of `chat` shows it."""
    if isinstance(model, LocalModel):
        return f"{model.name}: local, free, on the GPU pcs of the F9 group"
    if isinstance(model, CernModel):
        return f"{model.name}: CERN AI Gateway, free; what you write goes to CERN"
    assert isinstance(model, ClaudeModel)  # noqa: S101  the models of a chat are of these three kinds
    return f"{model.name}: Claude, on your own Claude login: costs ${model.input_usd:g}/${model.output_usd:g} per Mtok"


def pick(config: Config, budget: dict[str, int] | None = None) -> str:
    """Return the model the user picks from the list of those the masters' agent budget turns on, the endpoint's
    default by default.
    """
    models = offered(config, budget)
    if not models:
        raise ValueError("The masters' agent budget turns every model off: no chat runs now.")
    first = default_model(config)
    default = models.index(first) + 1 if first in models else 1
    sys.stdout.write("Models of F9 AI:\n")
    for number, model in enumerate(models, 1):
        sys.stdout.write(f"{number:>3}. {model_line(model)}\n")
    answer = input(f"Pick a model [{default}]: ").strip() or str(default)
    if not answer.isdigit() or not 1 <= int(answer) <= len(models):
        raise ValueError(f"Pick a number from 1 to {len(models)}, not {answer!r}.")
    return models[int(answer) - 1].name


def served(model: Model, client: Any) -> tuple[int | None, str]:
    """Return the tokens of one request of `model`, and whence: for a local model, the smallest slot of its servers
    that run now, as the runners last saw the pcs, else the slot a free GPU starts it with; a CERN model's own.
    """
    if not isinstance(model, LocalModel):
        return window(model), "the model's"
    try:
        hosts = client.get("/api/compute") if client is not None else []
    except HubError:
        hosts = []
    sizes = [
        int(slot["n_ctx"])
        for host in hosts for server in host.get("servers") or []
        if server.get("name") == model.name and server.get("healthy")
        for slot in server.get("slots") or [] if slot.get("n_ctx")
    ]  # fmt: skip
    if sizes:
        return min(sizes), "of its servers that run now"
    return window(model, largest=True), "of a free GPU"


def mcp_config(config: Config, config_file: Path, workdir: Path) -> Path:
    """Write the MCP config of the chat, which gives it F9 AI's tools, readable by you alone; return its file."""
    directory = config.state_dir / "chat"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "mcp.json"
    args = ["-m", "f9_ai.cli.main", "mcp", "--config", str(config_file), "-C", str(workdir)]
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(json.dumps({"mcpServers": {"f9-ai": {"command": sys.executable, "args": args}}}))
    return path


def picker(models: Sequence[Model]) -> str:
    """Return Claude Code's settings that make its /model list `models` alone, F9 AI's local and CERN ones, each with
    the efforts it takes: its gateway discovery keeps no model whose name lacks claude.
    """
    rows = []
    for model in models:
        where = (
            "on F9 AI's GPU pcs"
            if isinstance(model, LocalModel)
            else "on the CERN AI Gateway, which gets what you write"
        )
        levels: list[str] = []
        if isinstance(model, CernModel) or (isinstance(model, LocalModel) and model.effort is not None):
            levels = model.efforts
        takes = f"efforts {', '.join(levels)}" if levels else "no effort levels"
        rows.append({"model": model.name, "label": model.name, "description": f"Free, {where}; {takes}"})
    return json.dumps({"modelPicker": {"options": rows, "replaceBuiltInOptions": True}})


def chat_command(
    config: Config,
    config_file: Path,
    model: Model,
    small: Model,
    workdir: Path,
    extra: list[str],
    tokens: int | None = None,
    listed: Sequence[Model] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Return the command line and the environment of Claude Code for a chat on `model`, its quick tasks on `small`:
    on your own Claude login for a Claude model, else on your runner's endpoint, with `tokens` in one request, and
    `listed`, every local and CERN model by default, in its /model.
    """
    command = shutil.which(config.claude.command)
    if command is None:
        raise ValueError(
            f"Claude Code ({config.claude.command}) is not installed here: f9-ai chat runs its terminal. Install it "
            "as docs/start/install.md says."
        )
    note = NOTE.format(model=model.name)
    argv = [command, "--mcp-config", str(mcp_config(config, config_file, workdir)), "--append-system-prompt", note]
    env = dict(os.environ)
    if isinstance(model, ClaudeModel):
        if claude_login(config.claude.command) is not None:
            raise ValueError(NO_CLAUDE)
        argv += ["--model", model.id]  # on your own login
    else:  # through your runner's endpoint: a local or CERN model
        endpoint = endpoint_of(config)
        if endpoint is None:
            raise ValueError(
                "Your runner serves F9 AI's models to the chat, and it does not run here: start it with "
                "`f9-ai runner start`."
            )
        if small not in chat_models(config):
            raise ValueError(f"{small.name} is not a local or CERN model: the quick tasks run on the endpoint too.")
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_CUSTOM_HEADERS"):  # your own Claude's, which would win
            env.pop(name, None)
        env.update(endpoint_env(endpoint))
        env.update({
            "ANTHROPIC_MODEL": model.name,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model.name,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model.name,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": small.name,
            "CLAUDE_CODE_SUBAGENT_MODEL": model.name,
            "ENABLE_TOOL_SEARCH": "false",  # every tool at once: only Anthropic's API loads a tool later
            "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",  # nor the fields of its betas, which the models lack
            # The claude.ai connectors need your claude.ai login, which the endpoint's key stands in for here: off,
            # without Claude Code's warning that they are.
            "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        })  # fmt: skip
        tokens = tokens or window(model)
        if tokens is not None:  # Claude Code knows no window of F9 AI's names: it compacts in time with it
            env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(tokens)
        leave = list(NO_ENDPOINT)
        if isinstance(model, LocalModel):  # a request holds few tokens: Claude Code keeps less free, needs fewer
            leave += NOT_LOCAL
            if tokens is not None:
                env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(min(REPLY_TOKENS, tokens // 4))
        argv[1:1] = ["--disallowedTools", *leave]  # before an option, which ends its list
        argv += ["--settings", picker(chat_models(config) if listed is None else listed)]
    return [*argv, *[arg for arg in extra if arg != "--"]], env


def chat(args: argparse.Namespace, config: Config, config_file: Path) -> NoReturn:
    """Run Claude Code's terminal on the model of `args`, or the one picked, in place of this process."""
    client = user_client(config)
    if client is None:
        raise ValueError(LOG_IN)
    budget = budget_of(client)
    name = args.model or pick(config, budget)
    model = config.model(name)
    if budget is not None and model not in offered(config, budget):
        names = ", ".join(found.name for found in offered(config, budget)) or "none"
        raise ValueError(f"The masters' agent budget turns {name} off: pick one of {names}.")
    small = config.model(args.small_model) if args.small_model else model
    workdir = Path(args.workdir or os.getcwd()).expanduser().resolve()
    if not workdir.is_dir():
        raise ValueError(f"The folder {workdir} does not exist.")
    tokens, whence = (args.window, "as you set it") if args.window else served(model, client)
    listed = [found for found in offered(config, budget) if not isinstance(found, ClaudeModel)]
    argv, env = chat_command(config, config_file, model, small, workdir, args.claude_args, tokens, listed)
    if tokens and not isinstance(model, ClaudeModel):
        sys.stderr.write(
            f"{model.name}: {tokens:,} tokens a request, {whence}; Claude Code compacts before that, and --window "
            "sets it.\n"
        )
    os.chdir(workdir)
    os.execvpe(argv[0], argv, env)  # noqa: S606  Claude Code's terminal, as the user asked


def vscode_provider(config: Config, found: dict[str, Any]) -> dict[str, Any]:
    """Return F9 AI's models as a provider of VS Code's own chat, a Custom Endpoint in its chatLanguageModels.json:
    your runner's endpoint `found`, with OpenAI's API and every tool, each model with the tokens of one request on a
    free GPU, its reply's of them kept apart. Its key is any word: the endpoint knows you by your user here.
    """
    url = f"http://127.0.0.1:{found['port']}/v1/chat/completions"
    models = []
    for model in chat_models(config):
        tokens = window(model, largest=True) or DEFAULT_TOKENS
        reply = min(REPLY_TOKENS, tokens // 4)
        where = "local" if isinstance(model, LocalModel) else "CERN"
        models.append({
            "id": model.name, "name": f"{model.name} (F9, {where})", "url": url, "toolCalling": True, "vision": False,
            "maxInputTokens": tokens - reply, "maxOutputTokens": reply,
        })  # fmt: skip
    return {"name": VSCODE, "vendor": "customendpoint", "apiKey": ANY_KEY, "apiType": "chat-completions",
            "models": models}  # fmt: skip


def mcp_server() -> dict[str, Any]:
    """Return F9 AI's tools as Copilot's mcp-config.json has a server: `f9-ai mcp`, by the command that runs
    it here, which reaches the same files on every pc of the group.
    """
    found = shutil.which("f9-ai")
    command, args = (found, ["mcp"]) if found else (sys.executable, ["-m", "f9_ai.cli.main", "mcp"])
    return {"type": "local", "command": command, "args": args, "env": {}, "tools": ["*"]}


def write_tools(path: Path) -> Path:
    """Put F9 AI's tool server in Copilot's mcp-config.json at `path`, which VS Code's chat connected to this
    machine reads, in place of an earlier one, the other servers kept; return the file.
    """
    data: Any = {}
    if path.is_file() and path.read_text().strip():
        try:
            data = json.loads(path.read_text())
        except ValueError:
            data = None
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object, as Copilot reads it: add the server by hand.")
    stale = data.get("servers")  # VS Code's own format, which Copilot does not read, such as a pasted one
    if isinstance(stale, dict):
        stale.pop("f9-ai", None)
        if not stale:
            data.pop("servers")
    data["mcpServers"] = {**(data.get("mcpServers") or {}), "f9-ai": mcp_server()}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(json.dumps(data, indent=2) + "\n")
    return path


def write_vscode(target: Path, provider: dict[str, Any]) -> Path:
    """Put `provider` in VS Code's chatLanguageModels.json at `target`, or in the User folder `target`, in place of
    an earlier one of F9 AI's, the others kept; return the file, yours alone.
    """
    # A folder, VS Code's User folder; else a file of its own name. Never a file in place of a missing folder.
    path = target / VSCODE_FILE if target.is_dir() or target.suffix != ".json" else target
    if not path.parent.is_dir():
        where = ", ".join(f"on {system} {folder}" for system, folder in LAPTOP.items())
        remote = (
            " Your VS Code runs on another machine, such as your laptop over Remote-SSH: ~/.vscode-server is here."
            if VSCODE_SERVER.is_dir()
            else ""
        )
        raise ValueError(
            f"No folder {path.parent}: VS Code keeps its settings on the machine it runs on ({where}).{remote} In "
            "VS Code, run Chat: Manage Language Models, Add Models, Custom Endpoint, and paste what "
            "`f9-ai endpoint --json` prints in the chatLanguageModels.json it opens."
        )
    entries: Any = []
    if path.is_file() and path.read_text().strip():
        try:
            entries = json.loads(path.read_text())
        except ValueError:
            entries = None
    if not isinstance(entries, list):
        raise ValueError(f"{path} is not a JSON list, as VS Code writes it: add what `--json` prints by hand.")
    entries = [entry for entry in entries if not (isinstance(entry, dict) and entry.get("name") == VSCODE)]
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(json.dumps([*entries, provider], indent=2) + "\n")
    path.chmod(0o600)  # an earlier file too
    return path


def opencode_provider(config: Config, found: dict[str, Any]) -> dict[str, Any]:
    """Return F9 AI's models as a provider of opencode's config: your runner's endpoint `found`, with OpenAI's API,
    each model with the tokens of one request on a free GPU, and the efforts the endpoint takes of it as its variants.
    """
    models = {}
    for model in chat_models(config):
        tokens = window(model, largest=True) or DEFAULT_TOKENS
        where = "local" if isinstance(model, LocalModel) else "CERN"
        reasoning: dict[str, Any] = {"supported": True}
        entry: dict[str, Any] = {
            "name": f"{model.name} (F9, {where})",
            "capabilities": {"tools": True, "input": ["text"], "output": ["text"], "reasoning": reasoning},
            "limit": {"context": tokens, "output": min(REPLY_TOKENS, tokens // 4)},
        }
        efforts = efforts_of(model)
        if efforts and efforts[0] in THINKING_OFF:
            # The endpoint's word for thinking off, at this lowest effort. opencode builds no such variant from
            # the efforts for an OpenAI-compatible provider, so it is its own.
            entry["variants"] = [{"id": "none", "settings": {"reasoningEffort": "none"}}]
            efforts = efforts[1:]
        if efforts:
            reasoning["effort"] = efforts
        models[model.name] = entry
    return {
        "name": "F9 AI",
        "package": "@opencode/ai/providers/openai-compatible",
        # opencode gives up after 5 minutes without the answer's start, and asks again, while a model loads.
        "settings": {
            "baseURL": f"http://127.0.0.1:{found['port']}/v1",
            "apiKey": ANY_KEY,
            "headerTimeout": ANSWER_WAIT_MS,
        },
        # As F9 AI's own agents send them: a turn's reasoning goes back with it, and max_tokens, which every
        # server reads and the endpoint caps for a CERN model.
        "compatibility": {"reasoningField": "reasoning_content", "maxTokensField": "max_tokens"},
        "models": models,
    }


def opencode_says(binary: str, *args: str) -> str:
    """Return what opencode at `binary` prints for `args`, raising when it fails."""
    done = subprocess.run([binary, *args], capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise ValueError(f"`opencode {' '.join(args)}` failed: {(done.stderr or done.stdout).strip()[-300:]}")
    return done.stdout.strip()


def opencode_folder() -> Path:
    """Return the folder of opencode's config, as opencode says, raising unless opencode 2 runs here and has it."""
    found = shutil.which("opencode") or (str(OPENCODE_BIN) if OPENCODE_BIN.is_file() else None)
    if found is None:
        raise ValueError("opencode does not run here: install it, as https://opencode.ai says, then run this again.")
    version = opencode_says(found, "--version")
    if OPENCODE_1.search(version):
        raise ValueError(
            f"This opencode, {version}, is opencode 1, whose config has another shape: update it to opencode 2, as "
            "https://opencode.ai/docs/migrate-v1 says, then run this again."
        )
    folder = Path(opencode_says(found, "debug", "paths", "config"))
    if not folder.is_absolute() or not folder.is_dir():
        raise ValueError(f"opencode has no config folder {folder} yet: start opencode once, then run this again.")
    return folder


def uncommented(text: str) -> str:
    """Return JSONC `text` as JSON: without its comments and trailing commas, its strings as they are."""
    out: list[str] = []
    comma = -1  # where in `out` the last comma is, while only space and comments follow it
    at = 0
    while at < len(text):
        char = text[at]
        if char == '"':
            end = at + 1
            while end < len(text) and text[end] != '"':
                end += 2 if text[end] == "\\" else 1
            out.append(text[at : end + 1])
            comma = -1
            at = end + 1
        elif text.startswith("//", at):
            end = text.find("\n", at)
            at = len(text) if end < 0 else end
        elif text.startswith("/*", at):
            end = text.find("*/", at + 2)
            at = len(text) if end < 0 else end + 2
        else:
            if char in "}]" and comma >= 0:
                out[comma] = ""
            if char == ",":
                comma = len(out)
            elif not char.isspace():
                comma = -1
            out.append(char)
            at += 1
    return "".join(out)


def write_opencode(folder: Path, provider: dict[str, Any]) -> tuple[Path, Path | None]:
    """Put `provider` and F9 AI's tools in opencode's config in `folder`, in place of earlier ones of F9 AI's, the
    rest kept; return the file, and a copy of it as it was when it held what JSON has not, such as comments.
    """
    path = folder / OPENCODE_FILES[0]
    for name in OPENCODE_FILES:
        if (folder / name).is_symlink() or (folder / name).exists():
            path = folder / name
            break
    if path.is_symlink() and not path.exists():
        raise ValueError(f"{path} links to {os.readlink(path)}, which is not there: fix it, then run this again.")
    text = path.read_text() if path.exists() else ""
    plain = uncommented(text)
    try:
        data: Any = json.loads(plain) if plain.strip() else {"$schema": "https://opencode.ai/config.json"}
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ValueError(f"{path} is no JSON object, as opencode reads it: fix it, then run this again.")
    providers = data.setdefault("providers", {})
    mcp = data.setdefault("mcp", {})
    servers = mcp.setdefault("servers", {}) if isinstance(mcp, dict) else None
    if not isinstance(providers, dict) or not isinstance(servers, dict):
        raise ValueError(f"{path} has providers or mcp.servers that are no objects: fix them, then run this again.")
    providers[OPENCODE] = provider
    server = mcp_server()
    servers["f9-ai"] = {"type": "local", "command": [server["command"], *server["args"]]}
    kept = None
    if plain != text:  # comments or trailing commas, which the file loses as plain JSON
        kept = path.with_name(f"{path.name}.bak")
        shutil.copy(path, kept)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(json.dumps(data, indent=2) + "\n")
    return path, kept


def opencode_agent(model: Model) -> str:
    """Return the file of opencode's subagent on `model`: a general agent, with opencode's own prompt and every tool
    but its question to you, as opencode's own general subagent has them.
    """
    where = (
        "a local model of F9 AI on the GPU pcs of the F9 group: free, and what it reads stays on them"
        if isinstance(model, LocalModel)
        else "a model of the CERN AI Gateway through F9 AI: free, and what it reads goes to CERN"
    )
    tokens = window(model, largest=True) or DEFAULT_TOKENS
    description = (
        f"General-purpose agent on {model.name}, {where}. Use it for researching complex questions and executing "
        f"multi-step tasks, and to execute several units of work in parallel. It reads {tokens // 1024}k tokens at once."
    )
    lines = [
        "---",
        f"name: {json.dumps(f'{OPENCODE}-{model.name}')}",  # JSON's strings are YAML's too
        f"description: {json.dumps(description)}",
        "mode: subagent",
        f"model: {json.dumps(f'{OPENCODE}/{model.name}')}",
        "permissions:",
        "  - action: question",
        '    resource: "*"',
        "    effect: deny",
        "---",
    ]
    return "\n".join(lines) + "\n"


def ask_subagents(models: list[Model], current: list[Model]) -> list[Model]:
    """Return the models of `models` you pick in the terminal for opencode's subagents, `current` by default."""
    sys.stdout.write(
        "opencode's subagents on F9 AI's models: each a general agent, which can do all that opencode's own general "
        "subagent can, on one model.\n"
    )
    for number, model in enumerate(models, 1):
        has = ", has one" if model in current else ""
        sys.stdout.write(f"{number:>3}. {model_line(model)}{has}\n")
    default = " ".join(str(models.index(model) + 1) for model in current) or "none"
    try:
        answer = input(f"Which models get one? Numbers such as 1 3, all or none [{default}]: ").strip() or default
    except EOFError:
        return current
    if answer.lower() == "all":
        return models
    if answer.lower() == "none":
        return []
    chosen: list[Model] = []
    for word in answer.replace(",", " ").split():
        if not word.isdigit() or not 1 <= int(word) <= len(models):
            raise ValueError(f"Pick numbers from 1 to {len(models)}, all or none, not {word!r}.")
        if models[int(word) - 1] not in chosen:
            chosen.append(models[int(word) - 1])
    return chosen


def write_opencode_agents(folder: Path, models: list[Model]) -> Path:
    """Put opencode's subagent on each of `models` in F9 AI's folder of them in opencode's config `folder`, in place of
    those it had there; return that folder.
    """
    directory = folder / OPENCODE_AGENTS
    directory.mkdir(parents=True, exist_ok=True)
    names = set()
    for model in models:
        path = directory / f"{model.name}.md"
        path.write_text(opencode_agent(model))
        names.add(path.name)
    for path in directory.glob("*.md"):
        if path.name not in names:
            path.unlink()
    return directory


def endpoint(args: argparse.Namespace, config: Config) -> int:
    """Print your runner's endpoint and its models, and give them to VS Code's own chat or to opencode."""
    found = endpoint_of(config)
    if found is None:
        sys.stdout.write("Your runner does not run here, or serves no endpoint: start it with `f9-ai runner start`.\n")
        return 1
    provider = vscode_provider(config, found)
    if args.json:
        sys.stdout.write(json.dumps(provider, indent=2) + "\n")
        return 0
    if args.tools:
        path = write_tools(Path(args.tools).expanduser())
        sys.stdout.write(
            f"F9 AI's tools are in {path}, which VS Code's chat connected to this machine reads: reload VS Code's "
            "window, and MCP: List Servers shows f9-ai; they show among the chat's tools in its Agent mode.\n"
        )
        return 0
    if args.vscode:
        path = write_vscode(Path(args.vscode).expanduser(), provider)
        sys.stdout.write(
            f"F9 AI's models are in VS Code's chat now, from {path}: pick one in its model picker, such as "
            f"{provider['models'][0]['name']}. A reload of VS Code shows them, if it does not yet.\n"
        )
        return 0
    first = default_model(config)
    if args.opencode:
        folder = opencode_folder()
        models = chat_models(config)
        current = [model for model in models if (folder / OPENCODE_AGENTS / f"{model.name}.md").is_file()]
        chosen = ask_subagents(models, current) if sys.stdin.isatty() else current
        path, kept = write_opencode(folder, opencode_provider(config, found))
        directory = write_opencode_agents(folder, chosen)
        agents = ", ".join(f"{OPENCODE}-{model.name}" for model in chosen)
        sys.stdout.write(
            f"F9 AI's models and tools are in opencode's config now, {path}: in opencode, pick a model with /models, "
            f"such as {OPENCODE}/{first.name if first else 'MODEL'}, or name one in an agent's file. F9 AI's tools "
            "come from its MCP server f9-ai. Run this again when your runner's port changes.\n"
            + (f"The file is plain JSON now: as it was, with its comments, it is in {kept}.\n" if kept else "")
            + (
                f"Subagents on them, in {directory}: {agents}. Ask opencode's agent to hand one work, as to its own "
                "general subagent.\n"
                if chosen
                else f"No subagents on them: run this in a terminal to pick some. They go in {directory}.\n"
            )
        )
        return 0
    url = f"http://127.0.0.1:{found['port']}"
    names = [model.name for model in chat_models(config)]
    key = str(found["key"])
    sys.stdout.write(
        f"Your endpoint: {url}, on this machine, for you alone: F9 AI's models\n"
        f"  {', '.join(names)}.\n\n"
        "VS Code's own chat, with no other extension and no GitHub account (VS Code 1.122 or later), connected to\n"
        "this machine, such as over Remote-SSH:\n\n"
        "  1. F9 AI's models. Run Chat: Manage Language Models, Add Models, Custom Endpoint. It asks for a name:\n"
        f"     F9 AI; an API key: any word, such as {ANY_KEY}, as the endpoint knows you by your user here; and the\n"
        "     API type: Chat Completions. In the chatLanguageModels.json it then opens, put in place of its new entry\n"
        "     what this prints:\n"
        "         f9-ai endpoint --json\n"
        "     They then show in the chat's model picker, such as Qwen4-35B-A3B-96k-2-slots (F9, local).\n\n"
        "  2. F9 AI's tools: its knowledge base, arXiv, ATLAS Search and agents. Run here:\n"
        "         f9-ai endpoint --tools\n"
        f"     It adds their server to {COPILOT_MCP}, which VS Code's chat connected to this machine\n"
        "     reads, as MCP: Open Remote User Configuration shows. Reload VS Code's window: MCP: List Servers then\n"
        "     shows f9-ai, and its tools show among the chat's tools in its Agent mode.\n\n"
        f"  If the chat does not reach the endpoint, forward port {found['port']} in VS Code's Ports view. VS Code on\n"
        "  this machine itself: f9-ai endpoint --vscode writes the models into its settings.\n\n"
        "Claude Code on a model of F9 AI, with its tools: f9-ai chat.\n"
        f"Another assistant of OpenAI's API, such as Continue or Cline: base URL {url}/v1, any key, and a model\n"
        f"above; a request for another model gets {first.name if first else 'none'}.\n"
        "opencode 2 here, with F9 AI's tools: f9-ai endpoint --opencode adds them to its config.\n"
        + (f"Your key, for a program of another user: {key}\n" if args.show_key else "")
    )
    return 0


def pool_run(config: Config, client: HubClient, run: Run, model: Model, effort: str | None, as_json: bool) -> int:
    """Run the agent of `run` on a pledge of Claude `model`, as a board's agent runs, for you have no Claude login
    here: whole, on the runner of a user who pledges the model, in your fair share, on a copy of its folder. Print
    its report, apply its changes to the folder, and return the exit code of `f9-ai run`.
    """
    workdir = Path(run.workdir)
    task = str(run.messages[-1]["content"])
    folder = workdir if run.mode != "none" else None
    agent = start_subagent(config, client, task, model.name, run.mode, folder, effort or "", AGENT)
    logger.info(f"No Claude login of yours here: agent {agent['id']} runs on a pledge of {model.name}")
    status, found = "", agent
    try:
        while True:
            listed = [item for item in client.get("/api/subagents") if item["id"] == agent["id"]]
            if not listed:
                raise HubError(f"The daemon has no agent {agent['id']} any more: it restarted.")
            found = listed[0]
            if found["status"] != status:
                status = str(found["status"])
                runner = f" on the runner of {found['runner']}" if found.get("runner") else ""
                logger.info(f"agent {agent['id']}: {status}{runner}")
            if status not in ("waiting", "running"):
                break
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        with contextlib.suppress(HubError):
            client.post(f"/api/subagents/{agent['id']}/stop", {})
        logger.warning(f"Interrupted: agent {agent['id']} is stopped")
        return 130
    result = dict(found.get("result") or {})
    patch = fetch_patch(config, found)
    given = give_back(Path(str(found["copy"]))) if patch is not None and found.get("copy") else None
    if given is not None and given[0]:
        logger.info(given[1])
    elif given is not None:
        logger.warning(f"{given[1]}: they are in {patch}")
    final = str(result.get("final") or "")
    if as_json:
        shown = {**result, "final": final, "patch": str(patch) if patch is not None else ""}
        sys.stdout.write(f"{json.dumps(shown, indent=1, ensure_ascii=False)}\n")
    else:
        sys.stdout.write(f"{final}\n")
    if status == "done":
        return 0
    return 1 if result.get("status") in (None, "", "error") else 2
