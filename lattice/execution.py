"""Running code: the most dangerous capability an agent can have, so it is narrow, bounded and opt-in.

What this module gives the agent
    run_command("python -m pytest -q")      run the tests
    run_command("python tools/build.py")    run a script that exists in the workspace
and what it gives YOU
    RunCommand(...) / RunTests(...)         verification checks: "the tests really pass", decided by code

Rules (each one is tested):
  * No shell. The command is split into arguments and run directly, so `;`, `&&`, `|` and `>` mean nothing.
  * Allowlist only: `python <script.py> ...`, `python -m pytest ...`, `python -m unittest ...`.
    Never `python -c`, never `-m pip`, never any other program.
  * Every path argument must stay inside the workspace folder.
  * Runs with the workspace as its working directory, no stdin, a time limit, and a cap on output.
  * The environment is scrubbed: your API keys and other variables are NOT passed to the program.
  * By default each command needs approval (default deny, like the privacy gateway).

HONEST LIMIT -- read this before selling or exposing it:
  An allowlist controls WHICH command starts. It cannot control what the Python code does once it runs: a script
  the model wrote can read any file your user account can read and use the network. The scrubbed environment and
  the workspace folder are not a sandbox. For anything you do not fully trust, use DockerRunner (no network,
  limited memory/CPU, only the workspace mounted) or another OS-level sandbox. For your own projects on your own
  machine, keep approval switched on and read each command before you say yes.
"""
from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from .tools import Tool, ToolError, Workspace
from .verify import CheckResult

ALLOWED_PROGRAMS = {"python", "python3", "py"}
ALLOWED_MODULES = {"pytest", "unittest"}
BLOCKED_OPTIONS = {"-p", "-c", "-o", "--rootdir", "--confcutdir", "--override-ini", "--import-mode"}
SAFE_ENV_KEYS = {  # the only variables a child program sees (enough for Python to start on Windows and Linux)
    "PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "LANG", "LC_ALL", "VIRTUAL_ENV",
}
DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_OUTPUT = 20_000


def scrubbed_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in SAFE_ENV_KEYS}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


@dataclass(frozen=True)
class RunResult:
    exit_code: int | None        # None if it was killed (timeout)
    output: str                  # stdout and stderr together, capped
    timed_out: bool = False
    truncated: bool = False


class Runner(Protocol):
    def run(self, argv: list[str], ws: Workspace, timeout: float, max_output: int) -> RunResult: ...


# ---- the allowlist -------------------------------------------------------------------------------
def _looks_like_path(s: str) -> bool:
    return "/" in s or s.endswith(".py") or s in {".", ".."}


def _check_path(ws: Workspace, value: str) -> None:
    value = value.split("::", 1)[0]              # pytest node ids: file.py::test_name
    if value and _looks_like_path(value):
        ws.resolve(value)                        # raises ToolError if it escapes the workspace


def parse_command(command: str, ws: Workspace) -> list[str]:
    """Turn the model's text into a safe argv, or raise ToolError saying exactly why not."""
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command must be a non-empty string")
    if len(command) > 500 or any(ord(c) < 32 for c in command):
        raise ToolError("command is too long or contains control characters")
    try:
        parts = shlex.split(command.replace("\\", "/"))     # forward slashes work on every OS
    except ValueError:
        raise ToolError("could not parse the command (unbalanced quotes?)") from None
    if not parts:
        raise ToolError("command must not be empty")
    if parts[0] not in ALLOWED_PROGRAMS:
        raise ToolError("only 'python' commands are allowed: 'python script.py', 'python -m pytest', 'python -m unittest'")
    rest = parts[1:]
    if not rest:
        raise ToolError("give a script or -m pytest / -m unittest")

    if rest[0] == "-m":
        if len(rest) < 2 or rest[1] not in ALLOWED_MODULES:
            raise ToolError(f"only these modules may run: {sorted(ALLOWED_MODULES)}")
        head, args = ["-m", rest[1]], rest[2:]
        if rest[1] == "pytest":
            head += ["-p", "no:cacheprovider"]              # do not litter the workspace with .pytest_cache
    elif rest[0].startswith("-"):
        raise ToolError("python options such as -c are not allowed")
    else:
        script = ws.resolve(rest[0])
        if script.suffix != ".py" or not script.is_file():
            raise ToolError(f"no such Python script in the workspace: {rest[0]}")
        head, args = [rest[0]], rest[1:]

    for a in args:
        name = a.split("=", 1)[0]
        if name in BLOCKED_OPTIONS:
            raise ToolError(f"option {name} is not allowed")
        value = a.split("=", 1)[1] if a.startswith("-") and "=" in a else (None if a.startswith("-") else a)
        if value is not None:
            _check_path(ws, value)
    return [sys.executable, *head, *args]


# ---- runners -----------------------------------------------------------------------------------
def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=10)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        proc.kill()


class LocalRunner:
    """Runs the program as an ordinary child process of this one. NOT a sandbox (see the module docstring)."""

    def run(self, argv: list[str], ws: Workspace, timeout: float, max_output: int) -> RunResult:
        kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        proc = subprocess.Popen(
            argv, cwd=str(ws.root), env=scrubbed_env(), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw,
        )
        chunks: list[bytes] = []
        state = {"size": 0, "truncated": False}

        def drain() -> None:          # keeps reading so the program never blocks, but stores only `max_output` bytes
            for block in iter(lambda: proc.stdout.read(4096), b""):
                room = max_output - state["size"]
                if room > 0:
                    chunks.append(block[:room])
                    state["size"] += len(block[:room])
                if len(block) > room:
                    state["truncated"] = True

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
            proc.wait()
        reader.join(timeout=5)
        text = b"".join(chunks).decode("utf-8", errors="replace")
        text = re.sub(r"\r+\n", "\n", text).replace("\r", "\n")    # Windows line endings garble printed output
        return RunResult(None if timed_out else proc.returncode, text, timed_out, state["truncated"])


def build_docker_argv(argv: list[str], ws: Workspace, image: str, memory: str = "512m", cpus: str = "1") -> list[str]:
    """The `docker run` command that would run `argv` in a locked-down container. Pure function: easy to inspect."""
    inner = ["python", *argv[1:]]                      # the container has its own python
    return [
        "docker", "run", "--rm", "--network", "none", "--memory", memory, "--cpus", cpus, "--pids-limit", "128",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "-v", f"{ws.root}:/work", "-w", "/work", "-e", "PYTHONDONTWRITEBYTECODE=1", image, *inner,
    ]


class DockerRunner:
    """Runs the program inside a container: no network, limited memory/CPU, only the workspace mounted.
    `image` must contain Python and pytest, e.g. built from: FROM python:3.12-slim / RUN pip install pytest.
    NOTE: the command construction is tested; running it needs Docker, which was not available where this was written."""

    def __init__(self, image: str):
        self.image, self._local = image, LocalRunner()

    def run(self, argv: list[str], ws: Workspace, timeout: float, max_output: int) -> RunResult:
        return self._local.run(build_docker_argv(argv, ws, self.image), ws, timeout, max_output)


# ---- the tool the agent calls ---------------------------------------------------------------------
def format_result(r: RunResult) -> str:
    head = f"timed out and was stopped" if r.timed_out else f"exit code {r.exit_code}"
    body = r.output.strip() or "(no output)"
    note = "\n(output was cut off)" if r.truncated else ""
    return f"{head}\n{body}{note}"


def build_run_tools(
    ws: Workspace,
    runner: Runner | None = None,
    approver: Callable[[list[str]], bool] | None = None,
    require_approval: bool = True,
    timeout: float = DEFAULT_TIMEOUT,
    max_output: int = DEFAULT_MAX_OUTPUT,
) -> dict[str, Tool]:
    runner = runner or LocalRunner()

    def run_command(command: str) -> str:
        argv = parse_command(command, ws)
        if require_approval:
            try:
                ok = bool(approver(argv)) if approver else False        # no approver = deny
            except Exception:
                ok = False                                               # approver broke = deny
            if not ok:
                raise ToolError("the user did not approve this command")
        return format_result(runner.run(argv, ws, timeout, max_output))

    return {"run_command": Tool(
        "run_command",
        "Run a Python script or the tests inside the project folder. Allowed forms only: 'python script.py', "
        "'python -m pytest -q', 'python -m unittest'. Use forward slashes in paths. args: {command}",
        run_command, mutating=True,
    )}


def console_command_approver(argv: list[str]) -> bool:
    print("\n--- The agent wants to RUN this on your computer ---")
    print("  " + " ".join(shlex.quote(a) for a in argv))
    return input("  Run it? [y/N] ").strip().lower() in {"y", "yes"}


# ---- checks: success decided by running code, not by the model's word ------------------------------
@dataclass(frozen=True)
class RunCommand:
    """Passes when the command exits with `expect_exit`. Written by the developer, so it runs without approval,
    but it uses the same allowlist and limits. On failure the last part of the output goes back to the model so it
    can repair its work (this is output of YOUR tests, not file contents)."""
    command: str
    expect_exit: int = 0
    timeout: float = 60.0
    show_output: bool = True
    runner: Runner | None = None

    @property
    def name(self) -> str:
        return f"command `{self.command}` exits with {self.expect_exit}"

    def run(self, ws: Workspace) -> CheckResult:
        try:
            argv = parse_command(self.command, ws)
        except ToolError as e:
            return CheckResult(self.name, False, f"the command is not allowed: {e}")
        r = (self.runner or LocalRunner()).run(argv, ws, self.timeout, DEFAULT_MAX_OUTPUT)
        if r.timed_out:
            return CheckResult(self.name, False, f"timed out after {self.timeout:g}s")
        if r.exit_code == self.expect_exit:
            return CheckResult(self.name, True)
        tail = r.output.strip()[-1500:] if self.show_output else ""
        return CheckResult(self.name, False, f"exited with {r.exit_code}" + (f"; last output:\n{tail}" if tail else ""))


def RunTests(path: str = "", **kw) -> RunCommand:
    """The tests pass: `python -m pytest -q [path]` exits 0."""
    return RunCommand(f"python -m pytest -q {path}".strip(), **kw)
