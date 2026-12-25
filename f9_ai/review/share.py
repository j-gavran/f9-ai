"""What all the agents of reviews on a pc use of it together, however many they are: at most the part `review.pc_share`
of its memory and its cores, and none of its GPU unless a review may use it. The rest stays its user's.

Each agent starts in SLICE, a slice of its user's systemd, and all it starts stays in there: commands, background jobs,
containers and the sessions of Claude Code. The kernel holds the slice to its memory, files in /tmp counted, and to its
cores: over its memory, it kills a process in the slice, and none outside. It cannot keep a user's process off the GPU,
so the runner looks every few seconds and kills one that may not be there.
"""

import os
import signal
import subprocess
from pathlib import Path

SLICE = "f9reviews.slice"
GPU_SLICE = "f9reviews-gpu.slice"  # of the agents that may use the GPU: inside SLICE, as systemd reads its name
PROCESSES = 4096  # and threads, in SLICE at once
THREADS = 4  # of one program that computes with several, such as numpy: each would take one for every core of the pc
VARIABLES = ("CUDA_VISIBLE_DEVICES", "OMP_NUM_THREADS")  # what `environment` sets for the commands of an agent
LOOK_SECONDS = 2.0  # between two looks at the GPU
SECONDS = 20.0  # that systemd or nvidia-smi may take


def environment(gpu: bool) -> dict[str, str]:
    """Return what the commands of an agent have in their environment: no GPU unless `gpu`, and few threads."""
    env = {"OMP_NUM_THREADS": str(THREADS), "XDG_RUNTIME_DIR": runtime()}
    if not gpu:
        env["CUDA_VISIBLE_DEVICES"] = ""
    return env


def runtime() -> str:
    """Return the folder with the socket of this user's systemd, which a runner started by cron is not told."""
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


def controllers() -> set[str]:
    """Return what the systemd of this user may limit."""
    user = os.getuid()
    found = Path(f"/sys/fs/cgroup/user.slice/user-{user}.slice/user@{user}.service/cgroup.controllers")
    return set(found.read_text().split())


def within(part: float, gpu: bool) -> list[str]:
    """Hold SLICE to `part` of this pc, and return what starts a command in it, before the command. RuntimeError where
    systemd cannot hold it: then no agent of a review runs here.
    """
    try:
        if not {"cpu", "memory", "pids"} <= controllers():
            raise RuntimeError("systemd may not limit memory and cores for a user here")
        memory = int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") * part)
        cores = max(1.0, (os.cpu_count() or 1) * part)
        limits = [
            f"MemoryMax={memory}", "MemorySwapMax=0", f"CPUQuota={cores * 100:.0f}%", f"TasksMax={PROCESSES}",
        ]  # fmt: skip
        subprocess.run(
            ["systemctl", "--user", "set-property", "--runtime", SLICE, *limits], check=True, capture_output=True,
            timeout=SECONDS, env={**os.environ, "XDG_RUNTIME_DIR": runtime()},
        )  # fmt: skip
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"This pc cannot limit what the agents of reviews use: {e}.") from e
    return [
        "systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no",
        "--property=OOMPolicy=continue",  # what goes over dies alone, not the agent that started it
        f"--slice={GPU_SLICE if gpu else SLICE}", "--",
    ]  # fmt: skip


def group_of(pid: int) -> str:
    """Return the control group of process `pid`, "" once it is gone."""
    try:
        return Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return ""


def end(pid: int) -> None:
    """Kill process `pid`, unless it is gone."""
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def keep_off_gpu() -> list[int]:
    """Kill the processes of SLICE on the GPUs of this pc that may not use them, and return them. A program that picks
    a GPU itself finds it, whatever its environment says. No process outside SLICE is touched.
    """
    command = ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"]
    try:
        found = subprocess.run(command, capture_output=True, text=True, timeout=SECONDS, check=True).stdout.split()
    except (OSError, subprocess.SubprocessError):  # a pc without a GPU
        return []
    ended = []
    for pid in map(int, found):
        group = group_of(pid)
        if f"/{SLICE}/" in group and f"/{GPU_SLICE}/" not in group:
            end(pid)
            ended.append(pid)
    return ended
