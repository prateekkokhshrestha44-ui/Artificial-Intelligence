# Scaling and deployment notes

## What is true today
* One process, a thread per request, a small pool of workers for tasks (`--max-concurrent`, default 2).
* A tenant runs ONE task at a time; other tenants run in parallel up to the pool size. Excess submissions get
  409 (same tenant busy) or 429 (server full / queue full).
* State is per tenant on disk: `data_dir/tenants/<tenant>/{workspace, ledger.db}`. No shared tables.
* Jobs (`/v1/jobs`) live in memory: a restart forgets them (the files and memory they wrote remain).
* The model is the bottleneck: a local 3B model on CPU takes tens of seconds per step. Capacity = how many
  model calls your hardware can serve at once, not how many HTTP requests Python can accept.

## How it grows (in order of effort)
1. **Bigger box / GPU, raise `--max-concurrent`.** Match it to what Ollama can serve in parallel.
2. **Several processes, shard by tenant.** Because tenants share nothing, put a reverse proxy in front and route
   each tenant to a fixed process (hash of tenant). No code change needed.
3. **Durable jobs.** Move the in-memory job table to SQLite/Postgres and run workers as separate processes.
   The service layer already separates "validate", "execute" and "store result", so this is a contained change.
4. **Hosted models.** `backend_factory` is the seam: return any `ModelBackend` (a cloud model instead of Ollama).
   The gateway and verification are unchanged because they do not depend on which model runs.

## Deploying
* `docker build -t lattice .` then run with `-e LATTICE_API_KEYS="<key>:<tenant>"` and a volume on `/data`.
  Point it at your model server with `-e LATTICE_OLLAMA_HOST=...`. (The Dockerfile has not been run by the author
  of this repo yet; treat the first build as a test.)
* Put TLS (HTTPS) in front with a reverse proxy such as Caddy or nginx. The built-in server speaks plain HTTP.
* Keys come from the environment or a secrets manager, never the image or the repo. Rotate by restarting with new keys.
* Back up `/data` (it holds every tenant's files and memory).

## Known limits (honest list)
* `file_matches` regex checks are not exposed over HTTP (a hostile pattern can hang a worker).
* No rate limiting per key beyond the concurrency caps; add it at the proxy.
* No usage metering yet; needed before charging customers by usage.
* The Python `http.server` is fine for a pilot, not for the open internet; use a proper server (e.g. uvicorn/gunicorn)
  once you need it. The service layer is framework-independent for exactly this reason.
