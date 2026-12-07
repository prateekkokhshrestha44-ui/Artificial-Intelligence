import os
import sys
import time

import pytest

from lattice.execution import (LocalRunner, RunCommand, RunTests, build_docker_argv, build_run_tools, parse_command,
                               scrubbed_env)
from lattice.tools import ToolError, Workspace


@pytest.fixture
def ws(tmp_path):
    return Workspace(tmp_path / "w")


def put(ws, rel, text):
    p = ws.root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def run(ws, command, **kw):
    kw.setdefault("require_approval", False)
    return build_run_tools(ws, **kw)["run_command"].fn(command)


# ---- the allowlist -------------------------------------------------------------------------------
def test_script_and_pytest_forms_are_accepted(ws):
    put(ws, "tool.py", "print('hi')")
    assert parse_command("python tool.py", ws)[1:] == ["tool.py"]
    assert parse_command("python -m pytest -q tests/test_a.py::test_x", ws)[1:5] == ["-m", "pytest", "-p", "no:cacheprovider"]
    assert parse_command("python -m unittest -v", ws)[1:3] == ["-m", "unittest"]
    assert parse_command("py tool.py", ws)


@pytest.mark.parametrize("cmd", [
    "", "   ", "ls", "rm -rf .", "curl http://x", "pip install evil", "python", "python -c 'print(1)'", "python -i",
    "python -m pip install x", "python -m http.server", "python -m venv x", "python -m pytest -p evilplugin",
    "python -m pytest --rootdir=/", "python -m pytest -c other.ini", "python nope.py", "python tool.txt",
    "python ../outside.py", "python /etc/passwd", "python -m pytest /etc", "python -m pytest ../..",
    "python -m pytest --rootdir=..", "python 'unclosed", "python tool.py\nrm -rf /", "x" * 600,
])
def test_everything_else_is_refused(ws, cmd):
    put(ws, "tool.py", "print('hi')")
    put(ws, "tool.txt", "x")
    with pytest.raises(ToolError):
        parse_command(cmd, ws)


def test_shell_characters_are_just_arguments_never_a_shell(ws):
    put(ws, "tool.py", "import sys; print(sys.argv[1:])")
    out = run(ws, "python tool.py ; echo pwned && whoami | cat > leaked.txt")
    assert "';'" in out and "pwned" in out          # printed as plain words by the script
    assert not (ws.root / "leaked.txt").exists()


def test_backslash_paths_work_on_windows_style_input(ws):
    put(ws, "sub/tool.py", "print('ok')")
    assert "ok" in run(ws, "python sub\\tool.py")


# ---- running ------------------------------------------------------------------------------------
def test_exit_code_output_and_working_directory(ws):
    put(ws, "t.py", "import os, sys\nprint(os.path.basename(os.getcwd()))\nprint('err', file=sys.stderr)\nsys.exit(3)")
    out = run(ws, "python t.py")
    assert out.startswith("exit code 3") and "w" in out and "err" in out


def test_secrets_in_the_environment_are_not_passed(ws, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "super-secret-value")
    monkeypatch.setenv("ORACLE_API_KEY", "another-secret")
    put(ws, "t.py", "import os\nprint('KEY=', os.environ.get('DEEPSEEK_API_KEY'), os.environ.get('ORACLE_API_KEY'))")
    out = run(ws, "python t.py")
    assert "super-secret-value" not in out and "another-secret" not in out and "None None" in out
    assert "DEEPSEEK_API_KEY" not in scrubbed_env()


def test_timeout_stops_the_program_quickly(ws):
    put(ws, "t.py", "import time\ntime.sleep(60)")
    start = time.time()
    out = run(ws, "python t.py", timeout=1)
    assert "timed out" in out and time.time() - start < 15


def test_child_processes_are_killed_with_the_parent(ws):
    put(ws, "t.py", "import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\ntime.sleep(60)")
    start = time.time()
    assert "timed out" in run(ws, "python t.py", timeout=1)
    assert time.time() - start < 15


def test_huge_output_is_capped_and_does_not_hang(ws):
    put(ws, "t.py", "import sys\nfor _ in range(200):\n    sys.stdout.write('x' * 10000 + '\\n')")
    out = run(ws, "python t.py", max_output=1000)
    assert "cut off" in out and len(out) < 1300


def test_stdin_is_closed_so_input_cannot_hang(ws):
    put(ws, "t.py", "try:\n    input()\nexcept EOFError:\n    print('eof')")
    assert "eof" in run(ws, "python t.py", timeout=10)


# ---- approval ------------------------------------------------------------------------------------
def test_default_is_deny_without_an_approver(ws):
    put(ws, "t.py", "open('made.txt', 'w').write('x')")
    with pytest.raises(ToolError, match="did not approve"):
        run(ws, "python t.py", require_approval=True)
    assert not (ws.root / "made.txt").exists()


def test_approver_sees_the_exact_command_and_can_allow_or_deny(ws):
    put(ws, "t.py", "print('ran')")
    seen = []
    assert "ran" in run(ws, "python t.py", require_approval=True, approver=lambda argv: seen.append(argv) or True)
    assert seen[0][-1] == "t.py"
    with pytest.raises(ToolError):
        run(ws, "python t.py", require_approval=True, approver=lambda argv: False)
    with pytest.raises(ToolError):                      # a crashing approver means deny
        run(ws, "python t.py", require_approval=True, approver=lambda argv: 1 / 0)


def test_refused_commands_never_reach_the_approver(ws):
    asked = []
    with pytest.raises(ToolError):
        run(ws, "rm -rf /", require_approval=True, approver=lambda a: asked.append(a) or True)
    assert asked == []


# ---- checks --------------------------------------------------------------------------------------
GOOD = "def add(a, b):\n    return a + b\n"
BAD = "def add(a, b):\n    return a - b\n"
TEST = "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"


def test_run_tests_check_fails_then_passes_after_the_fix(ws):
    pytest.importorskip("pytest")
    put(ws, "calc.py", BAD)
    put(ws, "test_calc.py", TEST)
    bad = RunTests().run(ws)
    assert not bad.ok and "exited with 1" in bad.detail and "assert" in bad.detail
    put(ws, "calc.py", GOOD)
    assert RunTests().run(ws).ok


def test_check_uses_the_same_allowlist_and_never_crashes(ws):
    r = RunCommand("rm -rf /").run(ws)
    assert not r.ok and "not allowed" in r.detail


def test_check_timeout_and_expected_exit_code(ws):
    put(ws, "t.py", "import time\ntime.sleep(60)")
    assert "timed out" in RunCommand("python t.py", timeout=1).run(ws).detail
    put(ws, "u.py", "import sys\nsys.exit(2)")
    assert RunCommand("python u.py", expect_exit=2).run(ws).ok


def test_check_output_can_be_hidden(ws):
    put(ws, "u.py", "print('secret-looking output')\nraise SystemExit(1)")
    assert "secret-looking" not in RunCommand("python u.py", show_output=False).run(ws).detail


# ---- docker ---------------------------------------------------------------------------------------
def test_docker_command_is_locked_down(ws):
    argv = build_docker_argv([sys.executable, "-m", "pytest", "-q"], ws, "lattice-runner")
    joined = " ".join(argv)
    assert argv[:3] == ["docker", "run", "--rm"] and "--network none" in joined
    assert "--cap-drop ALL" in joined and "no-new-privileges" in joined and "--memory" in joined
    assert argv[-4:] == ["python", "-m", "pytest", "-q"] and "lattice-runner" in argv
    assert sys.executable not in argv                      # the host's python path must not leak into the container


def test_windows_style_line_endings_are_normalised(ws):
    # raw bytes, so Windows does not add its own newline translation to the test input
    put(ws, "t.py", "import sys\nsys.stdout.buffer.write(b'a\\r\\nb\\r\\r\\nc\\rd\\n')")
    out = run(ws, "python t.py")
    assert "\r" not in out and out.endswith("a\nb\nc\nd")
