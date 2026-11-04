import json

import pytest

from f9_swarm.cli import main as cli
from f9_swarm.compute import hosts
from f9_swarm.compute.hosts import GpuInfo, HostState, ServerState
from f9_swarm.config import load_config


def test_check_reports_every_host(config_file, monkeypatch, capsys):
    probed = {
        "a": HostState(servers={"m": ServerState(healthy=True)}, gpus=[GpuInfo(0, "RTX", 15, 24564, 0)]),
        "b": HostState(error="ssh failed"),
    }
    monkeypatch.setattr(hosts.Host, "probe", lambda host: probed[host.name])
    path = config_file()

    assert cli.main(["check", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("GPU hosts at ")
    assert "\na (a.example)\n  m              up, not managed by you, 0 of 1 slot(s) in use\n" in out
    assert "\nb (b.example)\n  unreachable    ssh failed\n" in out

    assert cli.main(["check", "--config", str(path), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [(entry["name"], entry["usable"]) for entry in report] == [("a", True), ("b", False)]
    assert report[0]["gpus"][0]["name"] == "RTX"
    assert [server["name"] for server in report[1]["servers"]] == ["m", "small"]


def test_hosts_lists_the_models_of_each_host(config_file, monkeypatch, capsys):
    monkeypatch.setattr(hosts.Host, "probe", lambda host: HostState(error="ssh failed"))
    assert cli.main(["hosts", "--config", str(config_file())]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split()[:3] == ["a", "a.example", "m"]
    assert lines[1].split()[:3] == ["b", "b.example", "m,small"]


def test_effort_comes_from_the_config_unless_given(config_file):
    config = load_config(config_file(agent={"effort": "medium"}))
    assert cli.agent_config(cli.build_parser().parse_args(["run", "task"]), config.agent).effort == "medium"
    assert (
        cli.agent_config(cli.build_parser().parse_args(["run", "--effort", "high", "task"]), config.agent).effort
        == "high"
    )


def test_run_takes_the_local_models_of_a_role(config_file):
    roles = {"worker": {"models": ["claude", "m", "small"]}, "fixer": {"models": ["small"]}}
    config = load_config(config_file(roles=roles))
    parse = cli.build_parser().parse_args
    names = [model.name for model in cli.run_models(parse(["run", "task"]), config, None)]
    assert names == ["m", "small"]  # Claude models cost money, they are used only when named
    assert [model.name for model in cli.run_models(parse(["run", "--role", "fixer", "task"]), config, None)] == [
        "small"
    ]
    assert [model.name for model in cli.run_models(parse(["run", "--model", "claude", "task"]), config, None)] == [
        "claude"
    ]
    with pytest.raises(ValueError, match="Role nope is not one of"):
        cli.run_models(parse(["run", "--role", "nope", "task"]), config, None)
    with pytest.raises(ValueError, match="no role whose kind is work"):
        cli.run_models(parse(["run", "task"]), load_config(config_file()), None)
