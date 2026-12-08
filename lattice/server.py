"""A thin HTTP adapter around LatticeService (standard library only).

    python -m lattice.server --data-dir ./data --keys-file keys.json
    LATTICE_API_KEYS="<key>:acme,<key2>:globex" python -m lattice.server --data-dir ./data

Keys come from the environment or a JSON file ({"key": "tenant"}), never from the repo.
Without keys the server refuses to start, unless you pass --dev-anonymous AND bind to loopback.
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .backends import OllamaBackend
from .licensing import load_license
from .metering import UsageMeter
from .providers import build_oracle
from .service import MAX_BODY_BYTES, LatticeService

LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def make_handler(service: LatticeService):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Lattice"
        sys_version = ""

        def _serve(self, method: str) -> None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY_BYTES:
                status, payload = 413, {"error": {"code": "too_large", "message": "request body too large"}}
            else:
                body = self.rfile.read(length) if length else b""
                status, payload = service.handle(method, self.path, dict(self.headers), body)
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self): self._serve("GET")
        def do_POST(self): self._serve("POST")
        def do_PUT(self): self._serve("PUT")
        def log_message(self, *a): pass      # no request logging here: URLs/headers may be sensitive

    return Handler


def build_server(service: LatticeService, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    if not service.keys and host not in LOOPBACK:
        raise ValueError("anonymous mode is only allowed on a loopback address")
    srv = ThreadingHTTPServer((host, port), make_handler(service))
    srv.daemon_threads = True
    return srv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lattice.server")
    ap.add_argument("--data-dir", default="./lattice_data")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--model", default="qwen2.5-coder:3b")
    ap.add_argument("--cpu", action="store_true")
    ap.add_argument("--ollama-host", default=os.environ.get("LATTICE_OLLAMA_HOST", "http://localhost:11434"))
    ap.add_argument("--external", choices=["deepseek", "custom"], help="enable an external knowledge provider: deepseek (key in DEEPSEEK_API_KEY) or custom (needs --oracle-url)")
    ap.add_argument("--oracle-url", help="base URL of an OpenAI-compatible provider, e.g. https://api.groq.com/openai/v1")
    ap.add_argument("--oracle-model", help="model name at that provider")
    ap.add_argument("--oracle-key-env", help="name of the environment variable holding that provider's key (default ORACLE_API_KEY)")
    ap.add_argument("--external-policy", choices=["clean_only", "allow_abstracted"], default="clean_only")
    ap.add_argument("--max-concurrent", type=int, default=2)
    ap.add_argument("--skills", default=None)
    ap.add_argument("--keys-file", default=None)
    ap.add_argument("--dev-anonymous", action="store_true")
    ap.add_argument("--license-status", action="store_true", help="show the license in force and exit")
    ap.add_argument("--usage-report", action="store_true", help="print this month's usage from DATA_DIR and exit")
    ap.add_argument("--new-key", metavar="TENANT", help="print a fresh API key for TENANT and exit")
    a = ap.parse_args(argv)

    if a.new_key:
        print(f"{secrets.token_urlsafe(32)}:{a.new_key}")
        return 0
    lic = load_license()
    if a.license_status or a.usage_report:
        if a.license_status:
            print(f"license: {lic.status} ({lic.reason})  plan={lic.plan}  max_tenants={lic.limits.max_tenants}  "
                  f"monthly_tasks={lic.limits.monthly_tasks}  features={sorted(lic.limits.features) or 'none'}")
        if a.usage_report:
            m = UsageMeter(Path(a.data_dir) / "usage.db")
            print(json.dumps(m.report(), indent=2)); m.close()
        return 0
    keys = os.environ.get("LATTICE_API_KEYS", "")
    if a.keys_file:
        keys = json.loads(Path(a.keys_file).read_text(encoding="utf-8"))
    try:
        oracle_factory = None
        if a.external:
            if a.external == "custom" and not a.oracle_url:
                raise ValueError("--external custom needs --oracle-url")
            url = a.oracle_url if a.external == "custom" else None
            oracle_factory = functools.partial(build_oracle, url, a.oracle_model, a.oracle_key_env)
            oracle_factory()                       # fail now if the key or model is missing, not in the middle of a task
        service = LatticeService(
            a.data_dir, lambda: OllamaBackend(model=a.model, host=a.ollama_host, num_gpu=0 if a.cpu else None),
            api_keys=keys or None, allow_anonymous=a.dev_anonymous, skills_dir=a.skills, max_concurrent_runs=a.max_concurrent,
            oracle_factory=oracle_factory, external_policy=a.external_policy, license=lic)
        srv = build_server(service, a.host, a.port)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"license: {lic.status} plan={lic.plan}" + ("" if lic.valid else f" ({lic.reason}) - community limits: jobs and external knowledge are disabled"))
    print(f"Lattice API on http://{a.host}:{a.port}/v1  ({'anonymous dev mode' if not service.keys else f'{len(service.keys)} key(s)'})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
