import json
import os
from pathlib import Path

import pytest

from f9_ai.compute import strata_server

ARGS = ["--engine", "/x/strata/engines/strata-one", "--alias", "One-128k-strata",
        "--host", "127.0.0.1", "--port", "8105", "-c", "131072", "--parallel", "1", "--tokenizer", "/m/tokenizer"]  # fmt: skip


def test_llamacpp_s_options_become_the_run_config_and_the_rest_goes_to_the_engine(tmp_path):
    options = strata_server.parse(
        [
            *ARGS,
            "--env",
            "A_GIB=0",
            "--env",
            "B=x=y",
            "--",
            "--model",
            "/m/one-00001-of-00002.gguf",
            "--max-context",
            "{context}",
            "--port",
            "1",
        ]
    )
    config = strata_server.run_config(options, tmp_path)
    engine_args = ["--model", "/m/one-00001-of-00002.gguf", "--max-context", "131072", "--port", "1"]
    assert config["args"] == engine_args and config["user_args"] == engine_args  # Strata keeps those set by hand
    assert config["exe"] == "/x/strata/engines/strata-one" and config["tokenizer"] == "/m/tokenizer"
    assert config["model_name"] == "One-128k-strata" and config["cwd"] == str(tmp_path)
    assert options.port == 8105 and "parallel" not in config
    assert config["env"] == {"A_GIB": "0", "B": "x=y"}
    assert config["log"] == str(tmp_path / "strata-8105.log")
    several = strata_server.parse([*ARGS[:-4], "--parallel", "2", *ARGS[-2:]])
    assert strata_server.run_config(several, tmp_path)["parallel"] == 2


@pytest.mark.parametrize("wrong", [["--metrics"], ["--ctx", "5"]])
def test_an_option_strata_does_not_know_is_refused_before_the_engine_s(wrong, capsys):
    with pytest.raises(SystemExit):
        strata_server.parse([*ARGS, *wrong, "--", "--ctx", "{context}"])
    assert "unrecognized arguments" in capsys.readouterr().err


def test_it_becomes_strata_s_server_with_the_python_next_to_the_engine(tmp_path, monkeypatch):
    engine = tmp_path / "strata/engines/strata-one"
    engine.parent.mkdir(parents=True)
    engine.touch()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "strata-8105.log").write_text("of the engine before")
    started = []
    monkeypatch.setattr(strata_server.os, "execv", lambda path, command: started.append((path, command)))
    monkeypatch.setenv("A_SETTING", "0")
    strata_server.main(["--engine", str(engine), *ARGS[2:], "--env", "A_SETTING=1=2", "--", "--ctx", "{context}"])
    assert os.environ["A_SETTING"] == "1=2"  # the server reads its own settings there
    [(path, command)] = started
    home = tmp_path / "strata"
    assert path == command[0] == str(home / "venv/bin/python") and command[1] == str(home / "terminal/serve/server.py")
    config = Path(command[command.index("--config") + 1])
    assert config == tmp_path / "strata-8105.json" and json.loads(config.read_text())["args"] == ["--ctx", "131072"]
    assert command[command.index("--port") + 1] == "8105" and command[command.index("--host") + 1] == "127.0.0.1"
    assert (tmp_path / "strata-8105.log").read_text() == ""
