from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

# A small config: one local model on hosts a and b, a second one on b only, and a Claude model.
BASE: dict[str, Any] = {
    "server": {"binary": "/opt/llama-server"},
    "models": {
        "m": {
            "family": "f",
            "file": "/m.gguf",
            "port": 8080,
            "hosts": ["a", "b"],
            "args": ["--model", "{model}", "--alias", "{name}", "--port", "{port}"],
        },
        "small": {"family": "g", "file": "/small.gguf", "port": 8081, "hosts": ["b"], "args": [], "vram_mib": 2000},
        "claude": {"backend": "claude", "family": "c", "id": "claude-test", "input_usd": 1.0, "output_usd": 5.0},
    },
    "hosts": [{"name": "a", "ssh": "a.example"}, {"name": "b", "ssh": "b.example"}],
    "agent": {"model": "m"},
}


@pytest.fixture
def config_file(tmp_path: Path) -> Callable[..., Path]:
    """Return a function that writes the base config, with top-level keys replaced, and returns its path."""

    def write(**changes: object) -> Path:
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump({**BASE, "state_dir": str(tmp_path / "state"), **changes}))
        return path

    return write
