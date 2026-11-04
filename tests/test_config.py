from pathlib import Path

import pytest
import yaml

from local_agents.config import DEFAULT_PATH, load_config

MINIMAL = {
    "server": {"binary": "/opt/llama-server", "model": "/m.gguf", "args": ["--model", "{model}", "--port", "{port}"]},
    "hosts": [{"name": "a", "ssh": "a.example"}, {"name": "b", "ssh": "b.example", "server": {"port": 9000}}],
}


def write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def test_repo_config_loads():
    config = load_config(DEFAULT_PATH)
    assert [host.name for host in config.hosts] == ["pc12", "pc13", "pc14", "pc16", "pc17", "pc18"]
    command = config.hosts[0].server.command()
    assert command[:3] == [config.hosts[0].server.binary, "--model", config.hosts[0].server.model]
    assert '{"reasoning_effort":"high"}' in command  # JSON braces survive the placeholder filling
    assert config.state_dir == Path("~/.local/state/local-agents").expanduser()
    assert config.agent.effort == "medium"


def test_defaults_and_host_overrides(tmp_path):
    config = load_config(write(tmp_path, MINIMAL))
    first, second = config.hosts
    assert (first.server.port, second.server.port) == (8080, 9000)
    assert second.server.command() == ["/opt/llama-server", "--model", "/m.gguf", "--port", "9000"]
    assert first.server.model == second.server.model
    assert config.agent.mode == "read"
    assert config.tools.guard is True
    assert config.state_dir == Path("~/.local/state/local-agents").expanduser()


def test_relative_state_dir_is_next_to_the_config(tmp_path):
    config = load_config(write(tmp_path, {**MINIMAL, "state_dir": "state"}))
    assert config.state_dir == tmp_path.resolve() / "state"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"colour": "blue"}, "Unknown key"),
        ({"agent": {"max_step": 3}}, r"Unknown key\(s\) max_step in agent"),
        ({"agent": {"mode": "root"}}, "agent.mode"),
        ({"tools": {"guard": "yes"}}, "tools.guard"),
        ({"hosts": []}, "non-empty list"),
        ({"hosts": [{"name": "a"}]}, r"Invalid hosts\[0\]"),
        ({"hosts": [{"name": "a", "ssh": "x"}, {"name": "a", "ssh": "y"}]}, "appears twice"),
        ({"server": {"binary": "b", "model": "m", "args": []}, "ssh": {"option": []}}, "in ssh"),
        ({"server": {"binary": "b", "model": "m", "args": "--jinja"}}, "server.args must be a list"),
        ({"server": {"binary": "b", "model": "m", "args": [], "idle_timeout": 0}}, "idle_timeout must be positive"),
    ],
)
def test_invalid_configs_are_rejected(tmp_path, change, message):
    with pytest.raises(ValueError, match=message):
        load_config(write(tmp_path, {**MINIMAL, **change}))
