"""Locations of the model server and of the harness state."""

import os
from pathlib import Path

# Run transcripts and the tunnel pid/log stay in the checkout: local disk, git-ignored.
STATE_DIR = Path(__file__).resolve().parents[2] / ".state"
RUNS_DIR = STATE_DIR / "runs"

SSH_HOST = os.environ.get("LOCAL_AGENT_SSH_HOST", "f9pc12.ijs.si")
REMOTE_PORT = int(os.environ.get("LOCAL_AGENT_REMOTE_PORT", "8080"))
LOCAL_PORT = int(os.environ.get("LOCAL_AGENT_LOCAL_PORT", "18080"))
