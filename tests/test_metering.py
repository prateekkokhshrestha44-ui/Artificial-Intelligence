import threading
from datetime import datetime, timezone

import pytest

from lattice.metering import UsageMeter


class Clock:
    def __init__(self, y=2026, m=12, d=7):
        self.now = datetime(y, m, d, 12, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


def test_record_total_and_report():
    m = UsageMeter(clock=Clock())
    m.record("acme", "tasks"); m.record("acme", "tasks"); m.record("acme", "steps", 7); m.record("globex", "tasks")
    assert m.total("tasks") == 3 and m.total("tasks", tenant="acme") == 2 and m.total("steps") == 7
    assert m.report() == {"period": "2026-12", "totals": {"steps": 7, "tasks": 3},
                          "tenants": {"acme": {"steps": 7, "tasks": 2}, "globex": {"tasks": 1}}}


def test_a_new_month_starts_at_zero_and_old_months_remain():
    clock = Clock()
    m = UsageMeter(clock=clock)
    m.record("acme", "tasks", 5)
    clock.now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert m.total("tasks") == 0 and m.report()["period"] == "2027-01"
    assert m.total("tasks", period="2026-12") == 5 and m.report("2026-12")["totals"] == {"tasks": 5}


def test_quota_is_account_wide_exact_and_refusal_changes_nothing():
    m = UsageMeter(clock=Clock())
    assert m.try_consume("acme", "tasks", 3) and m.try_consume("globex", "tasks", 3) and m.try_consume("acme", "tasks", 3)
    assert not m.try_consume("globex", "tasks", 3)
    assert m.total("tasks") == 3
    assert not m.try_consume("acme", "tasks", 3, n=2) and m.total("tasks") == 3
    assert m.try_consume("acme", "tasks", None)                                   # no limit
    assert m.try_consume("acme", "tasks", 0) is False


def test_quota_resets_with_the_month():
    clock = Clock()
    m = UsageMeter(clock=clock)
    assert m.try_consume("acme", "tasks", 1) and not m.try_consume("acme", "tasks", 1)
    clock.now = datetime(2027, 1, 2, tzinfo=timezone.utc)
    assert m.try_consume("acme", "tasks", 1)


def test_concurrent_requests_cannot_exceed_the_limit():
    m = UsageMeter(clock=Clock())
    wins = []

    def work(i):
        for _ in range(50):
            if m.try_consume(f"t{i}", "tasks", 100):
                wins.append(1)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert len(wins) == 100 and m.total("tasks") == 100


def test_refund_never_goes_below_zero():
    m = UsageMeter(clock=Clock())
    m.record("acme", "tasks", 2)
    m.refund("acme", "tasks"); m.refund("acme", "tasks", 5)
    assert m.total("tasks") == 0
    assert m.try_consume("acme", "tasks", 1)


@pytest.mark.parametrize("args", [("", "tasks", 1), ("acme", "", 1), ("acme", "tasks", 1.5), ("acme", "tasks", True)])
def test_bad_arguments_are_refused(args):
    with pytest.raises(ValueError):
        UsageMeter(clock=Clock()).record(*args)


def test_counts_survive_a_restart(tmp_path):
    path = tmp_path / "sub" / "usage.db"
    m = UsageMeter(path, clock=Clock())
    m.record("acme", "tasks", 4)
    m.close()
    assert UsageMeter(path, clock=Clock()).total("tasks", tenant="acme") == 4
