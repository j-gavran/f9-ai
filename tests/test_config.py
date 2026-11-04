from pathlib import Path

import pytest
import yaml
from conftest import BASE

from f9_swarm.agents.claude import ClaudeModel
from f9_swarm.compute.hosts import LocalModel
from f9_swarm.config import DEFAULT_PATH, load_config


def test_repo_config_loads():
    config = load_config(DEFAULT_PATH)
    assert [host.name for host in config.hosts] == ["pc10", "pc11", "pc12", "pc13", "pc14", "pc16", "pc17", "pc18"]
    served = {}
    for host in config.make_hosts():
        served[host.name] = list(host.servers)
    assert served["pc18"] == ["gemma-26b", "qwen-embed"]
    assert served["pc10"] == ["qwen-embed", "gemma-e4b"]  # the small models fit on the 8 GB cards
    assert [role.kind for role in config.roles.values()][:2] == ["admin", "helper"]
    model = config.model(config.roles["worker"].models[0])
    assert isinstance(model, LocalModel)
    command = model.command(config.hosts[0].server.binary)
    assert command[:3] == [config.hosts[0].server.binary, "--model", model.file]
    assert '{"reasoning_effort":"high"}' in command  # JSON braces survive the placeholder filling
    assert isinstance(config.model("haiku"), ClaudeModel)
    assert config.state_dir == Path("~/.local/state/f9-swarm").expanduser()
    raw = yaml.safe_load(DEFAULT_PATH.read_text())
    assert [name for name, entry in raw["models"].items() if "effort" not in entry] == []  # set for each model
    assert (config.models["qwen-27b"].effort, config.models["gemma-26b"].effort) == ("medium", None)


def test_defaults_and_host_overrides(config_file):
    hosts = [{"name": "a", "ssh": "a.example"}, {"name": "b", "ssh": "b.example", "server": {"python": "python3.12"}}]
    config = load_config(config_file(hosts=hosts))
    first, second = config.hosts
    assert (first.server.python, second.server.python) == ("python3", "python3.12")
    model = config.model("m")
    assert isinstance(model, LocalModel)
    assert model.command("/opt/llama-server") == [
        "/opt/llama-server",
        "--model",
        "/m.gguf",
        "--alias",
        "m",
        "--port",
        "8080",
    ]
    assert (model.kind, model.vram_mib) == ("chat", 0)
    assert config.agent.mode == "read"
    assert config.tools.guard is True
    assert config.claude.budget_usd == 1.0


def test_relative_state_dir_is_next_to_the_config(config_file, tmp_path):
    config = load_config(config_file(state_dir="state"))
    assert config.state_dir == tmp_path.resolve() / "state"


def models(**changes: dict) -> dict:
    result = {}
    for name, entry in BASE["models"].items():
        result[name] = {**entry, **changes.get(name, {})}
    return result


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"colour": "blue"}, "Unknown key"),
        ({"agent": {"max_step": 3}}, r"Unknown key\(s\) max_step in agent"),
        ({"agent": {"mode": "root"}}, "agent.mode"),
        ({"agent": {"model": "m"}}, r"Unknown key\(s\) model in agent"),
        ({"roles": {"w": {"models": ["nope"]}}}, "roles.w.models names nope"),
        ({"roles": {"w": {"models": ["m"], "kind": "admin"}}}, "the admin kind goes with the admin rank"),
        ({"roles": {"w": {"models": ["m"], "rank": "helper"}}}, "the helper kind goes with the helper rank"),
        (
            {
                "roles": {
                    "a": {"models": ["claude"], "rank": "admin", "kind": "admin"},
                    "b": {"models": ["claude"], "rank": "admin", "kind": "admin"},
                }
            },
            "Only one role is the Admin",
        ),
        (
            {
                "roles": {"a": {"models": ["claude"], "rank": "admin", "kind": "admin"}},
                "agents": [{"name": "x", "role": "a"}],
            },
            "the Admin and the helpers are no agents of the crew",
        ),
        ({"roles": {"w": {"models": ["m"]}}, "agents": [{"name": "x", "role": "v"}]}, "plays v, which is not in roles"),
        (
            {"roles": {"w": {"models": ["m"]}}, "agents": [{"name": "x", "role": "w", "models": ["nope"]}]},
            "names model nope",
        ),
        ({"roles": {"w": {"models": ["m"]}}, "agents": [{"name": "x", "role": "w"}] * 2}, "Two agents are called x"),
        ({"roles": {"w": {"models": ["m"]}}, "agents": [{"name": "all", "role": "w"}]}, "Agent name 'all' must be"),
        ({"roles": {"w": {"models": ["m"]}}, "agents": [{"name": "x y", "role": "w"}]}, "Agent name 'x y' must be"),
        ({"roles": {"w": {"models": ["m"]}}, "agents": {"x": "w"}}, "agents must be a list"),
        (
            {"roles": {"a": {"models": ["m"], "rank": "admin", "kind": "admin"}}},
            "roles.a runs on Claude models only, and m is not one",
        ),
        ({"swarm": {"admin_mode": "auto"}}, "swarm.admin_mode 'auto' is not one of headless, manual"),
        ({"swarm": {"admin_wakes_per_hour": 0}}, "admin_wakes_per_hour and admin_items must be positive"),
        ({"tools": {"guard": "yes"}}, "tools.guard"),
        ({"hosts": []}, "non-empty list"),
        ({"hosts": [{"name": "a"}]}, r"Invalid hosts\[0\]"),
        ({"hosts": [{"name": "a", "ssh": "x"}, {"name": "a", "ssh": "y"}]}, "appears twice"),
        ({"ssh": {"option": []}}, "in ssh"),
        ({"server": {"binary": "b", "idle_timeout": 0}}, "idle_timeout must be positive"),
        ({"models": {}}, "at least one model"),
        ({"models": models(m={"args": "--jinja"})}, "args and hosts must be lists"),
        ({"models": models(m={"hosts": ["a", "z"]})}, "names z, which is not in hosts"),
        ({"models": models(small={"port": 8080})}, "both use port 8080 on b"),
        ({"models": models(m={"family": ""})}, "models.m.family must be set"),
        ({"models": models(m={"kind": "vision"})}, "kind 'vision'"),
        ({"models": models(m={"backend": "cloud"})}, "backend 'cloud'"),
        ({"models": models(claude={"id": ""})}, "family and id must be set"),
        ({"models": models(claude={"effort": "huge"})}, "models.claude.effort 'huge' is not one of low, medium"),
        ({"models": models(m={"effort": "max"})}, "models.m.effort 'max' is not one of low, medium, high"),
        ({"agent": {"effort": "medium"}}, r"Unknown key\(s\) effort in agent"),
        (
            {"roles": {"w": {"models": ["m"]}}, "agents": [{"name": "x", "role": "w", "effort": "max"}]},
            "agents.x.effort 'max' does not suit m, which takes low, medium, high",
        ),
        ({"roles": {"w": {"models": ["claude"], "effort": "huge"}}}, "roles.w.effort 'huge' does not suit claude"),
        ({"claude": {"budget_usd": 0}}, "claude.budget_usd must be positive"),
    ],
)
def test_invalid_configs_are_rejected(config_file, change, message):
    with pytest.raises(ValueError, match=message):
        load_config(config_file(**change))
