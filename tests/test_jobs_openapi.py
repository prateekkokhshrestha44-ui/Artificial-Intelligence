import json
import threading
import time

import pytest

from lattice import LatticeClient, LatticeService, ScriptedBackend
from lattice.openapi import build_spec
from lattice.server import build_server

KA, KB = "a" * 20, "b" * 20
HA, HB = {"Authorization": f"Bearer {KA}"}, {"Authorization": f"Bearer {KB}"}
final = json.dumps({"final": "ok"})


def call(svc, method, path, headers=HA, body=None):
    return svc.handle(method, path, headers, b"" if body is None else json.dumps(body).encode())


def wait_job(svc, job_id, headers=HA):
    for _ in range(200):
        status, j = call(svc, "GET", f"/v1/jobs/{job_id}", headers)
        if j["status"] in ("done", "failed"):
            return j
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def make(tmp_path, factory=None, **kw):
    return LatticeService(tmp_path, factory or (lambda: ScriptedBackend([final])), api_keys={KA: "acme", KB: "globex"}, **kw)


def test_job_runs_in_background_and_returns_verified_result(tmp_path):
    w = json.dumps({"tool": "write_file", "args": {"path": "n.md", "content": "hi"}})
    svc = make(tmp_path, lambda: ScriptedBackend([w, final]))
    status, out = call(svc, "POST", "/v1/jobs", body={"task": "x", "checks": [{"type": "file_exists", "path": "n.md"}]})
    assert status == 202 and out["status"] == "queued"
    j = wait_job(svc, out["job_id"])
    assert j["status"] == "done" and j["result"]["verified"] is True


def test_jobs_are_private_to_their_tenant(tmp_path):
    svc = make(tmp_path)
    _, out = call(svc, "POST", "/v1/jobs", body={"task": "x"})
    wait_job(svc, out["job_id"])
    assert call(svc, "GET", f"/v1/jobs/{out['job_id']}", HB)[0] == 404
    assert call(svc, "GET", "/v1/jobs/nope")[0] == 404
    assert call(svc, "GET", f"/v1/jobs/{out['job_id']}", {})[0] == 401


def test_job_validation_and_one_active_job_per_tenant(tmp_path):
    started, release = threading.Event(), threading.Event()

    class Block:
        def complete(self, m):
            started.set(); release.wait(5); return final

    svc = make(tmp_path, lambda: Block())
    assert call(svc, "POST", "/v1/jobs", body={"task": ""})[0] == 400
    _, out = call(svc, "POST", "/v1/jobs", body={"task": "x"})
    assert started.wait(5)
    assert call(svc, "GET", f"/v1/jobs/{out['job_id']}")[1]["status"] == "running"
    assert call(svc, "POST", "/v1/jobs", body={"task": "y"})[0] == 409
    release.set(); wait_job(svc, out["job_id"])
    assert call(svc, "POST", "/v1/jobs", body={"task": "z"})[0] == 202


def test_queue_full_is_429(tmp_path):
    started, release = threading.Event(), threading.Event()

    class Block:
        def complete(self, m):
            started.set(); release.wait(5); return final

    svc = LatticeService(tmp_path, lambda: Block(), api_keys={f"{c}" * 20: f"t{c}" for c in "abcd"},
                         max_concurrent_runs=1, max_queued_jobs=1)
    h = lambda c: {"Authorization": f"Bearer {c * 20}"}
    assert call(svc, "POST", "/v1/jobs", h("a"), {"task": "1"})[0] == 202
    assert started.wait(5)
    assert call(svc, "POST", "/v1/jobs", h("b"), {"task": "2"})[0] == 202     # waits in the queue
    assert call(svc, "POST", "/v1/jobs", h("c"), {"task": "3"})[0] == 429     # queue is full
    release.set()


def test_crashing_job_fails_without_details(tmp_path):
    class Boom:
        def complete(self, m): raise RuntimeError("internal-secret")

    svc = make(tmp_path, lambda: Boom())
    _, out = call(svc, "POST", "/v1/jobs", body={"task": "x"})
    j = wait_job(svc, out["job_id"])
    assert j["status"] == "failed" and "internal-secret" not in json.dumps(j)


def test_old_finished_jobs_are_evicted(tmp_path):
    svc = make(tmp_path, max_jobs_kept=3)
    ids = []
    for _ in range(6):
        _, out = call(svc, "POST", "/v1/jobs", body={"task": "x"})
        wait_job(svc, out["job_id"]); ids.append(out["job_id"])
    assert len(svc._jobs) <= 4


def test_openapi_served_without_auth_and_matches_real_routes(tmp_path):
    svc = make(tmp_path)
    status, spec = svc.handle("GET", "/v1/openapi.json", {}, b"")
    assert status == 200 and spec["openapi"].startswith("3.")
    assert spec == build_spec()
    for path, ops in spec["paths"].items():
        for method in ops:
            concrete = path.replace("{job_id}", "abc").replace("{path}", "a.txt")
            status, _ = svc.handle(method.upper(), concrete, HA, b"{}" if method != "get" else b"")
            assert status != 404 or path == "/v1/jobs/{job_id}" or path == "/v1/files/{path}", (method, path)
    undocumented = {"/v1/jobs", "/v1/tasks", "/v1/memory", "/v1/skills", "/v1/gateway/preview", "/v1/files"}
    assert undocumented <= set(spec["paths"])


def test_client_run_job_over_real_http(tmp_path):
    svc = make(tmp_path)
    srv = build_server(svc, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = LatticeClient(f"http://127.0.0.1:{srv.server_address[1]}", KA, timeout=10)
        assert c.run_job("x", poll=0.05)["finished"] is True
    finally:
        srv.shutdown(); srv.server_close()


# ---- external knowledge through the API ------------------------------------------------------
from lattice import FakeOracle  # noqa: E402


def ask(q):
    return json.dumps({"tool": "ask_external", "args": {"question": q}})


def ext_service(tmp_path, question, policy="clean_only", oracle=None):
    oracle = oracle or FakeOracle("An index speeds up lookups.")
    backend = lambda: ScriptedBackend([ask(question), final])
    svc = LatticeService(tmp_path, backend, api_keys={KA: "acme", KB: "globex"}, oracle_factory=lambda: oracle, external_policy=policy)
    return svc, oracle


def test_external_is_off_unless_requested_and_configured(tmp_path):
    svc, oracle = ext_service(tmp_path, "What is an SQL index used for in databases?")
    call(svc, "POST", "/v1/tasks", body={"task": "x"})                      # use_external not set
    assert oracle.received == []
    plain = LatticeService(tmp_path / "p", lambda: ScriptedBackend([final]), api_keys={KA: "acme"})
    assert call(plain, "POST", "/v1/tasks", body={"task": "x", "use_external": True})[0] == 400


def test_clean_question_goes_out_and_is_audited(tmp_path):
    svc, oracle = ext_service(tmp_path, "What is an SQL index used for in databases?")
    status, out = call(svc, "POST", "/v1/tasks", body={"task": "x", "use_external": True, "include_transcript": True})
    assert status == 200 and oracle.received == ["What is an SQL index used for in databases?"]
    assert "EXTERNAL REFERENCE" in json.dumps(out["transcript"])
    events = call(svc, "GET", "/v1/audit")[1]["events"]
    assert events[-1]["status"] == "answered"


def test_identifying_question_is_not_sent_under_clean_only(tmp_path):
    svc, oracle = ext_service(tmp_path, "Why does PaymentProcessor in billing.py fail on host 10.1.2.3?")
    call(svc, "PUT", "/v1/files/billing.py", body={"content": "class PaymentProcessor: pass"})
    call(svc, "POST", "/v1/tasks", body={"task": "x", "use_external": True})
    assert oracle.received == []
    assert call(svc, "GET", "/v1/audit")[1]["events"][-1]["status"] in ("blocked", "denied")


def test_allow_abstracted_sends_only_the_abstracted_text(tmp_path):
    q = "Why does PostgreSQL ignore my index when PaymentProcessor calls it from 10.1.2.3?"
    svc, oracle = ext_service(tmp_path, q, policy="allow_abstracted")
    call(svc, "PUT", "/v1/files/billing.py", body={"content": "class PaymentProcessor: pass"})
    call(svc, "POST", "/v1/tasks", body={"task": "x", "use_external": True})
    sent = " ".join(oracle.received)
    assert oracle.received and "PaymentProcessor" not in sent and "10.1.2.3" not in sent


def test_audit_is_per_tenant_and_policy_is_validated(tmp_path):
    svc, _ = ext_service(tmp_path, "What is an SQL index used for in databases?")
    call(svc, "POST", "/v1/tasks", body={"task": "x", "use_external": True})
    assert call(svc, "GET", "/v1/audit", HB)[1]["events"] == []
    assert call(svc, "GET", "/v1/audit", {})[0] == 401
    with pytest.raises(ValueError):
        LatticeService(tmp_path / "z", lambda: None, api_keys={KA: "a"}, external_policy="yolo")
