"""`f9-swarm chat`, Claude Code's terminal on a model of the swarm, `f9-swarm endpoint`, the endpoint of your runner
for your editor, and a run on a pledge of Claude: the swarm's resources used the classical way, without a board.
"""

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NoReturn

from f9_swarm.agents.claude import ClaudeModel
from f9_swarm.agents.runs import Run
from f9_swarm.cern.gateway import CernModel
from f9_swarm.compute.hosts import LocalModel
from f9_swarm.config import Config, Model
from f9_swarm.log import logger
from f9_swarm.swarm.client import HubClient, HubError
from f9_swarm.swarm.copies import patched_files, repo_root
from f9_swarm.swarm.endpoint import AGENT, chat_models, default_model, endpoint_env, endpoint_of, window
from f9_swarm.swarm.resources import fetch_patch, start_subagent, user_client
from f9_swarm.swarm.runner import claude_login

LOG_IN = (
    "Log in first, with `f9-swarm login`: it sets your pledge and starts your runner, and the swarm then shares its "
    "models, yours among them, fairly."
)
NOTE = (
    "You run in f9-swarm chat, on {model}, a model of the F9 swarm of the F9 group, in place of Claude. The f9-swarm "
    "tools give you the group's shared sources, its knowledge base and arXiv, and ATLAS Search when the user added "
    "it, and agents on the swarm's other models: start several with start_agent to work side by side, wait for them "
    "with agent_status, and check what they report. Your own subagents run on the swarm's models too."
)
NO_CLAUDE = (
    "Claude in the chat runs on your own Claude Code login, and this machine has none: run `claude`, then /login, or "
    "pick a local or CERN model. A Claude login serves Claude Code alone, so no pledge serves your chat; the chat's "
    "agents on Claude do come from the pledges, as a board's do: start them with start_agent."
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
VSCODE = "F9 Swarm"  # the provider of the swarm's models in VS Code's chatLanguageModels.json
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


def add_commands(subcommands: Any, common: argparse.ArgumentParser) -> None:
    """Add `chat` and `endpoint` to the command line."""
    chat = subcommands.add_parser(
        "chat",
        parents=[common],
        help="Claude Code's terminal on a model of the swarm, local, CERN or Claude, with its shared sources and agents",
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
        help="show your runner's endpoint of the swarm's models, and how your editor uses it",
    )
    endpoint.add_argument(
        "--show-key", action="store_true", help="print its key too, for a program of another user, which needs it"
    )
    endpoint.add_argument(
        "--vscode",
        nargs="?",
        const=str(VSCODE_HERE),
        metavar="PATH",
        help="add the swarm's models to VS Code's own chat: its chatLanguageModels.json, or the User folder that holds "
        f"it, at PATH (default: {VSCODE_HERE}, when VS Code runs here)",
    )
    endpoint.add_argument(
        "--json", action="store_true", help="print the swarm's models for VS Code's chatLanguageModels.json, to paste"
    )
    endpoint.add_argument(
        "--tools",
        nargs="?",
        const=str(COPILOT_MCP),
        metavar="PATH",
        help="give VS Code's chat connected to this machine the swarm's tools: their server in Copilot's "
        f"mcp-config.json at PATH (default: {COPILOT_MCP})",
    )


def offered(config: Config) -> list[Model]:
    """Return the models a chat may run on: those of the endpoint, local and of CERN, then Claude's."""
    claude = [model for model in config.models.values() if isinstance(model, ClaudeModel)]
    return [*chat_models(config), *claude]


def model_line(model: Model) -> str:
    """Return a model as the list of `chat` shows it."""
    if isinstance(model, LocalModel):
        return f"{model.name}: local, free, on the GPU pcs of the F9 group"
    if isinstance(model, CernModel):
        return f"{model.name}: CERN AI Gateway, free; what you write goes to CERN"
    assert isinstance(model, ClaudeModel)  # noqa: S101  the models of a chat are of these three kinds
    return f"{model.name}: Claude, on your own Claude login: costs ${model.input_usd:g}/${model.output_usd:g} per Mtok"


def pick(config: Config) -> str:
    """Return the model the user picks from the list, the endpoint's default by default."""
    models = offered(config)
    first = default_model(config)
    default = models.index(first) + 1 if first in models else 1
    sys.stdout.write("Models of the swarm:\n")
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
    """Write the MCP config of the chat, which gives it the swarm's tools, readable by you alone; return its file."""
    directory = config.state_dir / "chat"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "mcp.json"
    args = ["-m", "f9_swarm.cli.main", "mcp", "--config", str(config_file), "-C", str(workdir)]
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(json.dumps({"mcpServers": {"f9-swarm": {"command": sys.executable, "args": args}}}))
    return path


def chat_command(
    config: Config,
    config_file: Path,
    model: Model,
    small: Model,
    workdir: Path,
    extra: list[str],
    tokens: int | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Return the command line and the environment of Claude Code for a chat on `model`, its quick tasks on `small`:
    on your own Claude login for a Claude model, else on your runner's endpoint, with `tokens` in one request.
    """
    command = shutil.which(config.claude.command)
    if command is None:
        raise ValueError(
            f"Claude Code ({config.claude.command}) is not installed here: f9-swarm chat runs its terminal. Install it "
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
                "Your runner serves the swarm's models to the chat, and it does not run here: start it with "
                "`f9-swarm runner start`."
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
            "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",  # its /model lists the swarm's, from the endpoint
            "ENABLE_TOOL_SEARCH": "false",  # every tool at once: only Anthropic's API loads a tool later
            "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",  # nor the fields of its betas, which the models lack
            # The claude.ai connectors need your claude.ai login, which the endpoint's key stands in for here: off,
            # without Claude Code's warning that they are.
            "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        })  # fmt: skip
        tokens = tokens or window(model)
        if tokens is not None:  # Claude Code knows no window of the swarm's names: it compacts in time with it
            env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(tokens)
        leave = list(NO_ENDPOINT)
        if isinstance(model, LocalModel):  # a request holds few tokens: Claude Code keeps less free, needs fewer
            leave += NOT_LOCAL
            if tokens is not None:
                env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(min(REPLY_TOKENS, tokens // 4))
        argv[1:1] = ["--disallowedTools", *leave]  # before an option, which ends its list
    return [*argv, *[arg for arg in extra if arg != "--"]], env


def chat(args: argparse.Namespace, config: Config, config_file: Path) -> NoReturn:
    """Run Claude Code's terminal on the model of `args`, or the one picked, in place of this process."""
    if user_client(config) is None:
        raise ValueError(LOG_IN)
    name = args.model or pick(config)
    model = config.model(name)
    small = config.model(args.small_model) if args.small_model else model
    workdir = Path(args.workdir or os.getcwd()).expanduser().resolve()
    if not workdir.is_dir():
        raise ValueError(f"The folder {workdir} does not exist.")
    tokens, whence = (args.window, "as you set it") if args.window else served(model, user_client(config))
    argv, env = chat_command(config, config_file, model, small, workdir, args.claude_args, tokens)
    if tokens and not isinstance(model, ClaudeModel):
        sys.stderr.write(
            f"{model.name}: {tokens:,} tokens a request, {whence}; Claude Code compacts before that, and --window "
            "sets it.\n"
        )
    os.chdir(workdir)
    os.execvpe(argv[0], argv, env)  # noqa: S606  Claude Code's terminal, as the user asked


def vscode_provider(config: Config, found: dict[str, Any]) -> dict[str, Any]:
    """Return the swarm's models as a provider of VS Code's own chat, a Custom Endpoint in its chatLanguageModels.json:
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
    """Return the swarm's tools as Copilot's mcp-config.json has a server: `f9-swarm mcp`, by the command that runs
    it here, which reaches the same files on every pc of the group.
    """
    found = shutil.which("f9-swarm")
    command, args = (found, ["mcp"]) if found else (sys.executable, ["-m", "f9_swarm.cli.main", "mcp"])
    return {"type": "local", "command": command, "args": args, "env": {}, "tools": ["*"]}


def write_tools(path: Path) -> Path:
    """Put the swarm's tool server in Copilot's mcp-config.json at `path`, which VS Code's chat connected to this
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
        stale.pop("f9-swarm", None)
        if not stale:
            data.pop("servers")
    data["mcpServers"] = {**(data.get("mcpServers") or {}), "f9-swarm": mcp_server()}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(json.dumps(data, indent=2) + "\n")
    return path


def write_vscode(target: Path, provider: dict[str, Any]) -> Path:
    """Put `provider` in VS Code's chatLanguageModels.json at `target`, or in the User folder `target`, in place of
    an earlier one of the swarm's, the others kept; return the file, yours alone.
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
            "`f9-swarm endpoint --json` prints in the chatLanguageModels.json it opens."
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


def endpoint(args: argparse.Namespace, config: Config) -> int:
    """Print your runner's endpoint and its models, and give them to VS Code's own chat."""
    found = endpoint_of(config)
    if found is None:
        sys.stdout.write(
            "Your runner does not run here, or serves no endpoint: start it with `f9-swarm runner start`.\n"
        )
        return 1
    provider = vscode_provider(config, found)
    if args.json:
        sys.stdout.write(json.dumps(provider, indent=2) + "\n")
        return 0
    if args.tools:
        path = write_tools(Path(args.tools).expanduser())
        sys.stdout.write(
            f"The swarm's tools are in {path}, which VS Code's chat connected to this machine reads: reload VS Code's "
            "window, and MCP: List Servers shows f9-swarm; they show among the chat's tools in its Agent mode.\n"
        )
        return 0
    if args.vscode:
        path = write_vscode(Path(args.vscode).expanduser(), provider)
        sys.stdout.write(
            f"The swarm's models are in VS Code's chat now, from {path}: pick one in its model picker, such as "
            f"{provider['models'][0]['name']}. A reload of VS Code shows them, if it does not yet.\n"
        )
        return 0
    url = f"http://127.0.0.1:{found['port']}"
    names = [model.name for model in chat_models(config)]
    first = default_model(config)
    key = str(found["key"])
    sys.stdout.write(
        f"Your endpoint: {url}, on this machine, for you alone: the swarm's models\n"
        f"  {', '.join(names)}.\n\n"
        "VS Code's own chat, with no other extension and no GitHub account (VS Code 1.122 or later), connected to\n"
        "this machine, such as over Remote-SSH:\n\n"
        "  1. The swarm's models. Run Chat: Manage Language Models, Add Models, Custom Endpoint. It asks for a name:\n"
        f"     F9 Swarm; an API key: any word, such as {ANY_KEY}, as the endpoint knows you by your user here; and the\n"
        "     API type: Chat Completions. In the chatLanguageModels.json it then opens, put in place of its new entry\n"
        "     what this prints:\n"
        "         f9-swarm endpoint --json\n"
        "     They then show in the chat's model picker, such as qwen3.8-27b (F9, local).\n\n"
        "  2. The swarm's tools: its knowledge base, arXiv, ATLAS Search and agents. Run here:\n"
        "         f9-swarm endpoint --tools\n"
        f"     It adds their server to {COPILOT_MCP}, which VS Code's chat connected to this machine\n"
        "     reads, as MCP: Open Remote User Configuration shows. Reload VS Code's window: MCP: List Servers then\n"
        "     shows f9-swarm, and its tools show among the chat's tools in its Agent mode.\n\n"
        f"  If the chat does not reach the endpoint, forward port {found['port']} in VS Code's Ports view. VS Code on\n"
        "  this machine itself: f9-swarm endpoint --vscode writes the models into its settings.\n\n"
        "Claude Code on a model of the swarm, with its tools: f9-swarm chat.\n"
        f"Another assistant of OpenAI's API, such as Continue or Cline: base URL {url}/v1, any key, and a model\n"
        f"above; a request for another model gets {first.name if first else 'none'}.\n"
        + (f"Your key, for a program of another user: {key}\n" if args.show_key else "")
    )
    return 0


def pool_run(config: Config, client: HubClient, run: Run, model: Model, effort: str | None, as_json: bool) -> int:
    """Run the agent of `run` on a pledge of Claude `model`, as a board's agent runs, for you have no Claude login
    here: whole, on the runner of a user who pledges the model, in your fair share, on a copy of its folder. Print
    its report, apply its changes to the folder, and return the exit code of `f9-swarm run`.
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
    if patch is not None:
        top = repo_root(workdir) or workdir
        applied = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch)], cwd=top, capture_output=True, text=True, check=False
        )
        if applied.returncode == 0:
            logger.info(f"Its changes are applied in {top}: {', '.join(patched_files(patch))}")
        else:
            logger.warning(f"Its changes did not apply in {top} ({applied.stderr.strip()[:300]}): they are in {patch}")
    final = str(result.get("final") or "")
    if as_json:
        shown = {**result, "final": final, "patch": str(patch) if patch is not None else ""}
        sys.stdout.write(f"{json.dumps(shown, indent=1, ensure_ascii=False)}\n")
    else:
        sys.stdout.write(f"{final}\n")
    if status == "done":
        return 0
    return 1 if result.get("status") in (None, "", "error") else 2
