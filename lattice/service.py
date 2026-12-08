"""The service layer: everything an HTTP API does, with no HTTP in it.

`LatticeService.handle(method, path, headers, body)` takes plain values and returns `(status, json_dict)`.
server.py is only a thin adapter around it, so the same logic can later sit behind any web framework,
a queue worker, or a test, unchanged.

Rules (fail closed):
  * No API keys configured => the service refuses to be built, unless allow_anonymous=True (local dev only).
  * Each API key maps to one tenant. A tenant has its OWN workspace and its OWN memory ledger; nothing is shared.
  * Every input has a limit (body, task text, steps, files, checks). Over a limit => a clear 4xx, never a crash.
  * Errors are `{"error": {"code": ..., "message": ...}}`. Unexpected errors return a generic 500 with no details.
  * Long tasks: POST /v1/jobs returns a job id at once; poll GET /v1/jobs/<id>. Jobs are in memory (a restart forgets them).
  * file_matches (regex) checks are NOT accepted over HTTP: a hostile regex can hang a worker (ReDoS).
  * With a `license`, its limits are enforced: tenant count (at start), tasks per month (402), features (403).
    An expired license falls back to the community limits. With no license object there are no limits (library use);
    the server command line always loads one.
  * Usage (tasks, steps, tool calls, verified tasks) is counted per tenant per month; a task that fails before it
    does its work is not counted.
"""
from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Callable, Mapping

from .agent import Agent
from .backends import ModelBackend
from .gateway import AuditLog, Gateway, FakeOracle, Oracle, Vocabulary, build_oracle_tool
from .licensing import COMMUNITY, License, Limits
from .memory import Ledger
from .metering import UsageMeter
from .skills import DirectorySkillRegistry, SkillRegistry
from .tools import ToolError, Workspace, build_default_tools
from .verify import FileContains, FileEquals, FileExists, NoFile

API_VERSION = "v1"
TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MIN_KEY_LEN = 16
MAX_BODY_BYTES = 1_000_000
MEMORY_KINDS = ("decision", "fact", "next_step")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _err(status: int, code: str, message: str) -> tuple[int, dict]:
    return status, {"error": {"code": code, "message": message}}


def parse_api_keys(spec: str | Mapping[str, str]) -> dict[str, str]:
    """Accepts a dict {key: tenant} or the string 'key1:tenant1,key2:tenant2'. Validates both parts."""
    if isinstance(spec, str):
        pairs = {}
        for item in filter(None, (p.strip() for p in spec.split(","))):
            key, sep, tenant = item.rpartition(":")
            if not sep:
                raise ValueError("each API key entry must look like key:tenant")
            pairs[key] = tenant
    else:
        pairs = dict(spec)
    for key, tenant in pairs.items():
        if len(key) < MIN_KEY_LEN:
            raise ValueError(f"API keys must be at least {MIN_KEY_LEN} characters")
        if not TENANT_RE.match(tenant):
            raise ValueError("tenant names must match [a-z0-9][a-z0-9_-]{0,63}")
    return pairs


class LatticeService:
    def __init__(
        self,
        data_dir: str | Path,
        backend_factory: Callable[[], ModelBackend],
        api_keys: Mapping[str, str] | str | None = None,
        allow_anonymous: bool = False,
        skills_dir: str | Path | None = None,
        max_steps_cap: int = 12,
        max_concurrent_runs: int = 2,
        max_task_chars: int = 4000,
        max_file_bytes: int = 200_000,
        max_checks: int = 20,
        max_queued_jobs: int = 50,
        max_jobs_kept: int = 500,
        oracle_factory: Callable[[], Oracle] | None = None,
        external_policy: str = "clean_only",
        license: License | None = None,
        meter: UsageMeter | None = None,
        today: Callable[[], date] = date.today,
    ):
        if external_policy not in ("clean_only", "allow_abstracted"):
            raise ValueError("external_policy must be 'clean_only' or 'allow_abstracted'")
        self.oracle_factory, self.external_policy = oracle_factory, external_policy
        self.keys = parse_api_keys(api_keys) if api_keys else {}
        self.allow_anonymous = allow_anonymous
        if not self.keys and not allow_anonymous:
            raise ValueError("no API keys configured; refusing to start an open service (use allow_anonymous only for local dev)")
        self.license, self._today = license, today
        limits = self._limits()
        tenants = set(self.keys.values()) or {"dev"}
        if limits is not None and len(tenants) > limits.max_tenants:
            raise ValueError(f"the license allows {limits.max_tenants} tenant(s) but {len(tenants)} are configured")
        self.data_dir = Path(data_dir)
        self.meter = meter if meter is not None else UsageMeter(self.data_dir / "usage.db")
        self.backend_factory = backend_factory
        self.skills: SkillRegistry | None = DirectorySkillRegistry(skills_dir) if skills_dir else None
        self.max_steps_cap = max_steps_cap
        self.max_task_chars = max_task_chars
        self.max_file_bytes = max_file_bytes
        self.max_checks = max_checks
        self._slots = threading.BoundedSemaphore(max_concurrent_runs)
        self._guard = threading.Lock()
        self._ledgers: dict[str, Ledger] = {}
        self._run_locks: dict[str, threading.Lock] = {}
        self.max_queued_jobs, self.max_jobs_kept = max_queued_jobs, max_jobs_kept
        self._jobs: dict[str, dict] = {}
        self._pool = ThreadPoolExecutor(max_workers=max_concurrent_runs, thread_name_prefix="lattice-job")

    # ---- tenants ---------------------------------------------------------------------
    def _tenant_dir(self, tenant: str) -> Path:
        d = self.data_dir / "tenants" / tenant
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _workspace(self, tenant: str) -> Workspace:
        return Workspace(self._tenant_dir(tenant) / "workspace")

    def _ledger(self, tenant: str) -> Ledger:
        with self._guard:
            if tenant not in self._ledgers:
                self._ledgers[tenant] = Ledger(self._tenant_dir(tenant) / "ledger.db")
            return self._ledgers[tenant]

    def _run_lock(self, tenant: str) -> threading.Lock:
        with self._guard:
            return self._run_locks.setdefault(tenant, threading.Lock())

    # ---- license limits and usage ----------------------------------------------------
    def _limits(self) -> Limits | None:
        """The limits in force today, or None when there is no license object (no limits)."""
        lic = self.license
        if lic is None:
            return None
        if lic.valid and lic.expires and self._today() > date.fromisoformat(lic.expires):
            return COMMUNITY                      # expired while the server was running
        return lic.limits

    def _require_feature(self, feature: str) -> None:
        limits = self._limits()
        if limits is not None and feature not in limits.features:
            raise ApiError(403, "feature_not_licensed", f"your license does not include '{feature}'")

    def _admit(self, req: dict, *, job: bool = False) -> None:
        if job:
            self._require_feature("jobs")
        if req["use_external"]:
            self._require_feature("external")

    def _consume(self, tenant: str) -> None:
        limits = self._limits()
        quota = None if limits is None else limits.monthly_tasks
        if not self.meter.try_consume(tenant, "tasks", quota):
            raise ApiError(402, "quota_exceeded", "the monthly task limit of the license has been reached")

    def _record_usage(self, tenant: str, out: dict) -> None:
        try:                                      # counting must never lose a finished result
            self.meter.record(tenant, "steps", int(out.get("steps") or 0))
            self.meter.record(tenant, "tool_calls", int(out.get("tool_calls") or 0))
            if out.get("verified") is True:
                self.meter.record(tenant, "tasks_verified", 1)
        except Exception:
            pass

    def _usage(self, tenant: str) -> tuple[int, dict]:
        limits = self._limits()
        report = self.meter.report()
        quota = None if limits is None else limits.monthly_tasks
        used = report["totals"].get("tasks", 0)
        out = {
            "period": report["period"], "usage": report["tenants"].get(tenant, {}),
            "monthly_tasks_limit": quota,
            "monthly_tasks_remaining": None if quota is None else max(0, quota - used),
        }
        lic = self.license
        if lic is not None:
            expired = lic.valid and limits is COMMUNITY
            out["license"] = {
                "status": "expired" if expired else lic.status, "plan": "community" if (expired or not lic.valid) else lic.plan,
                "expires": lic.expires, "features": sorted(limits.features),
            }
        return 200, out

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
        self.meter.close()
        with self._guard:
            for ledger in self._ledgers.values():
                ledger.close()
            self._ledgers.clear()

    # ---- auth ------------------------------------------------------------------------
    def _authenticate(self, headers: Mapping[str, str]) -> str:
        if not self.keys:                       # anonymous dev mode
            return "dev"
        auth = ""
        for k, v in headers.items():
            if k.lower() == "authorization":
                auth = v
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise ApiError(401, "unauthorized", "missing or malformed Authorization header (use 'Bearer <key>')")
        found = None
        for key, tenant in self.keys.items():   # compare against ALL keys, in constant time per key
            if hmac.compare_digest(key.encode(), token.strip().encode()):
                found = tenant
        if found is None:
            raise ApiError(401, "unauthorized", "invalid API key")
        return found

    # ---- entry point -----------------------------------------------------------------
    def handle(self, method: str, path: str, headers: Mapping[str, str], body: bytes = b"") -> tuple[int, dict]:
        try:
            path = path.split("?", 1)[0]
            if method == "GET" and path == f"/{API_VERSION}/health":
                return 200, {"status": "ok", "version": API_VERSION}
            if method == "GET" and path == f"/{API_VERSION}/openapi.json":
                from .openapi import build_spec
                return 200, build_spec()
            if len(body) > MAX_BODY_BYTES:
                raise ApiError(413, "too_large", f"request body over {MAX_BODY_BYTES} bytes")
            tenant = self._authenticate(headers)
            return self._route(method, path, body, tenant)
        except ApiError as e:
            return _err(e.status, e.code, e.message)
        except Exception:                        # never leak internals
            return _err(500, "internal_error", "internal error")

    def _route(self, method: str, path: str, body: bytes, tenant: str) -> tuple[int, dict]:
        prefix = f"/{API_VERSION}/"
        if not path.startswith(prefix):
            raise ApiError(404, "not_found", "unknown path")
        route = path[len(prefix):].strip("/")
        if route == "tasks" and method == "POST":
            return self._task(tenant, self._json(body))
        if route == "jobs" and method == "POST":
            return self._job_submit(tenant, self._json(body))
        if route.startswith("jobs/") and method == "GET":
            return self._job_get(tenant, route[len("jobs/"):])
        if route == "memory":
            if method == "GET":
                return self._memory_list(tenant)
            if method == "POST":
                return self._memory_add(tenant, self._json(body))
        if route == "usage" and method == "GET":
            return self._usage(tenant)
        if route == "audit" and method == "GET":
            return self._audit(tenant)
        if route == "skills" and method == "GET":
            return self._skills()
        if route == "gateway/preview" and method == "POST":
            return self._preview(tenant, self._json(body))
        if route == "files" and method == "GET":
            return self._files_list(tenant)
        if route.startswith("files/"):
            rel = route[len("files/"):]
            if method == "GET":
                return self._file_get(tenant, rel)
            if method == "PUT":
                return self._file_put(tenant, rel, self._json(body))
        raise ApiError(404, "not_found", "unknown route or method")

    # ---- helpers ---------------------------------------------------------------------
    @staticmethod
    def _json(body: bytes) -> dict:
        try:
            data = json.loads(body.decode("utf-8") or "null")
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "invalid_json", "request body is not valid JSON") from None
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_json", "request body must be a JSON object")
        return data

    @staticmethod
    def _str(data: dict, key: str, limit: int, required: bool = True) -> str:
        v = data.get(key)
        if v is None and not required:
            return ""
        if not isinstance(v, str) or not v.strip():
            raise ApiError(400, "invalid_request", f"'{key}' must be a non-empty string")
        if len(v) > limit:
            raise ApiError(400, "invalid_request", f"'{key}' is too long (limit {limit} characters)")
        return v

    def _checks(self, raw) -> list:
        if raw is None:
            return []
        if not isinstance(raw, list) or len(raw) > self.max_checks:
            raise ApiError(400, "invalid_request", f"'checks' must be a list of at most {self.max_checks} items")
        out = []
        for c in raw:
            if not isinstance(c, dict):
                raise ApiError(400, "invalid_request", "each check must be an object")
            t, p = c.get("type"), c.get("path")
            if not isinstance(p, str) or not p:
                raise ApiError(400, "invalid_request", "each check needs a 'path' string")
            if t == "file_exists":
                out.append(FileExists(p))
            elif t == "no_file":
                out.append(NoFile(p))
            elif t == "file_contains" and isinstance(c.get("text"), str):
                out.append(FileContains(p, c["text"]))
            elif t == "file_equals" and isinstance(c.get("expected"), str):
                out.append(FileEquals(p, c["expected"]))
            else:
                raise ApiError(400, "invalid_request",
                               "check type must be file_exists, no_file, file_contains (text) or file_equals (expected)")
        return out

    # ---- endpoints -------------------------------------------------------------------
    def _parse_task(self, data: dict) -> dict:
        task = self._str(data, "task", self.max_task_chars)
        checks = self._checks(data.get("checks"))
        steps = data.get("max_steps", 8)
        if not isinstance(steps, int) or isinstance(steps, bool) or not 1 <= steps <= self.max_steps_cap:
            raise ApiError(400, "invalid_request", f"'max_steps' must be an integer from 1 to {self.max_steps_cap}")
        opts = {}
        for name, default in (("use_memory", True), ("use_skills", True), ("include_transcript", False), ("use_external", False)):
            v = data.get(name, default)
            if not isinstance(v, bool):
                raise ApiError(400, "invalid_request", f"'{name}' must be true or false")
            opts[name] = v
        return {"task": task, "checks": checks, "steps": steps, **opts}

    def _gateway(self, tenant: str, ws: Workspace) -> Gateway:
        """The only door to the outside for this tenant. Operator policy decides what may leave:
        clean_only = send only questions where nothing identifying was found; allow_abstracted = also send
        questions after identifying parts were replaced. Blocked questions never leave, under either policy."""
        allow = {"allow"} if self.external_policy == "clean_only" else {"allow", "abstracted"}
        return Gateway(
            self.oracle_factory(), vocabulary=Vocabulary.from_workspace(ws.root),
            approver=lambda out: out.decision in allow, approval="always",
            audit=AuditLog(self._tenant_dir(tenant) / "audit.jsonl"),
        )

    def _audit(self, tenant: str) -> tuple[int, dict]:
        path = self._tenant_dir(tenant) / "audit.jsonl"
        events = []
        if path.is_file():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]:
                try:
                    events.append(json.loads(line))
                except ValueError:
                    pass
        return 200, {"events": events}

    def _execute(self, tenant: str, req: dict) -> dict:
        """Run one validated task. The caller must hold the tenant's run lock."""
        ws = self._workspace(tenant)
        tools = build_default_tools(ws)
        if req["use_external"]:
            if self.oracle_factory is None:
                raise ApiError(400, "not_configured", "this server has no external knowledge provider configured")
            tools.update(build_oracle_tool(self._gateway(tenant, ws)))
        agent = Agent(
            self.backend_factory(), tools, max_steps=req["steps"], workspace=ws,
            ledger=self._ledger(tenant) if req["use_memory"] else None,
            skills=self.skills if req["use_skills"] else None,
        )
        result = agent.run(req["task"], checks=req["checks"] or None)
        out = {
            "answer": result.answer, "finished": result.finished, "verified": result.verified,
            "steps": result.steps, "tool_calls": result.tool_calls, "stopped_reason": result.stopped_reason,
            "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail} for c in result.checks],
        }
        if req["include_transcript"]:
            out["transcript"] = result.transcript[2:]
        self._record_usage(tenant, out)
        return out

    def _task(self, tenant: str, data: dict) -> tuple[int, dict]:
        req = self._parse_task(data)
        self._admit(req)
        lock = self._run_lock(tenant)
        if not lock.acquire(blocking=False):
            raise ApiError(409, "busy", "this tenant already has a task running; wait for it to finish")
        try:
            if not self._slots.acquire(blocking=False):
                raise ApiError(429, "too_busy", "the server is at its limit of concurrent tasks; retry shortly")
            try:
                self._consume(tenant)
                try:
                    return 200, self._execute(tenant, req)
                except BaseException:
                    self.meter.refund(tenant, "tasks")
                    raise
            finally:
                self._slots.release()
        finally:
            lock.release()

    # ---- background jobs (for tasks that take minutes) -------------------------------
    def _job_submit(self, tenant: str, data: dict) -> tuple[int, dict]:
        req = self._parse_task(data)
        self._admit(req, job=True)
        with self._guard:
            if any(j["tenant"] == tenant and j["status"] in ("queued", "running") for j in self._jobs.values()):
                raise ApiError(409, "busy", "this tenant already has a job queued or running")
            if sum(j["status"] == "queued" for j in self._jobs.values()) >= self.max_queued_jobs:
                raise ApiError(429, "queue_full", "the job queue is full; retry later")
            self._consume(tenant)
            job_id = secrets.token_urlsafe(12)
            self._jobs[job_id] = {"tenant": tenant, "status": "queued", "submitted": time.time()}
            self._evict_old_jobs()
        self._pool.submit(self._job_worker, job_id, tenant, req)
        return 202, {"job_id": job_id, "status": "queued"}

    def _job_worker(self, job_id: str, tenant: str, req: dict) -> None:
        lock = self._run_lock(tenant)
        with lock:                                        # waits for an in-flight direct task or file write
            self._jobs[job_id]["status"] = "running"
            try:
                result = self._execute(tenant, req)
                update = {"status": "done", "result": result}
            except Exception:
                self.meter.refund(tenant, "tasks")
                update = {"status": "failed", "error": {"code": "internal_error", "message": "the task crashed"}}
        with self._guard:
            self._jobs[job_id].update(update, finished=time.time())

    def _evict_old_jobs(self) -> None:           # caller holds _guard; keep memory bounded
        done = sorted((j["finished"], k) for k, j in self._jobs.items() if "finished" in j)
        while len(self._jobs) > self.max_jobs_kept and done:
            self._jobs.pop(done.pop(0)[1], None)

    def _job_get(self, tenant: str, job_id: str) -> tuple[int, dict]:
        with self._guard:
            job = self._jobs.get(job_id)
            if job is None or job["tenant"] != tenant:       # other tenants' jobs look like they don't exist
                raise ApiError(404, "not_found", "no such job")
            return 200, {"job_id": job_id, **{k: v for k, v in job.items() if k in ("status", "result", "error")}}

    def _memory_list(self, tenant: str) -> tuple[int, dict]:
        entries = self._ledger(tenant).recent(limit=50)
        return 200, {"entries": [
            {"id": e.id, "kind": e.kind, "text": e.text, "source": e.source, "confidence": e.confidence}
            for e in entries]}

    def _memory_add(self, tenant: str, data: dict) -> tuple[int, dict]:
        kind = data.get("kind")
        if kind not in MEMORY_KINDS:
            raise ApiError(400, "invalid_request", f"'kind' must be one of {list(MEMORY_KINDS)}")
        text = self._str(data, "text", 1000)
        return 201, {"id": self._ledger(tenant).add(kind, text, source="api", confidence=0.9)}

    def _skills(self) -> tuple[int, dict]:
        if self.skills is None:
            return 200, {"skills": []}
        return 200, {"skills": [{"name": n, "description": self.skills.get(n).description} for n in self.skills.names()]}

    def _preview(self, tenant: str, data: dict) -> tuple[int, dict]:
        question = self._str(data, "question", 5000)
        terms = data.get("terms", [])
        if not isinstance(terms, list) or len(terms) > 50 or not all(isinstance(t, str) and len(t) <= 100 for t in terms):
            raise ApiError(400, "invalid_request", "'terms' must be a list of at most 50 short strings")
        ws = self._workspace(tenant)
        gw = Gateway(FakeOracle(), vocabulary=Vocabulary.from_workspace(ws.root, extra=terms), approval="never")
        o = gw.prepare(question)           # pure: nothing is ever sent anywhere by this endpoint
        return 200, {"decision": o.decision, "text": o.text, "findings": o.findings, "reasons": o.reasons}

    def _files_list(self, tenant: str) -> tuple[int, dict]:
        root = self._workspace(tenant).root
        files = sorted(str(p.relative_to(root)).replace("\\", "/") for p in root.rglob("*") if p.is_file())
        return 200, {"files": files[:1000]}

    def _file_path(self, tenant: str, rel: str) -> Path:
        if not rel:
            raise ApiError(400, "invalid_path", "a file path is required")
        try:
            return self._workspace(tenant).resolve(rel)
        except ToolError:
            raise ApiError(400, "invalid_path", "path is outside the workspace") from None

    def _file_get(self, tenant: str, rel: str) -> tuple[int, dict]:
        p = self._file_path(tenant, rel)
        if not p.is_file():
            raise ApiError(404, "not_found", "no such file")
        if p.stat().st_size > self.max_file_bytes:
            raise ApiError(413, "too_large", f"file is over {self.max_file_bytes} bytes")
        return 200, {"path": rel, "content": p.read_text(encoding="utf-8", errors="replace")}

    def _file_put(self, tenant: str, rel: str, data: dict) -> tuple[int, dict]:
        p = self._file_path(tenant, rel)
        content = data.get("content")
        if not isinstance(content, str):
            raise ApiError(400, "invalid_request", "'content' must be a string")
        if len(content.encode("utf-8")) > self.max_file_bytes:
            raise ApiError(413, "too_large", f"content is over {self.max_file_bytes} bytes")
        lock = self._run_lock(tenant)
        if not lock.acquire(blocking=False):
            raise ApiError(409, "busy", "a task is running for this tenant; try again when it finishes")
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        finally:
            lock.release()
        return 200, {"path": rel, "bytes": len(content.encode("utf-8"))}
