"""Verification: the SYSTEM decides whether a task succeeded. The model's "done" is only a claim.

You describe what success looks like as a list of checks (plain code, no model involved):

    agent.run("Write a note titled Kickoff", checks=[
        FileExists("notes/kickoff.md"),
        FileContains("notes/kickoff.md", "Status: draft"),
    ])

When the model says it is finished, the agent runs the checks. If any fail, the answer is NOT accepted:
the failures go back to the model as an observation and it may repair the work (within its step budget).

Design rules:
  * Checks are deterministic and read-only. Nothing here calls a model.
  * A check that crashes counts as FAILED (fail closed).
  * File checks go through the Workspace jail, so a check can't be tricked into reading outside it.
  * Failure messages name the check and the expectation, never the file's contents.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Protocol, Sequence

from .tools import ToolError, Workspace

MAX_FAILURES_SHOWN = 8


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str = ""


class Check(Protocol):
    name: str

    def run(self, ws: Workspace) -> CheckResult: ...


def _file(ws: Workspace, path: str):
    """Resolve a path inside the jail. Returns (Path|None, problem|None)."""
    try:
        return ws.resolve(path), None
    except ToolError as e:
        return None, str(e)


def _read(ws: Workspace, path: str) -> tuple[str | None, str | None]:
    p, problem = _file(ws, path)
    if problem:
        return None, problem
    if not p.is_file():
        return None, f"{path} does not exist"
    return p.read_text(encoding="utf-8", errors="replace"), None


@dataclass(frozen=True)
class FileExists:
    path: str

    @property
    def name(self) -> str:
        return f"file {self.path} exists"

    def run(self, ws: Workspace) -> CheckResult:
        p, problem = _file(ws, self.path)
        if problem:
            return CheckResult(self.name, False, problem)
        ok = p.is_file()
        return CheckResult(self.name, ok, "" if ok else f"{self.path} does not exist")


@dataclass(frozen=True)
class NoFile:
    path: str

    @property
    def name(self) -> str:
        return f"file {self.path} is absent"

    def run(self, ws: Workspace) -> CheckResult:
        p, problem = _file(ws, self.path)
        if problem:
            return CheckResult(self.name, False, problem)
        ok = not p.exists()
        return CheckResult(self.name, ok, "" if ok else f"{self.path} still exists")


@dataclass(frozen=True)
class FileContains:
    path: str
    text: str
    case_sensitive: bool = True

    @property
    def name(self) -> str:
        return f"file {self.path} contains {self.text!r}"

    def run(self, ws: Workspace) -> CheckResult:
        content, problem = _read(ws, self.path)
        if problem:
            return CheckResult(self.name, False, problem)
        hay, needle = (content, self.text) if self.case_sensitive else (content.lower(), self.text.lower())
        ok = needle in hay
        return CheckResult(self.name, ok, "" if ok else f"{self.path} does not contain {self.text!r}")


@dataclass(frozen=True)
class FileMatches:
    path: str
    pattern: str            # regular expression, searched across the whole file (^ and $ match per line)

    @property
    def name(self) -> str:
        return f"file {self.path} matches /{self.pattern}/"

    def run(self, ws: Workspace) -> CheckResult:
        content, problem = _read(ws, self.path)
        if problem:
            return CheckResult(self.name, False, problem)
        ok = re.search(self.pattern, content, re.MULTILINE) is not None
        return CheckResult(self.name, ok, "" if ok else f"{self.path} does not match the required pattern /{self.pattern}/")


@dataclass(frozen=True)
class FileEquals:
    path: str
    expected: str
    strip: bool = True      # ignore leading/trailing whitespace

    @property
    def name(self) -> str:
        return f"file {self.path} equals the expected text"

    def run(self, ws: Workspace) -> CheckResult:
        content, problem = _read(ws, self.path)
        if problem:
            return CheckResult(self.name, False, problem)
        a, b = (content.strip(), self.expected.strip()) if self.strip else (content, self.expected)
        return CheckResult(self.name, a == b, "" if a == b else f"{self.path} does not have exactly the expected content")


@dataclass(frozen=True)
class Predicate:
    """Your own check: fn(workspace) -> bool, or (bool, message). This is the integration point for anything
    else you can test in code (parse a file, call a validator, compare against a database ...)."""
    label: str
    fn: Callable[[Workspace], object]

    @property
    def name(self) -> str:
        return self.label

    def run(self, ws: Workspace) -> CheckResult:
        out = self.fn(ws)
        if isinstance(out, bool):
            return CheckResult(self.name, out, "" if out else f"{self.label} was not satisfied")
        if isinstance(out, tuple) and len(out) == 2 and isinstance(out[0], bool):
            return CheckResult(self.name, out[0], "" if out[0] else str(out[1]))
        return CheckResult(self.name, False, "the check returned neither a bool nor (bool, message)")


def run_checks(checks: Sequence[Check], ws: Workspace) -> list[CheckResult]:
    """Run every check. A check that raises, or returns something odd, is recorded as FAILED."""
    results: list[CheckResult] = []
    for check in checks:
        name = getattr(check, "name", repr(check))
        try:
            r = check.run(ws)
        except Exception as e:
            r = CheckResult(name, False, f"the check itself crashed ({type(e).__name__})")
        if not isinstance(r, CheckResult):
            r = CheckResult(name, False, "the check returned an invalid result")
        results.append(r)
    return results


def format_failures(results: Sequence[CheckResult], repeated: int = 1) -> str:
    """The message that goes back to the model. Names expectations only; never file contents.
    `repeated` > 1 means the same checks have now failed several times in a row."""
    failed = [r for r in results if not r.ok]
    lines = [f"- {r.name}: {r.detail}" for r in failed[:MAX_FAILURES_SHOWN]]
    if len(failed) > MAX_FAILURES_SHOWN:
        lines.append(f"- ... and {len(failed) - MAX_FAILURES_SHOWN} more")
    hint = ""
    if repeated > 1:
        hint = (
            f"\nThis is the SAME failure as last time (seen {repeated} times in a row), so repeating the same action "
            "will not help. Change what you write. Where a check shows text in quotes, that text must appear "
            "EXACTLY, character for character, with no added formatting."
        )
    return (
        f"verification failed ({len(failed)} of {len(results)} checks), so the task is NOT finished yet:\n"
        + "\n".join(lines)
        + hint
        + "\nFix this with tools, then send your final answer again."
    )
