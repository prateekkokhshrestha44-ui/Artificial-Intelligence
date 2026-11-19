"""The agent loop: observe -> think -> act -> observe ...

The model never executes anything itself. It only *proposes* a JSON action; this
loop validates it, runs the tool, and feeds the result back. That separation is
what makes the system auditable, testable, and safe to extend.

Protocol (one JSON object per model reply):
    {"tool": "<name>", "args": {...}}     -> run a tool
    {"final": "<answer>"}                 -> finish
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Sequence

from .backends import Message, ModelBackend
from .memory import Ledger, format_memory_block
from .skills import SkillRegistry, build_skill_tool, format_skill_index
from .tools import Tool, ToolError, Workspace
from .verify import Check, CheckResult, format_failures, run_checks

MAX_OBSERVATION_CHARS = 4000  # crude guard against context rot (Phase 4 improves this)


def extract_action(reply: str) -> dict:
    """Pull the first JSON object out of a model reply.

    Small models often wrap JSON in ```json fences, add chatter before it, or
    append stray characters after it. Be strict about *what* we execute (a
    dict, validated later) but tolerant about how it is wrapped.
    """
    text = reply.strip()
    start = text.find("{")
    if start == -1:
        raise ValueError("no JSON object found")
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as e:
        raise ValueError(f"malformed JSON ({e.msg})") from None
    if not isinstance(obj, dict):
        raise ValueError("reply must be a JSON object")
    return obj


def build_system_prompt(tools: dict[str, Tool]) -> str:
    listing = "\n".join(f"- {t.name}: {t.description}" for t in tools.values())
    return (
        "You are a careful local agent. Reply with exactly ONE JSON object and nothing else.\n"
        'To use a tool: {"tool": "<name>", "args": {...}}\n'
        'To finish: {"final": "<a short plain-text answer>"}\n'
        "Rules: you cannot do anything except by calling a tool. Never say a task is done "
        "until a tool result confirms it. Send ONE JSON object, then stop and wait: the system "
        "replies with the OBSERVATION. Never write OBSERVATION yourself.\n"
        f"Available tools:\n{listing}\n\n"
        "FORMAT EXAMPLE ONLY. The file names and text below are made up and are not part of this "
        "project; never mention them in answers:\n"
        'You (turn 1): {"tool": "write_file", "args": {"path": "zz_example.txt", "content": "zz"}}\n'
        "System: OBSERVATION: wrote 2 chars to zz_example.txt\n"
        'You (turn 2): {"final": "Created the file."}'
    )


@dataclass
class AgentResult:
    answer: str | None
    steps: int
    finished: bool
    transcript: list[Message] = field(default_factory=list)
    tool_calls: int = 0  # how many tools actually ran (0 means the model just talked)
    verified: bool | None = None  # None: no checks were given. True/False: the checks' verdict on the real state.
    checks: list[CheckResult] = field(default_factory=list)  # per-check results from the last verification
    stopped_reason: str | None = None  # set when the run was cut short on purpose (e.g. a stall), else None


class Agent:
    def __init__(
        self,
        backend: ModelBackend,
        tools: dict[str, Tool],
        max_steps: int = 8,
        ledger: Ledger | None = None,
        memory_limit: int = 5,
        skills: SkillRegistry | None = None,
        skill_index_limit: int = 8,
        workspace: Workspace | None = None,
        max_repeat_failures: int | None = 3,
    ):
        self.max_repeat_failures = max_repeat_failures  # stop early if the same checks fail this many times in a row
        self.workspace = workspace  # needed only when you pass checks to run()
        self.backend = backend
        self.tools = dict(tools)  # copy: never mutate the caller's dict
        self.skills = skills
        self.skill_index_limit = skill_index_limit
        if skills is not None:
            self.tools["use_skill"] = build_skill_tool(skills)
        self.max_steps = max_steps
        self.ledger = ledger
        self.memory_limit = memory_limit

    def run(self, task: str, checks: Sequence[Check] | None = None) -> AgentResult:
        """Run a task. With `checks`, the model's "final" is only accepted once every check passes; failures
        are fed back so it can repair the work (within max_steps)."""
        if checks and self.workspace is None:
            raise ValueError("checks need a workspace: create the Agent with workspace=<the same Workspace as its tools>")
        system = build_system_prompt(self.tools)
        task_id = uuid.uuid4().hex[:8]
        if self.skills is not None:
            # An index of descriptions only; full skill text loads later, via the use_skill tool.
            system += format_skill_index(self.skills.suggest(task, limit=self.skill_index_limit))
        if self.ledger is not None:
            # Retrieve only what is relevant to THIS task -- never the whole ledger.
            system += format_memory_block(self.ledger.search(task, limit=self.memory_limit))
        messages: list[Message] = [
            {"role": "system", "content": system},
            {"role": "user", "content": task},
        ]
        result = self._loop(messages, checks or ())
        if self.ledger is not None:
            self._record(task, task_id, result)
        return result

    def _record(self, task: str, task_id: str, result: AgentResult) -> None:
        """Write what the SYSTEM observed. The model's final answer is deliberately NOT stored:
        it is a claim, not an observation, and storing it as trusted memory lets a hallucination
        come back later as 'evidence'. What actually happened is captured by tool-effect facts."""
        short = " ".join(task.split())[:200]
        if result.finished:
            if result.tool_calls == 0:
                return  # nothing was done or observed, so there is nothing worth remembering
            text = f"Task '{short}' finished in {result.steps} steps using {result.tool_calls} tool call(s)."
            if result.verified:
                text += f" Verified by {len(result.checks)} check(s)."
            self.ledger.add("run", text, source="system", task_id=task_id)
        else:
            text = f"Task '{short}' did NOT finish within {result.steps} steps."
            if result.stopped_reason:
                text += f" Stopped early ({result.stopped_reason})."
            failing = [r.name for r in result.checks if not r.ok]
            if failing:
                text += " Failed checks: " + "; ".join(failing)[:300] + "."
            self.ledger.add("error", text, source="system", task_id=task_id)

    def _record_effect(self, action: dict, observation: str) -> None:
        """Log what a world-changing tool really did. Written from the tool's own result,
        never from the model's claims, so it is a trustworthy 'fact' for later runs."""
        tool = self.tools.get(action.get("tool"))
        if self.ledger is None or tool is None or not tool.mutating or observation.startswith("error:"):
            return
        args = action.get("args") or {}
        detail = ", ".join(f"{k}={' '.join(str(v).split())[:60]!r}" for k, v in args.items())
        self.ledger.add("fact", f"{tool.name}({detail}) succeeded: {observation[:120]}", source="system")

    def _loop(self, messages: list[Message], checks: Sequence[Check] = ()) -> AgentResult:
        tool_calls = 0
        last_failures: tuple = ()
        repeats = 0
        for step in range(1, self.max_steps + 1):
            reply = self.backend.complete(messages)
            messages.append({"role": "assistant", "content": reply})

            try:
                action = extract_action(reply)
                # Keep only what we actually act on. Small models often append an invented
                # OBSERVATION and "final" after the action; if we stored that, they would
                # copy their own hallucination on every later turn.
                messages[-1] = {"role": "assistant", "content": json.dumps(action)}
            except ValueError as e:
                messages.append(
                    {"role": "user", "content": f"OBSERVATION: invalid reply ({e}). Send one JSON object."}
                )
                continue

            if "final" in action:
                if not isinstance(action["final"], str):
                    messages.append({"role": "user", "content": (
                        'OBSERVATION: "final" must be a plain-text string. '
                        "Use a tool to do the work first, then give a short text answer."
                    )})
                    continue
                if checks:
                    results = run_checks(checks, self.workspace)
                    if not all(r.ok for r in results):
                        # The model CLAIMS it is done; the system says otherwise. Do not accept; tell it why.
                        failing = tuple(r.name for r in results if not r.ok)
                        repeats = repeats + 1 if failing == last_failures else 1
                        last_failures = failing
                        if self.max_repeat_failures and repeats >= self.max_repeat_failures:
                            why = f"stalled: the same {len(failing)} check(s) failed {repeats} times in a row"
                            return AgentResult(None, step, False, messages, tool_calls, False, results, why)
                        messages.append({"role": "user", "content": "OBSERVATION: " + format_failures(results, repeats)})
                        continue
                    return AgentResult(action["final"], step, True, messages, tool_calls, True, results)
                return AgentResult(action["final"], step, True, messages, tool_calls)

            observation = self._run_tool(action)
            tool_calls += 1
            messages.append({"role": "user", "content": f"OBSERVATION: {observation}"})
            self._record_effect(action, observation)

        if checks:  # never finished: still report the TRUE state of the work
            results = run_checks(checks, self.workspace)
            return AgentResult(None, self.max_steps, False, messages, tool_calls, all(r.ok for r in results), results)
        return AgentResult(None, self.max_steps, False, messages, tool_calls)

    def _run_tool(self, action: dict) -> str:
        name = action.get("tool")
        tool = self.tools.get(name)
        if tool is None:
            return f"error: unknown tool {name!r}. Available: {', '.join(self.tools)}"
        args = action.get("args") or {}
        try:
            out = tool.fn(**args)
        except ToolError as e:
            return f"error: {e}"
        except TypeError as e:
            return f"error: bad arguments for {name}: {e}"
        return out[:MAX_OBSERVATION_CHARS]
