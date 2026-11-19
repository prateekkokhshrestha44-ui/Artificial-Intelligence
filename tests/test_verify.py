import json

import pytest

from lattice import (
    Agent, FileContains, FileEquals, FileExists, FileMatches, Ledger, NoFile, Predicate, ScriptedBackend,
    Workspace, build_default_tools, run_checks,
)
from lattice.verify import CheckResult, format_failures


def act(tool, **args):
    return json.dumps({"tool": tool, "args": args})


def final(text):
    return json.dumps({"final": text})


@pytest.fixture()
def ws(tmp_path):
    return Workspace(tmp_path / "ws")


# ---- the checks themselves -------------------------------------------------------------------
def test_file_exists_and_no_file(ws):
    (ws.root / "a.txt").write_text("x")
    assert FileExists("a.txt").run(ws).ok and not FileExists("b.txt").run(ws).ok
    assert NoFile("b.txt").run(ws).ok and not NoFile("a.txt").run(ws).ok
    assert "does not exist" in FileExists("b.txt").run(ws).detail and "still exists" in NoFile("a.txt").run(ws).detail


def test_file_contains_case_handling(ws):
    (ws.root / "n.md").write_text("# Title\nStatus: Draft\n")
    assert FileContains("n.md", "Status: Draft").run(ws).ok
    assert not FileContains("n.md", "status: draft").run(ws).ok
    assert FileContains("n.md", "status: draft", case_sensitive=False).run(ws).ok
    assert not FileContains("missing.md", "x").run(ws).ok


def test_file_matches_regex_per_line(ws):
    (ws.root / "n.md").write_text("# Kickoff Meeting\nStatus: draft\n\nWe start Monday.\n")
    assert FileMatches("n.md", r"\A# Kickoff Meeting\nStatus: draft\n").run(ws).ok
    assert FileMatches("n.md", r"^Status: (draft|final)$").run(ws).ok
    assert not FileMatches("n.md", r"^Status: final$").run(ws).ok


def test_file_equals_strips_whitespace_by_default(ws):
    (ws.root / "f.txt").write_text("hello\n\n")
    assert FileEquals("f.txt", "hello").run(ws).ok
    assert not FileEquals("f.txt", "hello", strip=False).run(ws).ok
    assert not FileEquals("f.txt", "bye").run(ws).ok


def test_checks_cannot_be_pointed_outside_the_workspace(ws, tmp_path):
    (tmp_path / "secret.txt").write_text("outside")
    for check in (FileExists("../secret.txt"), FileContains("../secret.txt", "outside"), NoFile("../secret.txt"),
                  FileEquals("../secret.txt", "outside"), FileMatches("../secret.txt", "outside")):
        r = check.run(ws)
        assert not r.ok and "escapes workspace" in r.detail


def test_predicate_forms_and_bad_returns(ws):
    assert Predicate("p", lambda w: True).run(ws).ok
    assert not Predicate("p", lambda w: False).run(ws).ok
    r = Predicate("p", lambda w: (False, "row count was 3")).run(ws)
    assert not r.ok and r.detail == "row count was 3"
    assert not Predicate("p", lambda w: "yes").run(ws).ok            # truthy but not a bool: fail closed
    assert not Predicate("p", lambda w: None).run(ws).ok


def test_run_checks_isolates_crashing_and_invalid_checks(ws):
    def boom(_): raise RuntimeError("kaput")

    class Weird:
        name = "weird"
        def run(self, ws): return "not a CheckResult"

    results = run_checks([FileExists("nope"), Predicate("boom", boom), Weird(), FileExists("still-evaluated")], ws)
    assert [r.ok for r in results] == [False, False, False, False]
    assert "crashed (RuntimeError)" in results[1].detail and "invalid result" in results[2].detail
    assert len(results) == 4                                       # one bad check never stops the others


def test_failure_message_never_contains_file_contents(ws):
    (ws.root / "n.md").write_text("TOP-SECRET-CONTENT")
    results = run_checks([FileContains("n.md", "Status: draft"), FileEquals("n.md", "other")], ws)
    msg = format_failures(results)
    assert "TOP-SECRET-CONTENT" not in msg and "NOT finished" in msg and "2 of 2" in msg


def test_failure_message_is_capped():
    many = [CheckResult(f"check {i}", False, "bad") for i in range(20)]
    msg = format_failures(many)
    assert msg.count("\n- check") == 8 and "and 12 more" in msg


# ---- the agent: "done" is a claim until the checks pass --------------------------------------------
def make(ws, replies, **kw):
    backend = ScriptedBackend(replies)
    return Agent(backend, build_default_tools(ws), workspace=ws, **kw), backend


CHECKS = [FileExists("notes/kickoff.md"), FileContains("notes/kickoff.md", "Status: draft")]


def test_false_claim_of_success_is_not_accepted_and_the_model_can_repair_it(ws):
    agent, backend = make(ws, [
        final("Done, I wrote the note."),                                                   # lie: nothing was written
        act("write_file", path="notes/kickoff.md", content="# Kickoff\nStatus: draft\n"),
        final("Now it is really done."),
    ])
    r = agent.run("write the kickoff note", checks=CHECKS)
    assert r.finished and r.verified is True and r.steps == 3 and r.answer == "Now it is really done."
    feedback = r.transcript[3]["content"]
    assert feedback.startswith("OBSERVATION: verification failed (2 of 2 checks)") and "notes/kickoff.md" in feedback
    assert all(c.ok for c in r.checks)


def test_model_that_never_fixes_it_ends_unfinished_and_unverified(ws):
    agent, _ = make(ws, [final("done")] * 3, max_steps=3)
    r = agent.run("write the note", checks=CHECKS)
    assert not r.finished and r.answer is None and r.verified is False and r.steps == 3
    assert [c.ok for c in r.checks] == [False, False]


def test_checks_passing_on_the_first_final_means_one_step(ws):
    agent, _ = make(ws, [act("write_file", path="notes/kickoff.md", content="# K\nStatus: draft\n"), final("ok")])
    r = agent.run("x", checks=CHECKS)
    assert r.finished and r.verified is True and r.steps == 2


def test_work_done_but_final_never_sent_reports_the_true_state(ws):
    agent, _ = make(ws, [act("write_file", path="notes/kickoff.md", content="Status: draft")], max_steps=1)
    r = agent.run("x", checks=CHECKS)
    assert not r.finished and r.verified is True       # finished = the model concluded; verified = the real state


def test_without_checks_nothing_changes(ws):
    agent, _ = make(ws, [final("ok")])
    r = agent.run("x")
    assert r.finished and r.verified is None and r.checks == []


def test_checks_require_a_workspace(tmp_path):
    agent = Agent(ScriptedBackend([final("ok")]), build_default_tools(Workspace(tmp_path)))
    with pytest.raises(ValueError, match="workspace"):
        agent.run("x", checks=[FileExists("a")])
    assert agent.run("x").answer == "ok"                # still fine without checks


def test_non_string_final_is_still_rejected_before_checks_run(ws):
    agent, _ = make(ws, ['{"final": {"ok": true}}', act("write_file", path="a.txt", content="x"), final("done")])
    r = agent.run("x", checks=[FileExists("a.txt")])
    assert r.verified is True and "plain-text string" in r.transcript[3]["content"]


def test_a_crashing_check_blocks_acceptance_instead_of_crashing_the_agent(ws):
    def boom(_): raise RuntimeError("kaput")

    agent, _ = make(ws, [final("done")] * 2, max_steps=2)
    r = agent.run("x", checks=[Predicate("boom", boom)])
    assert not r.finished and r.verified is False and "crashed" in r.checks[0].detail


# ---- the ledger records verified outcomes, never the model's claim --------------------------------
def test_ledger_records_verification(ws):
    led = Ledger()
    agent, _ = make(ws, [act("write_file", path="notes/kickoff.md", content="Status: draft"), final("done")], ledger=led)
    agent.run("write note", checks=CHECKS)
    (entry,) = led.recent(kinds=("run",))
    assert "Verified by 2 check(s)" in entry.text
    assert "done" not in entry.text                      # the model's own final answer is never stored


def test_ledger_records_which_checks_failed_but_not_contents(ws):
    led = Ledger()
    (ws.root / "notes").mkdir()
    (ws.root / "notes" / "kickoff.md").write_text("PRIVATE-BODY")
    agent, _ = make(ws, [final("done")] * 2, ledger=led, max_steps=2)
    agent.run("write note", checks=CHECKS)
    (entry,) = led.recent(kinds=("error",))
    assert "Failed checks" in entry.text and "Status: draft" in entry.text and "PRIVATE-BODY" not in entry.text


# ---- stalls: the same failure again and again (found in the first live run of a 3B model) ----------------
def test_first_failure_has_no_hint_but_a_repeat_does(ws):
    agent, _ = make(ws, [final("done")] * 3, max_steps=3, max_repeat_failures=None)
    r = agent.run("x", checks=[FileExists("a.txt")])
    msgs = [m["content"] for m in r.transcript if m["role"] == "user" and "verification failed" in m["content"]]
    assert "SAME failure" not in msgs[0]
    assert "SAME failure" in msgs[1] and "seen 2 times" in msgs[1] and "EXACTLY, character for character" in msgs[1]
    assert "seen 3 times" in msgs[2]


def test_agent_stops_early_when_the_same_checks_keep_failing(ws):
    agent, backend = make(ws, [final("done")] * 8, max_steps=8)           # default: stop after 3 identical failures
    r = agent.run("x", checks=[FileExists("a.txt")])
    assert not r.finished and r.verified is False and r.steps == 3 and len(backend.calls) == 3
    assert r.stopped_reason == "stalled: the same 1 check(s) failed 3 times in a row"


def test_stall_limit_is_configurable_and_can_be_disabled(ws):
    a1, _ = make(ws, [final("done")] * 8, max_steps=8, max_repeat_failures=2)
    assert a1.run("x", checks=[FileExists("a.txt")]).steps == 2
    a2, _ = make(ws, [final("done")] * 5, max_steps=5, max_repeat_failures=None)
    r = a2.run("x", checks=[FileExists("a.txt")])
    assert r.steps == 5 and r.stopped_reason is None


def test_changing_failures_are_progress_not_a_stall(ws):
    calls = {"n": 0}

    def alternate_a(_):
        calls["n"] += 1
        return calls["n"] % 2 == 0          # fails on calls 1, 3, 5 ...

    def alternate_b(_):
        return calls["n"] % 2 == 1          # fails on calls 2, 4, 6 ...

    agent, _ = make(ws, [final("done")] * 6, max_steps=6)
    r = agent.run("x", checks=[Predicate("A", alternate_a), Predicate("B", alternate_b)])
    assert r.steps == 6 and r.stopped_reason is None      # never 3 IDENTICAL failures in a row


def test_a_stalled_run_is_recorded_in_the_ledger_with_the_reason(ws):
    led = Ledger()
    agent, _ = make(ws, [final("done")] * 5, ledger=led)
    agent.run("write note", checks=[FileExists("a.txt")])
    (entry,) = led.recent(kinds=("error",))
    assert "Stopped early (stalled" in entry.text and "Failed checks" in entry.text


def test_replay_of_the_real_3b_transcript_is_caught_as_a_stall(ws):
    """The model's actual replies from the first live verify_demo run (qwen2.5-coder:3b)."""
    wrong_style = "# Kickoff Meeting\n\n**Status:** draft\n\nWe start on Monday.\n\nPlease review and sign up for the meeting."
    real = [
        act("write_file", path="Kickoff_Meeting_Notes.txt", content="We start on Monday.\n\nPlease review."),
        final("Created the file with notes about the kickoff meeting starting on Monday."),
        act("write_file", path="notes/kickoff-meeting.md", content=wrong_style),
        final("Created the file with kickoff meeting notes."),
        act("write_file", path="notes/kickoff-meeting.md", content=wrong_style),
        final("Created the file with kickoff meeting notes, including 'Status: draft'."),
        act("write_file", path="notes/kickoff-meeting.md", content=wrong_style),
        final("Created the file with kickoff meeting notes, including 'Status: draft'."),
    ]
    checks = [FileExists("notes/kickoff-meeting.md"), FileMatches("notes/kickoff-meeting.md", r"\A# Kickoff Meeting\n"),
              FileContains("notes/kickoff-meeting.md", "Status: draft")]
    agent, _ = make(ws, real, max_steps=8)
    r = agent.run("Write a note titled Kickoff Meeting that says we start on Monday.", checks=checks)

    assert not r.finished and r.verified is False and r.stopped_reason.startswith("stalled")
    assert [c.ok for c in r.checks] == [True, True, False]                 # only the exact-text check is unmet
    feedback = [m["content"] for m in r.transcript if "verification failed" in m["content"]]
    # 4 verification rounds: A (3 checks), B, B again (hint added), B a third time -> stall, no further message
    assert len(feedback) == 3
    assert "SAME failure" not in feedback[0] and "SAME failure" not in feedback[1] and "SAME failure" in feedback[2]
    assert "3 of 3 checks" in feedback[0] and "1 of 3 checks" in feedback[1]
