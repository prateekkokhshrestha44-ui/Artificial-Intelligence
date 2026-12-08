import json
from datetime import date

import pytest

from lattice import LatticeService, ScriptedBackend
from lattice.licensing import License, Limits

KA, KB = "a" * 20, "b" * 20
HA = {"Authorization": f"Bearer {KA}"}
TODAY = date(2026, 12, 8)


def lic(tasks=2, tenants=2, features=("jobs", "external"), expires="2027-01-01", status="valid"):
    return License(status, "test", Limits(tenants, tasks, frozenset(features)), "id1", "Acme", "pro", expires)


def make(tmp_path, license, today=TODAY, **kw):
    return LatticeService(tmp_path, lambda: ScriptedBackend([json.dumps({"final": "ok"})] * 20),
                          api_keys={KA: "acme", KB: "globex"}, license=license, today=lambda: today, **kw)


def post(svc, path, body):
    return svc.handle("POST", path, HA, json.dumps(body).encode())


def test_quota_blocks_after_limit(tmp_path):
    s = make(tmp_path, lic(tasks=2))
    assert post(s, "/v1/tasks", {"task": "x"})[0] == 200
    assert post(s, "/v1/tasks", {"task": "x"})[0] == 200
    status, body = post(s, "/v1/tasks", {"task": "x"})
    assert status == 402 and body["error"]["code"] == "quota_exceeded"


def test_quota_is_account_wide(tmp_path):
    s = make(tmp_path, lic(tasks=1))
    assert post(s, "/v1/tasks", {"task": "x"})[0] == 200
    hb = {"Authorization": f"Bearer {KB}"}
    assert s.handle("POST", "/v1/tasks", hb, b'{"task":"x"}')[0] == 402


def test_too_many_tenants_refused(tmp_path):
    with pytest.raises(ValueError):
        make(tmp_path, lic(tenants=1))


def test_features_gated(tmp_path):
    s = make(tmp_path, lic(features=()))
    st, body = post(s, "/v1/jobs", {"task": "x"})
    assert st == 403 and body["error"]["code"] == "feature_not_licensed"
    assert post(s, "/v1/tasks", {"task": "x", "use_external": True})[0] == 403


def test_expired_license_falls_back_to_community(tmp_path):
    s = LatticeService(tmp_path, lambda: ScriptedBackend([]), api_keys={KA: "acme"},
                       license=lic(expires="2026-12-01"), today=lambda: TODAY)
    assert post(s, "/v1/jobs", {"task": "x"})[0] == 403
    st, body = s.handle("GET", "/v1/usage", HA, b"")
    assert body["license"]["status"] == "expired" and body["monthly_tasks_limit"] == 100


def test_usage_endpoint_and_no_leak_of_customer(tmp_path):
    s = make(tmp_path, lic(tasks=5))
    post(s, "/v1/tasks", {"task": "x"})
    st, body = s.handle("GET", "/v1/usage", HA, b"")
    assert st == 200 and body["monthly_tasks_remaining"] == 4
    assert body["usage"]["tasks"] == 1 and "Acme" not in json.dumps(body)


def test_no_license_means_no_limits(tmp_path):
    s = make(tmp_path, None)
    for _ in range(5):
        assert post(s, "/v1/tasks", {"task": "x"})[0] == 200
