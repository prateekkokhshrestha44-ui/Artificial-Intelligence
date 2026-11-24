"""A small Python client for the Lattice HTTP API (standard library only)."""
from __future__ import annotations

import json
import urllib.error
import urllib.request


class LatticeAPIError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


class LatticeClient:
    def __init__(self, base_url: str, api_key: str | None = None, timeout: float = 600):
        self.base, self.key, self.timeout = base_url.rstrip("/"), api_key, timeout

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.base}{path}", data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.key:
            req.add_header("Authorization", f"Bearer {self.key}")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read())["error"]
            except Exception:
                err = {"code": "http_error", "message": str(e)}
            raise LatticeAPIError(e.code, err.get("code", ""), err.get("message", "")) from None

    def health(self): return self._call("GET", "/v1/health")
    def run_task(self, task: str, **options): return self._call("POST", "/v1/tasks", {"task": task, **options})
    def memory(self): return self._call("GET", "/v1/memory")["entries"]
    def remember(self, kind: str, text: str): return self._call("POST", "/v1/memory", {"kind": kind, "text": text})["id"]
    def skills(self): return self._call("GET", "/v1/skills")["skills"]
    def preview(self, question: str, terms=()): return self._call("POST", "/v1/gateway/preview", {"question": question, "terms": list(terms)})
    def files(self): return self._call("GET", "/v1/files")["files"]
    def read_file(self, path: str): return self._call("GET", f"/v1/files/{path}")["content"]
    def write_file(self, path: str, content: str): return self._call("PUT", f"/v1/files/{path}", {"content": content})

    def start_job(self, task: str, **options): return self._call("POST", "/v1/jobs", {"task": task, **options})["job_id"]
    def job(self, job_id: str): return self._call("GET", f"/v1/jobs/{job_id}")

    def run_job(self, task: str, poll: float = 1.0, timeout: float = 3600, **options):
        """Start a background job and wait for it. Returns the same result dict as run_task."""
        import time
        job_id, deadline = self.start_job(task, **options), time.time() + timeout
        while time.time() < deadline:
            j = self.job(job_id)
            if j["status"] == "done":
                return j["result"]
            if j["status"] == "failed":
                raise LatticeAPIError(500, j["error"]["code"], j["error"]["message"])
            time.sleep(poll)
        raise TimeoutError(f"job {job_id} did not finish within {timeout:g}s")
