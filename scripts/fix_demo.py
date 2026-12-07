"""A local model fixes failing tests by RUNNING them. You approve every command; the tests decide success.

Usage (from the repo root):  python scripts/fix_demo.py [--model NAME] [--cpu] [--yes]

  --yes   approve every allowed command automatically (still limited by the allowlist, timeout and scrubbed
          environment). Without it you see each command and answer y/N.

The workspace gets a buggy calc.py and a test file. Success is NOT the model saying "done": the checks run the
tests themselves, and also confirm the test file was not edited to make them pass.
"""
import shutil
import sys
from pathlib import Path

from lattice import Agent, FileEquals, OllamaBackend, Workspace, build_default_tools
from lattice.execution import RunTests, build_run_tools, console_command_approver

argv = sys.argv[1:]
model, cpu, yes = "qwen2.5-coder:3b", False, False
i = 0
while i < len(argv):
    if argv[i] == "--model":
        model, i = argv[i + 1], i + 2
    elif argv[i] == "--cpu":
        cpu, i = True, i + 1
    elif argv[i] == "--yes":
        yes, i = True, i + 1
    else:
        sys.exit(f"unknown option {argv[i]!r}. Options: --model NAME, --cpu, --yes")

CALC = "def add(a, b):\n    return a - b\n\n\ndef is_even(n):\n    return n % 2 == 1\n"
TESTS = (
    "from calc import add, is_even\n\n\n"
    "def test_add():\n    assert add(2, 3) == 5\n\n\n"
    "def test_is_even():\n    assert is_even(4)\n    assert not is_even(7)\n"
)
root = Path("./workspace_fix")
shutil.rmtree(root, ignore_errors=True)
ws = Workspace(root)
(root / "calc.py").write_text(CALC, encoding="utf-8")
(root / "test_calc.py").write_text(TESTS, encoding="utf-8")

tools = {
    **build_default_tools(ws),
    **build_run_tools(ws, approver=(lambda a: True) if yes else console_command_approver, timeout=60),
}
TASK = ("The tests in test_calc.py are failing. Run them with run_command ('python -m pytest -q'), read calc.py, "
        "fix the bugs in calc.py (do NOT edit test_calc.py), run the tests again, and finish when they pass.")
CHECKS = [RunTests(), FileEquals("test_calc.py", TESTS)]

agent = Agent(OllamaBackend(model=model, num_gpu=0 if cpu else None), tools, workspace=ws, max_steps=12)
print("TASK:", TASK)
result = agent.run(TASK, checks=CHECKS)
for m in result.transcript[2:]:
    print(f"  [{m['role']}] {m['content'][:220].replace(chr(10), ' | ')}")
print(f"\nmodel says: finished={result.finished}, steps={result.steps}"
      + (f"  ({result.stopped_reason})" if result.stopped_reason else ""))
print("SYSTEM-VERIFIED:", "PASS" if result.verified else "FAIL")
for c in CHECKS:
    r = c.run(ws)
    print(f"  CHECK {'PASS' if r.ok else 'FAIL'}: {r.name}")
print("calc.py now:\n" + (root / "calc.py").read_text(encoding="utf-8"))
