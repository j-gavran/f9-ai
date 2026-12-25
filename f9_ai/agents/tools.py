"""Tools the model can call. They run on the local machine, against the local filesystem."""

import ast
import contextlib
import fnmatch
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from f9_ai.agents.sandbox import bubblewrap, sandbox_dirs, with_home

MAX_READ_LINES = 5000
COMMAND_TIMEOUT = 60  # seconds for a git or find_module call
SHELL_LOOK = 0.05  # seconds between looks at whether a command's bash ended, while its output is quiet
SHELL_READ = 1 << 20  # bytes of a command's output read at one look, so a flood cannot hold a call past its timeout
GIT_COMMANDS = {
    "status", "diff", "log", "show", "blame", "grep", "ls-files", "ls-tree", "rev-parse", "merge-base", "shortlog",
    "branch", "for-each-ref",
}  # fmt: skip
BRANCH_LISTING = {"-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "-l", "--list"}  # git branch only lists
GIT_REFUSED = ("--output", "-O", "--open-files-in-pager", "--ext-diff")  # write files or run programs
MAX_GREP_FILE = 5_000_000  # bytes, larger files are skipped
DEFAULT_SKIP_DIRS = [
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".tox", ".idea", ".vscode", "build", "dist",
]  # fmt: skip

# A speed bump against obviously destructive or outward-facing commands, not a sandbox. It matches a command
# where one stands, at the start of a line or after ; & | (, never a word of its arguments: `-halt-on-error` of
# pdflatex and `pool.shutdown()` in a script are no power control.
BASH_GUARD = [
    (r"\bgit\s+push\b", "git push"),
    (r"(^|[;&|(\n]\s*)(sudo|su)\b", "privilege escalation"),
    (r"\brm\s+(-[a-zA-Z-]+\s+)*(/|~/?|\$HOME/?|/\*)(\s|$|;|&)", "rm of / or $HOME"),
    (r"\bmkfs\b|\bdd\s+.*\bof=/dev/", "raw disk write"),
    (
        r"(^|[;&|(\n]\s*)(shutdown|reboot|poweroff|halt)(\s+(-\S+|now|\+\d+|\d\d:\d\d))*\s*($|[;&|)\n])",
        "power control",
    ),
    (r"\bsystemctl\s+(-\S+\s+)*(poweroff|reboot|halt|suspend|hibernate)\b", "power control"),
    (r":\(\)\s*\{", "fork bomb"),
    (r"\bfind\s+(/|~/?|\$HOME/?)(\s|$)", "a filesystem-wide find, search a specific directory"),
]

READ_TOOLS = ["read_file", "list_dir", "glob", "grep", "outline", "find_module", "git"]
WRITE_TOOLS = [*READ_TOOLS, "write_file", "edit_file"]
# The modes without bash run commands in a sandbox that changes nothing but their scratch: to check, not to change.
MODE_TOOLS = {
    "none": [], "read": [*READ_TOOLS, "run"], "write": [*WRITE_TOOLS, "run"], "full": [*WRITE_TOOLS, "bash"],
}  # fmt: skip
MODE_DESCRIPTIONS = {
    "none": "no tools, answer from the task text and your own knowledge only.",
    "read": "read-only, you can inspect files, run read-only git commands, and run commands in a sandbox that "
    "changes nothing but its scratch folder, to check or compute something, but you cannot modify anything.",
    "write": "you can read files anywhere and create or edit files inside the working directory, and run commands "
    "in a sandbox that changes nothing but its scratch folder, to check or compute something.",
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
    "outline": (
        "Show the structure of a Python or Markdown file: classes, functions and methods with their signatures and "
        "line ranges, or the headings. Use it before reading a big file, then read only the lines you need.",
        {"path": {"type": "string", "description": "File path, absolute or relative to the working directory"}},
        ["path"],
    ),
    "find_module": (
        "Find where a Python module or package is installed in the project's Python environment, without importing "
        "it. Returns the file path and the installed version. Use it instead of searching the filesystem.",
        {"name": {"type": "string", "description": "Module name, such as 'numpy' or 'torch.nn.functional'"}},
        ["name"],
    ),
    "git": (
        "Run a read-only git command in the working directory: " + ", ".join(sorted(GIT_COMMANDS)) + ". Pass the "
        "subcommand and its arguments as on the command line after 'git', such as 'diff main...HEAD -- src/', "
        "'log --oneline -20', or 'ls-tree -r --name-only BRANCH' for the files of a branch; branch only lists "
        "branches. Put -C DIR first to run it in the repository at DIR instead, such as '-C /path/to/repo log -5'. "
        "Commands that change the repository are refused.",
        {"args": {"type": "string", "description": "Subcommand and arguments"}},
        ["args"],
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
    "run": (
        "Run a bash command in a sandbox, to check or compute something: it sees the system and the work, though not "
        "the home or AFS, writes nothing but its scratch folder $TMPDIR, and reaches the network. Use it to count, "
        "sum or recompute a claim's numbers, run a script or the tests on the files as they are, or fetch a URL, "
        "such as `python3 -c '...'` or `curl -sI URL`. It cannot change the work: a command that writes elsewhere "
        "fails. Starts in the working directory, without stdin, stdout and stderr combined; each call is a fresh "
        "shell. A command still running at the timeout is killed, with every process it started.",
        {
            "command": {"type": "string"},
            "timeout": {"type": "integer", "description": "Seconds, default 120, capped by the harness"},
        },
        ["command"],
    ),
    "bash": (
        "Run a bash command in the working directory, without stdin, stdout and stderr combined. Use it to run "
        "tests, builds, git status or git diff. Each call is a fresh shell and returns when bash ends; a command "
        "still running at the timeout is killed, with every process it started. To leave a long job running, such "
        "as a training, start it in a session of its own with its output in a file: `setsid nohup CMD > LOG 2>&1 &`. "
        "The call returns at once, the job goes on after the call and its timeout, and later calls read LOG and "
        "find the job with ps. When your task ends, its scratch $TMPDIR is deleted, and its worktree if it has one: "
        "a job that runs past the task needs a TMPDIR of its own and its code and output outside both, such as "
        "`TMPDIR=DIR setsid nohup CMD > LOG 2>&1 &`.",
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
    python: str | None = None  # for find_module, None: $VIRTUAL_ENV, then .venv in the working directory, then python3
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
        self.python = None if self.python is None else str(self.python)
        if self.max_output_chars < 1000 or self.max_bash_timeout < 1:
            raise ValueError("tools.max_output_chars must be at least 1000 and tools.max_bash_timeout positive.")


class ToolError(Exception):
    """A tool call failed in a way the model should be told about."""


# Run by find_module in the project's Python. It finds the top-level package without importing it, then
# walks the submodules on disk, so no code of the project or its dependencies runs.
FIND_MODULE = """
import importlib.metadata, importlib.util, json, os, sys
name = sys.argv[1]
top, _, rest = name.partition(".")
spec = importlib.util.find_spec(top)
if spec is None:
    print(json.dumps({"error": f"No module named {top} for {sys.executable}."}))
    raise SystemExit
path = list(spec.submodule_search_locations or [spec.origin])[0]
parts = rest.split(".") if rest else []
for index, part in enumerate(parts):
    if os.path.isdir(os.path.join(path, part)):
        path = os.path.join(path, part)
        continue
    match = None
    if index == len(parts) - 1 and os.path.isdir(path):
        for entry in sorted(os.listdir(path)):
            if entry == part + ".py" or (entry.startswith(part + ".") and entry.endswith((".so", ".pyd"))):
                match = entry
                break
    if match is None:
        print(json.dumps({"error": f"{top} is at {path}, but {name} is not in it."}))
        raise SystemExit
    path = os.path.join(path, match)
if os.path.isdir(path) and os.path.isfile(os.path.join(path, "__init__.py")):
    path = os.path.join(path, "__init__.py")
versions = {}
for dist in importlib.metadata.packages_distributions().get(top, []):
    versions[dist] = importlib.metadata.version(dist)
print(json.dumps({"path": path, "versions": versions, "python": sys.executable}))
"""


def _python_outline(text: str, file: Path) -> list[str]:
    try:
        tree = ast.parse(text, filename=str(file))
    except SyntaxError as e:
        raise ToolError(f"{file} does not parse as Python: {e.msg} on line {e.lineno}.") from e
    lines: list[str] = []
    _outline_body(tree.body, 0, lines)
    return lines


def _outline_body(body: list[ast.stmt], depth: int, lines: list[str]) -> None:
    """Append the classes and functions in `body`, and the methods of the classes, to `lines`."""
    for node in body:
        if isinstance(node, ast.ClassDef):
            bases = ", ".join([*map(ast.unparse, node.bases), *map(ast.unparse, node.keywords)])
            signature = f"class {node.name}({bases})" if bases else f"class {node.name}"
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            keyword = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
            signature = f"{keyword} {node.name}({ast.unparse(node.args)}){returns}"
        else:
            continue
        decorators = "".join(f"@{ast.unparse(decorator)} " for decorator in node.decorator_list)
        signature = f"{decorators}{signature}"
        if len(signature) > 160:
            signature = f"{signature[:157]}..."
        # Start at the first decorator, so that reading from there shows it.
        start = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
        lines.append(f"{start:>6}-{node.end_lineno:<6} {'  ' * depth}{signature}")
        if isinstance(node, ast.ClassDef):
            _outline_body(node.body, depth + 1, lines)


def _markdown_outline(text: str) -> list[str]:
    lines = []
    fenced = False  # headings inside code blocks are not headings
    for number, line in enumerate(text.splitlines(), 1):
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and re.match(r"#{1,6} ", line):
            lines.append(f"{number:>6}  {line}")
    return lines


def truncate(text: str, limit: int) -> str:
    """Keep the head and tail of `text` when it is longer than `limit` chars."""
    if len(text) <= limit:
        return text
    head, tail = text[: limit * 2 // 3], text[-(limit // 3) :]
    return f"{head}\n\n[... {len(text) - len(head) - len(tail)} chars omitted ...]\n\n{tail}"


def pipe_read(pipe: int, most: int = SHELL_READ) -> tuple[bytes, bool]:
    """Read what non-blocking pipe `pipe` holds now, up to `most` bytes, without waiting for more, and return it and
    whether the pipe is still open: whether a process still holds its other end.
    """
    chunks: list[bytes] = []
    size = 0
    while size < most:
        try:
            data = os.read(pipe, min(1 << 16, most - size))
        except BlockingIOError:
            break
        if not data:
            return b"".join(chunks), False
        chunks.append(data)
        size += len(data)
    return b"".join(chunks), True


def wait_reading(process: subprocess.Popen[bytes], timeout: float) -> tuple[bytes, bool]:
    """Read the output of `process`, a bash in a session of its own, until it ends or `timeout` seconds pass, and
    return the output and whether it ended in time; at the timeout, kill it with every process it started.

    A job that bash left running in the background may hold the pipe for hours: once bash ends, what the pipe holds
    is read without waiting for the job, and the pipe is closed.
    """
    stdout = process.stdout
    if stdout is None:
        raise ValueError("A command's output is read from its pipe, which this process lacks.")
    pipe = stdout.fileno()
    os.set_blocking(pipe, False)
    output = bytearray()
    deadline = time.monotonic() + timeout
    held = True  # whether a process holds the pipe's other end
    with stdout:
        while process.poll() is None and (left := deadline - time.monotonic()) > 0:
            if not held:  # bash runs with its output closed or sent elsewhere
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(left)
            elif select.select([pipe], [], [], min(left, SHELL_LOOK))[0]:
                data, held = pipe_read(pipe)
                output += data
        ended = process.poll() is not None
        if not ended:
            with contextlib.suppress(ProcessLookupError):  # its last process ended just now
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        output += pipe_read(pipe)[0]  # what it wrote last
    return bytes(output), ended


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

    def finishes(self, name: str) -> bool:
        """Return whether tool `name` hands the run's report in, which may run even when the final report is due."""
        return False

    def at_end(self, name: str) -> bool:
        """Return whether tool `name` may run when the final report is due: the report, or what the run delivers."""
        return self.finishes(name)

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

    def outline(self, path: str) -> str:
        """Return the classes, functions and methods of a Python file, or the headings of a Markdown file."""
        file = self._path(path)
        if not file.is_file():
            raise ToolError(f"{file} is not a file.")
        text = file.read_text(encoding="utf-8", errors="replace")
        if file.suffix in (".py", ".pyi"):
            lines = _python_outline(text, file)
        elif file.suffix in (".md", ".markdown"):
            lines = _markdown_outline(text)
        else:
            raise ToolError(f"outline reads Python and Markdown files, not {file.name}. Use grep for other files.")
        header = f"{self._show(file)} ({len(text.splitlines())} lines)"
        if not lines:
            return f"{header}: no classes, functions or headings"
        return "\n".join([header, *lines])

    def _python(self) -> str:
        """Return the interpreter of the project's Python environment."""
        if self.config.python is not None:
            return self.config.python
        venv = os.environ.get("VIRTUAL_ENV")
        if venv and Path(venv, "bin", "python").exists():
            return str(Path(venv, "bin", "python"))
        local = self.workdir / ".venv" / "bin" / "python"
        return str(local) if local.exists() else "python3"

    def find_module(self, name: str) -> str:
        """Return where module `name` is installed, and its version."""
        if not re.fullmatch(r"[A-Za-z_][\w.]*", name):
            raise ToolError(f"{name!r} is not a module name.")
        python = self._python()
        try:
            result = subprocess.run(
                [python, "-c", FIND_MODULE, name],
                cwd=self.workdir,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=COMMAND_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ToolError(f"Running {python} failed: {e}.") from e
        if result.returncode != 0 or not result.stdout.strip():
            raise ToolError(f"{python} failed: {result.stderr.strip().splitlines()[-1:] or 'no output'}.")
        found = json.loads(result.stdout.strip().splitlines()[-1])
        if "error" in found:
            raise ToolError(found["error"])
        versions = []
        for dist, version in found["versions"].items():
            versions.append(f"{dist} {version}")
        installed = f"installed as {', '.join(versions)}" if versions else "not from a package distribution"
        return f"{name}: {found['path']}\n{installed}, found with {found['python']}"

    def git(self, args: str) -> str:
        """Run a read-only git command in the working directory and return its exit code and output."""
        try:
            argv = shlex.split(args)
        except ValueError as e:
            raise ToolError(f"Cannot parse the git arguments: {e}.") from e
        place = self.workdir
        while argv and argv[0] == "-C":  # the repository at another directory, as git -C reads it
            if len(argv) < 2:
                raise ToolError("-C needs a directory: -C DIR, then the command.")
            place = place / Path(argv[1]).expanduser()
            if not place.is_dir():
                raise ToolError(f"{place} is not a directory.")
            argv = argv[2:]
        if not argv or argv[0] not in GIT_COMMANDS:
            raise ToolError(f"Only these git commands are allowed: {', '.join(sorted(GIT_COMMANDS))}.")
        for arg in argv[1:]:
            if arg.startswith(GIT_REFUSED):
                raise ToolError(f"The git option {arg} is refused, because it can write files or run programs.")
        if argv[0] == "branch":
            listing = "-l" in argv or "--list" in argv  # then the other arguments are patterns
            for arg in argv[1:]:
                if (arg.startswith("-") and arg not in BRANCH_LISTING) or (not arg.startswith("-") and not listing):
                    raise ToolError("git branch only lists branches here: -a, -r, -v, or --list PATTERN.")
        # No pager, and no index refresh, which `git status` would otherwise write.
        env = {**os.environ, "GIT_PAGER": "cat", "GIT_OPTIONAL_LOCKS": "0", "TERM": "dumb"}
        try:
            result = subprocess.run(
                ["git", "--no-pager", *argv],
                cwd=place,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=COMMAND_TIMEOUT,
                env=env,
            )
        except subprocess.TimeoutExpired as e:
            raise ToolError(f"git {argv[0]} took longer than {COMMAND_TIMEOUT} s.") from e
        output = (result.stdout + result.stderr).decode("utf-8", "replace")
        status = f"[exit code {result.returncode}]"
        return f"{status}\n{output}" if output else status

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
        argv = ["bash", "-c", command]
        writable = sandbox_dirs()
        if writable is not None:
            # A task of another user's subforum: its commands see its work, not the home of the user it runs as.
            scratch = os.environ.get("TMPDIR")
            argv = with_home(argv, scratch)
            argv = bubblewrap(argv, [str(self.workdir), *writable, *([scratch] if scratch else [])])
        return self._shell(argv, command, timeout)

    def run(self, command: str, timeout: int = 120) -> str:
        """Run `command` with bash in a sandbox that writes nothing but the scratch, $TMPDIR, and return its exit code
        and output: the whole system read-only, the home and AFS hidden, the network as it is.
        """
        if shutil.which("bwrap") is None:
            raise ToolError("run needs bubblewrap (bwrap), which this machine lacks: say what you could not check.")
        scratch = os.environ.get("TMPDIR")
        argv = with_home(["bash", "-c", command], scratch)
        argv = bubblewrap(argv, [scratch] if scratch else [], [str(self.workdir)])
        return self._shell(argv, command, timeout)

    def _shell(self, argv: list[str], command: str, timeout: int) -> str:
        """Run `argv`, which runs bash command `command`, in the working directory for at most `timeout` seconds, and
        return its exit code and output.

        It returns when bash ends: a job the command left running in the background goes on, and what the job writes
        after that is lost. At the timeout, bash is killed with every process it started, but one that started a
        session of its own, as `setsid` does.
        """
        timeout = max(1, min(int(timeout), self.config.max_bash_timeout))
        if self.config.guard:
            for pattern, reason in BASH_GUARD:
                if re.search(pattern, command):
                    raise ToolError(f"Command blocked by the harness ({reason}), explain the need in your report.")
        # No bytecode: agents work in repositories that may not ignore it.
        env = {
            **os.environ,
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "TERM": "dumb",
            "NO_COLOR": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        # A new session lets a timeout kill the whole process group, not only bash.
        process = subprocess.Popen(
            argv,
            cwd=self.workdir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        output, ended = wait_reading(process, timeout)
        if ended:
            status = f"[exit code {process.returncode}]"
        else:
            status = f"[timed out after {timeout}s and was killed, with every process it started]"
        text = output.decode("utf-8", "replace")
        return f"{status}\n{text}" if text else status
