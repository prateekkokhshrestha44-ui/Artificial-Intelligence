# Licensing and metering

Two independent, dependency-free pieces. Neither is wired into the server yet (that is the next patch).

## Licenses (`lattice/licensing.py`, `lattice/ed25519.py`)
A license is a small signed document: customer, plan, issue and expiry dates, and limits (`max_tenants`,
`monthly_tasks`, `features`). You sign it with your PRIVATE key. The product contains only your PUBLIC key, so it can
check a license but cannot make one. Verification works offline.

### One-time setup (on your own computer)
    python -m lattice.licensing keygen --out vendor-private.key
Copy the printed public key into `VENDOR_PUBLIC_KEY_HEX` in `lattice/licensing.py`, then rebuild what you ship.
Back up `vendor-private.key` somewhere safe and add `*.key` to `.gitignore`. If you lose it you cannot issue licenses
for the current public key; if it leaks, anyone can mint licenses and you must change keys and re-issue.

### For each customer
    python -m lattice.licensing issue --key vendor-private.key --customer "Acme Ltd" --plan team --days 365 \
        --max-tenants 5 --monthly-tasks 5000 --feature external --feature jobs > acme-license.txt
    python -m lattice.licensing verify --license-file acme-license.txt --public-key <your public key hex>
The customer sets `LATTICE_LICENSE` (the text) or `LATTICE_LICENSE_FILE` (a path) where the server runs.

### What happens when something is wrong
No license, a corrupt one, an edited one, one signed by a different key, or an expired one all give the COMMUNITY limits
(1 tenant, 100 tasks a month, no features, which is an example free tier you should change), with the reason. It never
crashes and never grants more than the community limits.

### Honest limit
This is licensing, not copy protection. The product is Python source on the customer's machine, so someone determined
can remove the check. A signed key stops casual sharing and puts customer, plan and expiry on record. Do not describe
it as DRM. If you need enforcement beyond contract and trust, that takes a hosted service you control.

## Metering (`lattice/metering.py`)
Counts usage per tenant, per metric (for example `tasks`, `steps`), per calendar month (UTC), in a SQLite file.
`try_consume(tenant, "tasks", limit)` checks the account-wide monthly total and counts in one atomic step, so parallel
requests cannot go past the last unit (tested with 8 threads). `report()` gives the numbers for a bill or a usage page.
It records what the server did; it is not a payment system.

## Next (needs the server code)
* Refuse to start if the configured tenants exceed `max_tenants`.
* Count each task; answer 402 `quota_exceeded` past `monthly_tasks`; refund the count if the server fails.
* Gate features (`external`, `jobs`) by license.
* `GET /v1/usage` for each tenant, and a usage report command for you.

## Enforcement in the server (Step 7b)

`python -m lattice.server` loads the license (`LATTICE_LICENSE` or `LATTICE_LICENSE_FILE`) and prints its status at start-up.

| Situation | Result |
|---|---|
| More API-key tenants than `max_tenants` | the server refuses to start |
| Monthly task limit reached (account-wide) | `402 quota_exceeded` |
| `/v1/jobs` or `use_external` without that feature | `403 feature_not_licensed` |
| License expired while running | community limits apply immediately |
| No valid license | community: 1 tenant, 100 tasks/month, no features |

A task that fails before doing its work (busy, crash) is refunded. `GET /v1/usage` shows this month's usage, what is left and the plan (never the customer name).
Command line: `--license-status`, `--usage-report`. Usage is stored in `DATA_DIR/usage.db`.
