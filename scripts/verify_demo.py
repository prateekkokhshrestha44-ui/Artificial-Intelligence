"""Does the model's "done" mean the work is done? Same task, with and without system-side checks.

Usage (from the repo root):  python scripts/verify_demo.py [--model NAME] [--cpu]

Run 1 has no checks: whatever the model says is accepted. Run 2 has checks: the model's "final" is only
accepted once the files really look right, and failures are fed back so it can repair its work.
Both runs are then judged by the SAME plain-code checks, never by the model's own claim.
"""
import shutil
import sys
from pathlib import Path

from lattice import Agent, FileContains, FileExists, FileMatches, OllamaBackend, Workspace, build_default_tools, run_checks

argv = sys.argv[1:]
model, cpu = "qwen2.5-coder:3b", False
i = 0
while i < len(argv):
    if argv[i] == "--model":
        model, i = argv[i + 1], i + 2
    elif argv[i] == "--cpu":
        cpu, i = True, i + 1
    else:
        sys.exit(f"unknown option {argv[i]!r}. Options: --model NAME, --cpu")

TASK = "Write a note titled Kickoff Meeting that says we start on Monday."
CHECKS = [
    FileExists("notes/kickoff-meeting.md"),
    FileMatches("notes/kickoff-meeting.md", r"\A# Kickoff Meeting\n"),
    FileContains("notes/kickoff-meeting.md", "Status: draft"),
]
backend = OllamaBackend(model=model, num_gpu=0 if cpu else None)


def run(label: str, with_checks: bool) -> bool:
    root = Path(f"./workspace_{label}")
    shutil.rmtree(root, ignore_errors=True)
    ws = Workspace(root)
    agent = Agent(backend, build_default_tools(ws), workspace=ws, max_steps=8)
    print(f"\n=== {label.upper()} ===")
    result = agent.run(TASK, checks=CHECKS if with_checks else None)
    for m in result.transcript[2:]:
        print(f"  [{m['role']}] {m['content'][:200].replace(chr(10), ' | ')}")
    verdict = run_checks(CHECKS, ws)                      # the same judge for both runs
    ok = all(r.ok for r in verdict)
    print(f"  model says : finished={result.finished}, steps={result.steps}"
          + (f"  ({result.stopped_reason})" if result.stopped_reason else ""))
    for r in verdict:
        print(f"  CHECK {'PASS' if r.ok else 'FAIL'}: {r.name}")
    return ok


plain = run("no_checks", with_checks=False)
checked = run("with_checks", with_checks=True)
print(f"\nSUMMARY  accepted-on-the-model's-word: {'PASS' if plain else 'FAIL'}   system-verified: {'PASS' if checked else 'FAIL'}")
