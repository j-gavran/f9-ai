import json

import yaml

from local_agents import cli, hosts
from local_agents.config import load_config
from local_agents.hosts import GpuInfo, HostState

CONFIG = {
    "server": {"binary": "/opt/llama-server", "model": "/m.gguf", "args": []},
    "hosts": [{"name": "a", "ssh": "a.example"}, {"name": "b", "ssh": "b.example"}],
}


def test_check_reports_every_host(tmp_path, monkeypatch, capsys):
    probed = {
        "a": HostState(healthy=True, gpus=[GpuInfo(0, "RTX", 15, 24564, 0)]),
        "b": HostState(error="ssh failed"),
    }
    monkeypatch.setattr(hosts.Host, "probe", lambda host: probed[host.name])
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({**CONFIG, "state_dir": str(tmp_path / "state")}))

    assert cli.main(["--config", str(path), "--check"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("GPU hosts at ")
    assert "\na (a.example)\n  server       up, not managed by you, 0 of 1 slot(s) in use\n" in out
    assert "\nb (b.example)\n  unreachable  ssh failed\n" in out

    assert cli.main(["--config", str(path), "--check", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [(entry["name"], entry["usable"]) for entry in report] == [("a", True), ("b", False)]
    assert report[0]["gpus"][0]["name"] == "RTX"


def test_effort_comes_from_the_config_unless_given(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({**CONFIG, "agent": {"effort": "medium"}}))
    config = load_config(path)
    assert cli.agent_config(cli.build_parser().parse_args(["task"]), config.agent).effort == "medium"
    assert cli.agent_config(cli.build_parser().parse_args(["--effort", "high", "task"]), config.agent).effort == "high"


def test_max_steps_is_an_alias_of_max_turns():
    assert cli.build_parser().parse_args(["--max-steps", "7", "task"]).max_turns == 7
    assert cli.build_parser().parse_args(["--max-turns", "9", "task"]).max_turns == 9
