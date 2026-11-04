"""Tools the model can call. They run on the local machine, against the local filesystem."""

import fnmatch
import json
import os
import re
import signal
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

MAX_READ_LINES = 5000
MAX_GREP_FILE = 5_000_000  # bytes, larger files are skipped
DEFAULT_SKIP_DIRS = [
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".tox", ".idea", ".vscode", "build", "dist",
]  # fmt: skip

# A speed bump against obviously destructive or outward-facing commands, not a sandbox.
BASH_GUARD = [
    (r"\bgit\s+push\b", "git push"),
    (r"(^|[;&|(]\s*)(sudo|su)\b", "privilege escalation"),
    (r"\brm\s+(-[a-zA-Z-]+\s+)*(/|~/?|\$HOME/?|/\*)(\s|$|;|&)", "rm of / or $HOME"),
    (r"\bmkfs\b|\bdd\s+.*\bof=/dev/", "raw disk write"),
    (r"\b(shutdown|reboot|poweroff|halt)\b", "power control"),
    (r":\(\)\s*\{", "fork bomb"),
    (r"\bfind\s+(/|~/?|\$HOME/?)(\s|$)", "a filesystem-wide find, search a specific directory"),
]

READ_TOOLS = ["read_file", "list_dir", "glob", "grep"]
WRITE_TOOLS = [*READ_TOOLS, "write_file", "edit_file"]
MODE_TOOLS = {"none": [], "read": READ_TOOLS, "write": WRITE_TOOLS, "full": [*WRITE_TOOLS, "bash"]}
MODE_DESCRIPTIONS = {
    "none": "no tools, answer from the task text and your own knowledge only.",
    "read": "read-only, you can inspect files but cannot modify anything or run commands.",
    "write": "you can read files anywhere and create or edit files inside the working directory, "
    "but you cannot run commands.",
    "full": "you can read files, create or edit files inside the working directory, and run bash commands. "
    "Do nothing destructive or outward-facing: no git commit or push unless the task says so, no deleting "
    "files you did not create, no installing system packages, no long-running servers.",
}

# name -> (description, JSON schema properties, required arguments)
TOOL_SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "read_file": (
        "Read a text file. Returns numbered lines ('  N<TAB>text'). For big files use offset and limit.",
        {
            "path": {"type": "string", "description": "File path, absolute or relative to the working directory"},
            "offset": {"type": "integer", "description": "First line to show, 1-based (default 1)"},
            "limit": {"type": "integer", "description": "Max lines to show (default 2000)"},
        },
        ["path"],
    ),
    "list_dir": (
        "List a directory. Directories end with '/', files show their size.",
        {"path": {"type": "string", "description": "Directory (default: the working directory)"}},
        [],
    ),
    "glob": (
        "Find files by glob pattern, recursively. A pattern without '/' matches file names anywhere ('*.py'), "
        "with '/' it matches the relative path ('src/**/test_*.py'). Skips .git, node_modules, venvs, build "
        "and dist directories. Search the working directory or a specific directory: a directory above the "
        "working directory, such as /, is refused, and a slow search stops early.",
        {
            "pattern": {"type": "string"},
            "path": {"type": "string", "description": "Directory to search (default: the working directory)"},
        },
        ["pattern"],
    ),
    "grep": (
        "Search file contents with a Python regular expression, recursively. Returns 'path:line: text'. "
        "Skips binary files and .git, node_modules, venv, build and dist directories. Search the working "
        "directory, a specific directory or one file: a directory above the working directory is refused.",
        {
            "pattern": {"type": "string", "description": "Python regex"},
            "path": {"type": "string", "description": "File or directory to search (default: the working directory)"},
            "include": {"type": "string", "description": "Only search files whose name matches this glob, e.g. '*.py'"},
            "ignore_case": {"type": "boolean"},
            "max_results": {"type": "integer", "description": "Default 200"},
        },
        ["pattern"],
    ),
    "write_file": (
        "Create or overwrite a file with the given content, creating parent directories. "
        "Only allowed inside the working directory.",
        {"path": {"type": "string"}, "content": {"type": "string", "description": "Full file content"}},
        ["path", "content"],
    ),
    "edit_file": (
        "Replace an exact string in a file. old_string must match the file text exactly, whitespace included, "
        "and be unique unless replace_all is true. Read the file first. Only allowed inside the working directory.",
        {
            "path": {"type": "string"},
            "old_string": {"type": "string"},
            "new_string": {"type": "string"},
            "replace_all": {"type": "boolean", "description": "Replace every occurrence (default false)"},
        },
        ["path", "old_string", "new_string"],
    ),
    "bash": (
        "Run a bash command in the working directory, without stdin, stdout and stderr combined. Use it to run "
        "tests, builds, git status or git diff. Each call is a fresh shell.",
        {
            "command": {"type": "string"},
            "timeout": {"type": "integer", "description": "Seconds, default 120, capped by the harness"},
        },
        ["command"],
    ),
}


@dataclass
class ToolsConfig:
    """Limits of the tools, from the `tools` section of the config."""

    max_output_chars: int = 30_000  # tool output handed back to the model per call
    max_bash_timeout: int = 900  # seconds
    guard: bool = True  # block obviously destructive bash commands
    search_timeout: float = 15.0  # seconds before glob or grep stops and returns what it found
    skip_dirs: list[str] = field(default_factory=DEFAULT_SKIP_DIRS.copy)  # ignored by glob and grep

    def __post_init__(self) -> None:
        if not isinstance(self.guard, bool):
            raise ValueError(f"tools.guard must be true or false, got {self.guard!r}.")
        if not isinstance(self.skip_dirs, list):
            raise ValueError(f"tools.skip_dirs must be a list, got {self.skip_dirs!r}.")
        self.max_output_chars = int(self.max_output_chars)
        self.max_bash_timeout = int(self.max_bash_timeout)
        self.search_timeout = float(self.search_timeout)
        if self.search_timeout <= 0:
            raise ValueError(f"tools.search_timeout must be positive, got {self.search_timeout}.")
        self.skip_dirs = [str(name) for name in self.skip_dirs]
        if self.max_output_chars < 1000 or self.max_bash_timeout < 1:
            raise ValueError("tools.max_output_chars must be at least 1000 and tools.max_bash_timeout positive.")


class ToolError(Exception):
    """A tool call failed in a way the model should be told about."""


def truncate(text: str, limit: int) -> str:
    """Keep the head and tail of `text` when it is longer than `limit` chars."""
    if len(text) <= limit:
        return text
    head, tail = text[: limit * 2 // 3], text[-(limit // 3) :]
    return f"{head}\n\n[... {len(text) - len(head) - len(tail)} chars omitted ...]\n\n{tail}"


class Tools:
    """The tools of one permission mode. Writes are confined to the working directory."""

    def __init__(
        self, workdir: Path, mode: str, config: ToolsConfig | None = None, allow_outside: bool = False
    ) -> None:
        self.workdir = workdir
        self.names = MODE_TOOLS[mode]
        self.config = config or ToolsConfig()
        self.skip_dirs = set(self.config.skip_dirs)
        self.allow_outside = allow_outside
        self.changed: set[str] = set()

    def schemas(self) -> list[dict[str, Any]]:
        """Return the OpenAI tool definitions of the enabled tools."""
        schemas = []
        for name in self.names:
            description, properties, required = TOOL_SPECS[name]
            parameters = {"type": "object", "properties": properties, "required": required}
            function = {"name": name, "description": description, "parameters": parameters}
            schemas.append({"type": "function", "function": function})
        return schemas

    def call(self, name: str, arguments: str) -> str:
        """Run tool `name` with JSON `arguments` and return its output, or the error, as text."""
        if name not in self.names:
            return f"Error: tool '{name}' is unknown or disabled, available: {', '.join(self.names)}."
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e}): {arguments[:500]}"
        if not isinstance(kwargs, dict):
            return "Error: arguments must be a JSON object."
        try:
            return truncate(getattr(self, name)(**kwargs), self.config.max_output_chars)
        except ToolError as e:
            return f"Error: {e}"
        except Exception as e:  # noqa: BLE001  a failing tool call must not stop the run
            return f"Error: {type(e).__name__}: {e}"

    def _path(self, path: str) -> Path:
        resolved = Path(path).expanduser()
        return resolved if resolved.is_absolute() else self.workdir / resolved

    def _writable(self, path: str) -> Path:
        resolved = self._path(path).resolve()
        if not self.allow_outside and resolved != self.workdir and self.workdir not in resolved.parents:
            raise ToolError(f"{resolved} is outside the working directory {self.workdir}.")
        return resolved

    def _search_root(self, path: str) -> Path:
        """Return the directory to search, refusing one that contains the working directory."""
        base = self._path(path).resolve()
        # A search of /, $HOME or /data0 walks network filesystems such as /afs and /ceph, and never ends.
        if base != self.workdir and self.workdir.is_relative_to(base):
            raise ToolError(
                f"{base} contains the working directory and much more. Search {self.workdir}, a directory "
                "inside it, or another specific directory."
            )
        return base

    def _stopped(self) -> str:
        return f"[search stopped after {self.config.search_timeout:g} s, search a narrower directory]"

    def _show(self, path: Path) -> str:
        if path.is_relative_to(self.workdir):
            return str(path.relative_to(self.workdir))
        return str(path)

    def _walk(self, base: Path) -> Iterator[Path]:
        for root, dirs, files in os.walk(base):
            kept = []
            for name in sorted(dirs):
                if name not in self.skip_dirs and not name.endswith(".egg-info"):
                    kept.append(name)
            dirs[:] = kept  # os.walk only descends into what is left here
            for name in sorted(files):
                yield Path(root) / name

    def read_file(self, path: str, offset: int = 1, limit: int = 2000) -> str:
        """Return lines `offset` to `offset + limit - 1` of a text file, numbered."""
        file = self._path(path)
        if not file.exists():
            raise ToolError(f"{file} does not exist.")
        if file.is_dir():
            raise ToolError(f"{file} is a directory, use list_dir.")
        with file.open("rb") as f:
            if b"\0" in f.read(8192):
                return f"[binary file, {file.stat().st_size} bytes]"
        offset = max(1, int(offset))
        limit = max(1, min(int(limit), MAX_READ_LINES))
        lines = []
        total = 0
        with file.open(encoding="utf-8", errors="replace") as f:
            for number, line in enumerate(f, 1):
                total = number
                if offset <= number < offset + limit:
                    text = line.rstrip("\n")
                    if len(text) > 2000:
                        text = f"{text[:2000]} ...[line truncated]"
                    lines.append(f"{number:6}\t{text}")
        if not lines:
            return f"[file has {total} lines, offset {offset} is past the end]" if total else "[empty file]"
        end = offset + len(lines) - 1
        if offset > 1 or end < total:
            lines.append(f"[showing lines {offset}-{end} of {total}, use offset and limit for more]")
        return "\n".join(lines)

    def list_dir(self, path: str = ".") -> str:
        """Return the entries of a directory, directories first."""
        directory = self._path(path)
        if not directory.is_dir():
            raise ToolError(f"{directory} is not a directory.")
        entries = sorted(directory.iterdir(), key=lambda entry: (not entry.is_dir(), entry.name))
        lines = [f"{directory}:"]
        for entry in entries[:500]:
            if entry.is_dir():
                lines.append(f"{entry.name}/")
                continue
            try:
                lines.append(f"{entry.name}  ({entry.stat().st_size} B)")
            except OSError:  # a broken symlink
                lines.append(f"{entry.name}  (unreadable)")
        if len(entries) > 500:
            lines.append(f"... and {len(entries) - 500} more entries")
        if not entries:
            lines.append("(empty)")
        return "\n".join(lines)

    def glob(self, pattern: str, path: str = ".") -> str:
        """Return the files under `path` that match `pattern`."""
        base = self._search_root(path)
        if not base.is_dir():
            raise ToolError(f"{base} is not a directory.")
        deadline = time.monotonic() + self.config.search_timeout
        matches = []
        for file in self._walk(base):
            if time.monotonic() > deadline:
                matches.append(self._stopped())
                break
            if "/" in pattern:
                matched = PurePosixPath(file.relative_to(base).as_posix()).full_match(pattern)
            else:
                matched = fnmatch.fnmatch(file.name, pattern)
            if matched:
                matches.append(self._show(file))
                if len(matches) == 500:
                    matches.append("[stopped at 500 matches, narrow the pattern]")
                    break
        return "\n".join(matches) if matches else "no matches"

    def grep(
        self,
        pattern: str,
        path: str = ".",
        include: str | None = None,
        ignore_case: bool = False,
        max_results: int = 200,
    ) -> str:
        """Return the lines under `path` that match the regex `pattern`."""
        try:
            regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as e:
            raise ToolError(f"Invalid regex {pattern!r}: {e}.") from e
        base = self._path(path)
        if not base.exists():
            raise ToolError(f"{base} does not exist.")
        files = [base] if base.is_file() else self._walk(self._search_root(path))
        max_results = max(1, int(max_results))
        deadline = time.monotonic() + self.config.search_timeout
        hits = []
        for file in files:
            if time.monotonic() > deadline:
                hits.append(self._stopped())
                break
            if include and not fnmatch.fnmatch(file.name, include):
                continue
            try:
                if file.stat().st_size > MAX_GREP_FILE:
                    continue
                data = file.read_bytes()
            except OSError:  # broken symlinks and unreadable files are skipped
                continue
            if b"\0" in data[:8192]:
                continue
            for number, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
                if regex.search(line):
                    hits.append(f"{self._show(file)}:{number}: {line.strip()[:300]}")
                    if len(hits) == max_results:
                        return "\n".join([*hits, f"[stopped at {max_results} matches]"])
        return "\n".join(hits) if hits else "no matches"

    def write_file(self, path: str, content: str) -> str:
        """Create or overwrite a file inside the working directory."""
        file = self._writable(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        existed = file.exists()
        with file.open("w", encoding="utf-8", newline="") as f:
            f.write(content)
        self.changed.add(str(file))
        return f"{'overwrote' if existed else 'created'} {file} ({content.count(chr(10)) + 1} lines)"

    def edit_file(self, path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        """Replace `old_string` with `new_string` in a file inside the working directory."""
        file = self._writable(path)
        if not file.is_file():
            raise ToolError(f"{file} does not exist.")
        if not old_string:
            raise ToolError("old_string is empty, use write_file to create a file.")
        # newline="" keeps CRLF line endings as they are.
        with file.open(encoding="utf-8", newline="") as f:
            text = f.read()
        count = text.count(old_string)
        if count == 0:
            raise ToolError("old_string was not found, re-read the file and copy the exact text.")
        if count > 1 and not replace_all:
            raise ToolError(f"old_string occurs {count} times, add context to make it unique or set replace_all.")
        text = text.replace(old_string, new_string, -1 if replace_all else 1)
        with file.open("w", encoding="utf-8", newline="") as f:
            f.write(text)
        self.changed.add(str(file))
        return f"edited {file}: replaced {count if replace_all else 1} occurrence(s)"

    def bash(self, command: str, timeout: int = 120) -> str:
        """Run `command` with bash in the working directory and return its exit code and output."""
        timeout = max(1, min(int(timeout), self.config.max_bash_timeout))
        if self.config.guard:
            for pattern, reason in BASH_GUARD:
                if re.search(pattern, command):
                    raise ToolError(f"Command blocked by the harness ({reason}), explain the need in your report.")
        env = {**os.environ, "PAGER": "cat", "GIT_PAGER": "cat", "TERM": "dumb", "NO_COLOR": "1"}
        # A new session lets a timeout kill the whole process group, not only bash.
        process = subprocess.Popen(
            ["bash", "-c", command],
            cwd=self.workdir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        try:
            output, _ = process.communicate(timeout=timeout)
            status = f"[exit code {process.returncode}]"
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            output, _ = process.communicate()
            status = f"[timed out after {timeout}s and was killed]"
        text = output.decode("utf-8", "replace")
        return f"{status}\n{text}" if text else status
