import json
import threading

import pytest

from lattice import LatticeAPIError, LatticeClient, LatticeService, Ledger, ScriptedBackend
from lattice.server import build_server

KA, KB = "a" * 20, "b" * 20
HA, HB = {"Authorization": f"Bearer {KA}"}, {"Authorization": f"Bearer {KB}"}


def write(path, content):
    return json.dumps({"tool": "write_file", "args": {"path": path, "content": content}})


def final(text="done"):
    return json.dumps({"final": text})


def make(tmp_path, replies=None, **kw):
    kw.setdefault("api_keys", {KA: "acme", KB: "globex"})
    return LatticeService(tmp_path, lambda: ScriptedBackend(list(replies or [final()])), **kw)


def call(svc, method, path, headers=HA, body=None):
    raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    return svc.handle(method, path, headers, raw)


def test_health_needs_no_auth(tmp_path):
    assert call(make(tmp_path), "GET", "/v1/health", {})[0] == 200


def test_refuses_to_start_without_keys(tmp_path):
    with pytest.raises(ValueError):
        LatticeService(tmp_path, lambda: ScriptedBackend([]))


def test_rejects_short_keys_and_bad_tenants(tmp_path):
    with pytest.raises(ValueError):
        make(tmp_path, api_keys={"short": "acme"})
    with pytest.raises(ValueError):
        make(tmp_path, api_keys={KA: "../evil"})


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": KA}, {"Authorization": "Basic " + KA}])
def test_auth_failures_are_401(tmp_path, headers):
    status, body = call(make(tmp_path), "GET", "/v1/files", headers)
    assert status == 401 and body["error"]["code"] == "unauthorized"


def test_task_end_to_end_and_verification(tmp_path):
    svc = make(tmp_path, [write("n.md", "# T\n"), final()])
    status, out = call(svc, "POST", "/v1/tasks", body={"task": "make n.md", "checks": [{"type": "file_contains", "path": "n.md", "text": "# T"}]})
    assert status == 200 and out["finished"] and out["verified"] is True and out["checks"][0]["ok"]


def test_false_claim_is_repaired_via_api(tmp_path):
    svc = make(tmp_path, [final("done"), write("n.md", "ok"), final("done")])
    _, out = call(svc, "POST", "/v1/tasks", body={"task": "x", "checks": [{"type": "file_exists", "path": "n.md"}]})
    assert out["verified"] is True


def test_tenant_isolation_files_and_memory(tmp_path):
    svc = make(tmp_path)
    call(svc, "PUT", "/v1/files/secret.txt", body={"content": "acme only"})
    call(svc, "POST", "/v1/memory", body={"kind": "fact", "text": "acme fact"})
    assert call(svc, "GET", "/v1/files/secret.txt", HB)[0] == 404
    assert call(svc, "GET", "/v1/files", HB)[1]["files"] == []
    assert call(svc, "GET", "/v1/memory", HB)[1]["entries"] == []
    assert call(svc, "GET", "/v1/files/secret.txt", HA)[1]["content"] == "acme only"


@pytest.mark.parametrize("body", [
    {}, {"task": ""}, {"task": 5}, {"task": "x" * 5000}, {"task": "x", "max_steps": 0}, {"task": "x", "max_steps": 99},
    {"task": "x", "max_steps": True}, {"task": "x", "checks": "no"}, {"task": "x", "checks": [{"type": "file_matches", "path": "a", "pattern": "(a+)+$"}]},
    {"task": "x", "checks": [{"type": "file_exists"}]}, {"task": "x", "use_memory": "yes"},
])
def test_task_validation_400(tmp_path, body):
    assert call(make(tmp_path), "POST", "/v1/tasks", body=body)[0] == 400


def test_invalid_json_400_and_body_413(tmp_path):
    svc = make(tmp_path)
    assert call(svc, "POST", "/v1/tasks", body=b"{nope")[0] == 400
    assert call(svc, "POST", "/v1/tasks", body=b"[1]")[0] == 400
    assert call(svc, "POST", "/v1/tasks", body=b"x" * 1_000_001)[0] == 413


def test_memory_endpoints_and_kind_whitelist(tmp_path):
    svc = make(tmp_path)
    assert call(svc, "POST", "/v1/memory", body={"kind": "fact", "text": "uses postgres"})[0] == 201
    assert call(svc, "POST", "/v1/memory", body={"kind": "run", "text": "x"})[0] == 400
    assert call(svc, "GET", "/v1/memory")[1]["entries"][0]["source"] == "api"


def test_path_traversal_and_size_limits(tmp_path):
    svc = make(tmp_path, max_file_bytes=10)
    assert call(svc, "GET", "/v1/files/../../etc/passwd")[0] == 400
    assert call(svc, "PUT", "/v1/files/../x.txt", body={"content": "a"})[0] == 400
    assert call(svc, "PUT", "/v1/files/big.txt", body={"content": "x" * 11})[0] == 413
    assert call(svc, "PUT", "/v1/files/ok.txt", body={"content": "x" * 10})[0] == 200


def test_gateway_preview_abstracts_and_sends_nothing(tmp_path):
    svc = make(tmp_path)
    call(svc, "PUT", "/v1/files/.env", body={"content": "DB_PASSWORD=hunter2xyz\n"})
    _, out = call(svc, "POST", "/v1/gateway/preview", body={"question": "Why does hunter2xyz fail to connect to Postgres?"})
    assert "hunter2xyz" not in json.dumps(out)


def test_unknown_route_404_and_internal_error_is_generic(tmp_path):
    svc = make(tmp_path)
    assert call(svc, "GET", "/v1/nope")[0] == 404

    class Boom:
        def complete(self, m): raise RuntimeError("secret-internal-detail")

    svc2 = LatticeService(tmp_path / "b", lambda: Boom(), api_keys={KA: "acme"})
    status, body = call(svc2, "POST", "/v1/tasks", body={"task": "x"})
    assert status == 500 and "secret-internal-detail" not in json.dumps(body)


class Blocking:
    def __init__(self, started, release): self.started, self.release = started, release
    def complete(self, m):
        self.started.set(); self.release.wait(5); return final()


def test_busy_tenant_409_and_server_limit_429(tmp_path):
    started, release = threading.Event(), threading.Event()
    svc = LatticeService(tmp_path, lambda: Blocking(started, release), api_keys={KA: "acme", KB: "globex"}, max_concurrent_runs=1)
    t = threading.Thread(target=lambda: call(svc, "POST", "/v1/tasks", HA, {"task": "x"}))
    t.start(); assert started.wait(5)
    assert call(svc, "POST", "/v1/tasks", HA, {"task": "y"})[0] == 409     # same tenant
    assert call(svc, "POST", "/v1/tasks", HB, {"task": "y"})[0] == 429     # other tenant, no slot left
    assert call(svc, "PUT", "/v1/files/a.txt", HA, {"content": "z"})[0] == 409
    release.set(); t.join()


def test_ledger_is_thread_safe(tmp_path):
    ledger = Ledger(tmp_path / "l.db")
    def work(i):
        for j in range(50): ledger.add("fact", f"fact {i}-{j}")
    ts = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert ledger.count() == 400


def test_real_http_roundtrip_with_client(tmp_path):
    svc = make(tmp_path, [write("n.md", "hi"), final("ok")])
    srv = build_server(svc, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = LatticeClient(f"http://127.0.0.1:{srv.server_address[1]}", KA, timeout=10)
        assert c.health()["status"] == "ok"
        assert c.run_task("go", checks=[{"type": "file_exists", "path": "n.md"}])["verified"] is True
        assert c.read_file("n.md") == "hi"
        with pytest.raises(LatticeAPIError) as e:
            LatticeClient(c.base, "wrong" * 5).files()
        assert e.value.status == 401
    finally:
        srv.shutdown(); srv.server_close()


def test_anonymous_requires_loopback(tmp_path):
    svc = LatticeService(tmp_path, lambda: ScriptedBackend([]), allow_anonymous=True)
    with pytest.raises(ValueError):
        build_server(svc, "0.0.0.0", 0)
