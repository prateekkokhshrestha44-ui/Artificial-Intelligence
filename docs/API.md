# Lattice HTTP API (v1)

Run it (no dependencies beyond Python):

    python -m lattice.server --new-key acme            # prints a key:tenant pair; keep it secret
    set LATTICE_API_KEYS=<key>:acme                    # Windows (use export on Linux/macOS)
    python -m lattice.server --data-dir ./lattice_data --skills skills --cpu

No keys => the server refuses to start. For local experiments only: `--dev-anonymous` (loopback only).
All requests except `/v1/health` need `Authorization: Bearer <key>`. Each key belongs to one tenant;
tenants have separate files and separate memory.

| Method & path | Purpose |
|---|---|
| GET `/v1/health` | liveness, no auth |
| POST `/v1/tasks` | run a task: `{task, checks?, max_steps?, use_memory?, use_skills?, include_transcript?}` |
| POST `/v1/jobs`, GET `/v1/jobs/<id>` | same body as tasks, but returns `202 {job_id}` at once; poll until `status` is `done` or `failed` |
| GET `/v1/openapi.json` | machine-readable API description (no auth); generate clients from it |
| GET / POST `/v1/memory` | list / add (`kind`: decision, fact, next_step; stored with source `api`) |
| GET `/v1/audit` | last 50 external-question events for the tenant: what was sent (already abstracted), what was blocked or denied |
| GET `/v1/skills` | skills available |
| POST `/v1/gateway/preview` | `{question, terms?}` -> what WOULD leave the machine (nothing is sent) |
| GET `/v1/files`, GET/PUT `/v1/files/<path>` | tenant workspace files (jailed, size-capped) |

Checks: `{"type":"file_exists|no_file","path":..}`, `{"type":"file_contains","path":..,"text":..}`,
`{"type":"file_equals","path":..,"expected":..}`. Regex checks are not offered over HTTP (ReDoS risk).
A task response has `finished` (the model said done) and `verified` (your checks passed, decided by code).

Errors: `{"error":{"code","message"}}` with 400 invalid, 401 auth, 404, 409 tenant busy, 413 too large,
429 server at its concurrent-task limit or job queue full, 500 generic (no internals).

Python: `LatticeClient(...).run_job("...")` waits for a background job; `LatticeClient("http://127.0.0.1:8765", key).run_task("...", checks=[...])`.

Scaling notes: one task per tenant at a time, a global cap on concurrent tasks; state is per-tenant on disk,
so tenants can be sharded across processes. Next steps: a job queue for long tasks, TLS via a reverse proxy.

## External knowledge (off by default)

Start the server with `--external deepseek` (key in `DEEPSEEK_API_KEY`) and send `"use_external": true` in a task.
The agent then gets an `ask_external` tool, and every question passes the privacy gateway. There is no human at a
terminal over HTTP, so the OPERATOR chooses the policy with `--external-policy`:

* `clean_only` (default): send a question only if nothing identifying was found in it. Anything that needed
  abstracting is not sent.
* `allow_abstracted`: also send questions after identifying parts (names, paths, IPs, secrets, project words
  learned from the tenant's files) were replaced.

Blocked questions (code, stack traces, too long, could not be cleaned) never leave under either policy. Every
attempt is recorded per tenant (`GET /v1/audit`): a hash of the original and the exact text that was sent.
