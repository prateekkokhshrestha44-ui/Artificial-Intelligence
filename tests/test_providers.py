import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from lattice import AuditLog, DeepSeekOracle, FakeOracle, Gateway, OpenAICompatOracle, Vocabulary
from lattice.providers import OracleError

SEEN = {}


def serve(reply, status=200):
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            SEEN["path"], SEEN["auth"] = self.path, self.headers.get("Authorization")
            SEEN["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            data = json.dumps(reply).encode()
            self.send_response(status); self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)
        def log_message(self, *a): pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


GOOD = {"choices": [{"message": {"content": " An index is a data structure. "}}]}


def test_missing_key_fails_immediately(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(ValueError):
        DeepSeekOracle()


def test_rejects_plain_http_to_remote_hosts():
    with pytest.raises(ValueError):
        OpenAICompatOracle("http://example.com", "m", api_key="k" * 20)


def test_request_shape_and_answer():
    srv, url = serve(GOOD)
    try:
        o = OpenAICompatOracle(url, "some-model", api_key="sekret-key-123")
        assert o.ask("What is an index?") == "An index is a data structure."
    finally:
        srv.shutdown()
    assert SEEN["path"] == "/chat/completions" and SEEN["auth"] == "Bearer sekret-key-123"
    assert SEEN["body"]["model"] == "some-model" and SEEN["body"]["stream"] is False
    assert SEEN["body"]["messages"][-1] == {"role": "user", "content": "What is an index?"}


def test_key_never_in_repr():
    assert "sekret" not in repr(OpenAICompatOracle("https://x.test", "m", api_key="sekret-key-123"))


@pytest.mark.parametrize("reply", [{}, {"choices": []}, {"choices": [{"message": {"content": ""}}]}, {"choices": [{"message": {"content": 5}}]}])
def test_bad_responses_raise(reply):
    srv, url = serve(reply)
    try:
        with pytest.raises(OracleError):
            OpenAICompatOracle(url, "m", api_key="k" * 20).ask("q")
    finally:
        srv.shutdown()


def test_gateway_hides_key_and_private_terms_end_to_end(tmp_path):
    srv, url = serve(GOOD)
    try:
        o = OpenAICompatOracle(url, "m", api_key="sekret-key-123")
        gw = Gateway(o, vocabulary=Vocabulary(["Falcon"]), approver=lambda out: True, audit=AuditLog(tmp_path / "a.jsonl"))
        r = gw.ask("Why does Falcon fail to connect to Postgres on host 10.1.2.3?")
    finally:
        srv.shutdown()
    assert r.status == "answered"
    sent = json.dumps(SEEN["body"])
    assert "Falcon" not in sent and "10.1.2.3" not in sent
    assert "sekret" not in (tmp_path / "a.jsonl").read_text()


def test_provider_failure_is_a_clean_oracle_error_without_the_key(tmp_path):
    srv, url = serve({"error": "no"}, status=401)
    try:
        gw = Gateway(OpenAICompatOracle(url, "m", api_key="sekret-key-123"), approver=lambda out: True,
                     audit=AuditLog(tmp_path / "a.jsonl"))
        r = gw.ask("What is the syntax for async context managers in Python?")
    finally:
        srv.shutdown()
    assert r.status == "oracle_error" and "sekret" not in r.detail
    assert "sekret" not in (tmp_path / "a.jsonl").read_text()


def test_failure_reasons_are_visible_but_safe(tmp_path):
    srv, url = serve({"error": "no"}, status=401)
    try:
        gw = Gateway(OpenAICompatOracle(url, "m", api_key="sekret-key-123"), approver=lambda out: True,
                     audit=AuditLog(tmp_path / "a.jsonl"))
        r = gw.ask("What is the syntax for async context managers in Python?")
    finally:
        srv.shutdown()
    assert "HTTP 401" in r.detail and "sekret" not in r.detail


def test_unreachable_host_reports_reason():
    o = OpenAICompatOracle("http://127.0.0.1:9", "m", api_key="k" * 20, timeout=2)
    with pytest.raises(OracleError, match="could not reach"):
        o.ask("q")
