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
    assert list(config.roles) == ["dispatcher", "inspector", "moderator", "clerk", "scribe", "lead", "worker"]
    assert (config.crew.admin.models, config.crew.helper.models) == (["opus", "fable"], ["haiku", "sonnet"])
    offers = [(offer.model, offer.effort, offer.agents) for offer in config.crew.models]
    assert offers == [
        ("qwen-27b", None, None), ("gemma-31b", None, None), ("gemma-26b", None, None), ("gemma-e4b", None, None),
        ("haiku", "high", 1), ("opus", "high", 1),
    ]  # every local chat model, and one Haiku and one Opus agent  # fmt: skip
    model = config.model(config.agent.models[0])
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
    assert config.claude.run_usd == 1.0


def test_relative_state_dir_is_next_to_the_config(config_file, tmp_path):
    config = load_config(config_file(state_dir="state"))
    assert config.state_dir == tmp_path.resolve() / "state"


def models(**changes: dict) -> dict:
    result = {}
    for name, entry in BASE["models"].items():
        result[name] = {**entry, **changes.get(name, {})}
    return result


def test_the_crew_file_offers_every_local_model_unless_an_entry_names_it(config_file):
    claude = [{"model": "claude", "effort": "low"}, {"model": "claude", "effort": "high"}]
    crew = {"models": ["local", {"model": "m", "agents": 2}, *claude]}
    config = load_config(config_file(crew=crew))
    offers = [(offer.model, offer.effort, offer.agents) for offer in config.crew.models]
    assert offers == [("small", None, None), ("m", None, 2), ("claude", "low", None), ("claude", "high", None)]
    assert (config.crew.admin, config.crew.helper) == (None, None)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"colour": "blue"}, "Unknown key"),
        ({"agent": {"max_step": 3}}, r"Unknown key\(s\) max_step in agent"),
        ({"agent": {"mode": "root"}}, "agent.mode"),
        ({"agent": {"model": "m"}}, r"Unknown key\(s\) model in agent"),
        ({"roles": {"w": {"models": ["m"]}}}, r"Unknown key\(s\) models in roles.w"),
        ({"roles": {"w": {"kind": "admin"}}}, "roles.w.kind 'admin' is not one of work"),
        ({"roles": {"w": {"rank": "helper"}}}, "roles.w.rank 'helper' is not one of member, staff, lead"),
        ({"roles": {"w": {"mode": "root"}}}, "roles.w.mode 'root'"),
        ({"roles": {"w": {"max_turns": 0}}}, "roles.w: max_turns, task_tokens and task_minutes must be positive"),
        ({"roles": {"all": {}}}, "Role name 'all' must be"),
        ({"roles": {"x y": {}}}, "Role name 'x y' must be"),
        ({"crew": {"agents": []}}, r"Unknown key\(s\) agents at the top of the crew file"),
        ({"crew": {"models": {"m": 1}}}, "models of the crew file must be a list"),
        ({"crew": {"models": ["nope"]}}, r"models\[0\] names nope, which is not in models"),
        ({"crew": {"models": [{"model": "m", "seats": 2}]}}, r"Unknown key\(s\) seats in models\[0\]"),
        ({"crew": {"models": [{"model": "m", "agents": 0}]}}, "allows 0 agents"),
        ({"crew": {"models": [{"model": "m", "effort": "max"}]}}, r"models\[0\].effort 'max' does not suit m"),
        (
            {"crew": {"models": ["claude", {"model": "claude", "effort": "low"}]}},
            "claude is in the crew's models 2 times",
        ),
        (
            {"models": models(small={"kind": "embedding"}), "crew": {"models": ["small"]}},
            "names small, an embedding model, which no agent runs on",
        ),
        ({"crew": {"admin": {"models": ["m"]}}}, "admin runs on Claude models only, and m is not one"),
        ({"crew": {"helper": {"models": []}}}, "models must be a non-empty list"),
        ({"crew": {"helper": {"models": ["claude"], "effort": "huge"}}}, "helper.effort 'huge' does not suit claude"),
        ({"agent": {"models": "m"}}, "agent.models must be a list"),
        ({"agent": {"models": ["claude"]}}, "agent.models names claude, which is not a local chat model"),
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
        ({"claude": {"run_usd": 0}}, "claude.run_usd must be positive"),
    ],
)
def test_invalid_configs_are_rejected(config_file, change, message):
    with pytest.raises(ValueError, match=message):
        load_config(config_file(**change))
