"""Usage metering: how much each tenant used each month, stored in a local SQLite file.

    meter = UsageMeter("lattice_data/usage.db")
    if not meter.try_consume("acme", "tasks", limit=5000):   # quota check and count in ONE atomic step
        ...refuse (402)...
    meter.record("acme", "steps", 7)
    meter.report()      # {"period": "2026-12", "totals": {...}, "tenants": {"acme": {...}}}

Design:
  * Counts are per calendar month (UTC), per tenant, per metric. A new month starts at zero by itself.
  * `try_consume` checks the ACCOUNT-wide total (all tenants together) against the limit, because a license limit is
    for the customer, not for one tenant. Check and increment happen in one transaction, so concurrent requests
    cannot both slip past the last unit.
  * Metrics are plain strings; this module does not know what they mean.
  * It counts what the server did. It is evidence for a bill, not a payment system.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    period TEXT NOT NULL,
    tenant TEXT NOT NULL,
    metric TEXT NOT NULL,
    count  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (period, tenant, metric)
);
"""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class UsageMeter:
    def __init__(self, path: str | Path = ":memory:", clock: Callable[[], datetime] = _utc_now):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)   # we manage transactions
        self.db.executescript(_SCHEMA)

    def period(self) -> str:
        return self._clock().strftime("%Y-%m")

    def _add(self, tenant: str, metric: str, n: int) -> None:
        self.db.execute(
            "INSERT INTO usage(period, tenant, metric, count) VALUES (?,?,?,?) "
            "ON CONFLICT(period, tenant, metric) DO UPDATE SET count = MAX(0, count + excluded.count)",
            (self.period(), tenant, metric, n),
        )

    @staticmethod
    def _check(tenant: str, metric: str, n: int) -> None:
        if not tenant or not metric or not isinstance(n, int) or isinstance(n, bool):
            raise ValueError("tenant and metric must be non-empty and n an integer")

    def record(self, tenant: str, metric: str, n: int = 1) -> None:
        self._check(tenant, metric, n)
        with self._lock:
            self._add(tenant, metric, n)

    def refund(self, tenant: str, metric: str, n: int = 1) -> None:
        """Take back units that were counted for work that did not happen (a crash before it started)."""
        self._check(tenant, metric, n)
        with self._lock:
            self._add(tenant, metric, -abs(n))

    def total(self, metric: str, tenant: str | None = None, period: str | None = None) -> int:
        sql, params = "SELECT COALESCE(SUM(count), 0) FROM usage WHERE period=? AND metric=?", [period or self.period(), metric]
        if tenant is not None:
            sql, params = sql + " AND tenant=?", params + [tenant]
        with self._lock:
            return self.db.execute(sql, params).fetchone()[0]

    def try_consume(self, tenant: str, metric: str, limit: int | None, n: int = 1) -> bool:
        """Count `n` units unless that would pass `limit` (account-wide, this month). None = no limit."""
        self._check(tenant, metric, n)
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                if limit is not None:
                    used = self.db.execute("SELECT COALESCE(SUM(count), 0) FROM usage WHERE period=? AND metric=?",
                                           (self.period(), metric)).fetchone()[0]
                    if used + n > limit:
                        self.db.execute("ROLLBACK")
                        return False
                self._add(tenant, metric, n)
                self.db.execute("COMMIT")
                return True
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def report(self, period: str | None = None) -> dict:
        period = period or self.period()
        with self._lock:
            rows = self.db.execute("SELECT tenant, metric, count FROM usage WHERE period=? ORDER BY tenant, metric", (period,)).fetchall()
        tenants: dict[str, dict[str, int]] = {}
        totals: dict[str, int] = {}
        for tenant, metric, count in rows:
            tenants.setdefault(tenant, {})[metric] = count
            totals[metric] = totals.get(metric, 0) + count
        return {"period": period, "totals": totals, "tenants": tenants}

    def close(self) -> None:
        with self._lock:
            self.db.close()
