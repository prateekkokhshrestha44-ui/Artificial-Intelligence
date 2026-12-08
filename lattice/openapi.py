"""The API description (OpenAPI 3.0), served at GET /v1/openapi.json.

Customers can feed it to any code generator to get a typed client in their own language.
tests/test_jobs_openapi.py checks that every documented route really exists.
"""
from __future__ import annotations

_ERR = {"description": "Error", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}
_SEC = [{"bearerAuth": []}]


def _op(summary, body=None, ok="200", ok_desc="OK", schema=None, errors=("401",), params=None, secure=True):
    op = {"summary": summary, "responses": {ok: {"description": ok_desc}}}
    if schema:
        op["responses"][ok]["content"] = {"application/json": {"schema": schema}}
    for e in errors:
        op["responses"][e] = _ERR
    if body:
        op["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
    if params:
        op["parameters"] = params
    op["security"] = _SEC if secure else []
    return op


def _ref(n): return {"$ref": f"#/components/schemas/{n}"}


_PATH_PARAM = lambda name: [{"name": name, "in": "path", "required": True, "schema": {"type": "string"}}]


def build_spec() -> dict:
    return {
        "openapi": "3.0.3",
        "info": {"title": "Lattice API", "version": "1", "description": "Local-first agent: tasks verified by code, tenant-isolated memory and files, privacy-gated knowledge."},
        "components": {
            "securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}},
            "schemas": {
                "Error": {"type": "object", "properties": {"error": {"type": "object", "properties": {"code": {"type": "string"}, "message": {"type": "string"}}}}},
                "Check": {"type": "object", "required": ["type", "path"], "properties": {
                    "type": {"type": "string", "enum": ["file_exists", "no_file", "file_contains", "file_equals"]},
                    "path": {"type": "string"}, "text": {"type": "string"}, "expected": {"type": "string"}}},
                "TaskRequest": {"type": "object", "required": ["task"], "properties": {
                    "task": {"type": "string"}, "checks": {"type": "array", "items": _ref("Check")},
                    "max_steps": {"type": "integer", "minimum": 1}, "use_memory": {"type": "boolean"},
                    "use_skills": {"type": "boolean"}, "use_external": {"type": "boolean", "description": "let the agent ask the server's external model, through the privacy gateway"}, "include_transcript": {"type": "boolean"}}},
                "TaskResult": {"type": "object", "properties": {
                    "answer": {"type": "string"}, "finished": {"type": "boolean", "description": "the model said it was done"},
                    "verified": {"type": "boolean", "nullable": True, "description": "your checks passed, decided by code"},
                    "steps": {"type": "integer"}, "tool_calls": {"type": "integer"}, "stopped_reason": {"type": "string", "nullable": True},
                    "checks": {"type": "array", "items": {"type": "object"}}}},
                "Job": {"type": "object", "properties": {
                    "job_id": {"type": "string"}, "status": {"type": "string", "enum": ["queued", "running", "done", "failed"]},
                    "result": _ref("TaskResult"), "error": {"type": "object"}}},
                "MemoryAdd": {"type": "object", "required": ["kind", "text"], "properties": {
                    "kind": {"type": "string", "enum": ["decision", "fact", "next_step"]}, "text": {"type": "string"}}},
                "PreviewRequest": {"type": "object", "required": ["question"], "properties": {
                    "question": {"type": "string"}, "terms": {"type": "array", "items": {"type": "string"}}}},
                "FileWrite": {"type": "object", "required": ["content"], "properties": {"content": {"type": "string"}}},
            },
        },
        "paths": {
            "/v1/health": {"get": _op("Liveness check (no auth)", errors=(), secure=False)},
            "/v1/openapi.json": {"get": _op("This document (no auth)", errors=(), secure=False)},
            "/v1/tasks": {"post": _op("Run a task and wait for the result", _ref("TaskRequest"), schema=_ref("TaskResult"), errors=("400", "401", "402", "403", "409", "429"))},
            "/v1/jobs": {"post": _op("Start a task in the background", _ref("TaskRequest"), ok="202", ok_desc="Accepted", schema=_ref("Job"), errors=("400", "401", "402", "403", "409", "429"))},
            "/v1/jobs/{job_id}": {"get": _op("Poll a background job", schema=_ref("Job"), errors=("401", "404"), params=_PATH_PARAM("job_id"))},
            "/v1/memory": {
                "get": _op("List recent memory entries"),
                "post": _op("Add a memory entry", _ref("MemoryAdd"), ok="201", errors=("400", "401"))},
            "/v1/usage": {"get": _op("This month's usage for this tenant, the task limit and what is left, and the license summary")},
            "/v1/audit": {"get": _op("Last 50 external-question events for this tenant (what was sent, what was blocked)")},
            "/v1/skills": {"get": _op("List available skills")},
            "/v1/gateway/preview": {"post": _op("Show what the privacy gateway would let out (sends nothing)", _ref("PreviewRequest"), errors=("400", "401"))},
            "/v1/files": {"get": _op("List workspace files")},
            "/v1/files/{path}": {
                "get": _op("Read a file", errors=("400", "401", "404", "413"), params=_PATH_PARAM("path")),
                "put": _op("Write a file", _ref("FileWrite"), errors=("400", "401", "409", "413"), params=_PATH_PARAM("path"))},
        },
    }
