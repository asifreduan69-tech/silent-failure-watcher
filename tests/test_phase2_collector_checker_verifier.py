"""Phase 2 Tests: Collector, Checker & Verifier across all 6 sample cases:
healthy, missing, duplicate, delayed, refunded, and unreadable/stale data.
"""

from __future__ import annotations

import datetime
from pathlib import Path

from watcher.collectors.csv_payments import CsvPaymentCollector
from watcher.collectors.supabase_orders import JsonFixtureOrderCollector
from watcher.state_db import WatcherStateDB
from watcher.verifier import run_check_and_verify

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"
UTC = datetime.timezone.utc


def test_healthy_missing_duplicate_delayed_and_refunded_with_10m_grace(tmp_path: Path) -> None:
    state_db = WatcherStateDB(tmp_path / "state.sqlite")
    t0 = datetime.datetime(2026, 12, 31, 10, 15, 0, tzinfo=UTC)
    t1 = t0 + datetime.timedelta(minutes=11)  # Past 10-minute grace window

    payments_col = CsvPaymentCollector(SAMPLE_DIR / "payments.csv", max_data_age_minutes=60, now_fn=lambda: t0)
    orders_initial = JsonFixtureOrderCollector(SAMPLE_DIR / "orders_initial.json")

    # Run 1 at t0: PAY-1001 healthy, PAY-1005 refunded (ignored), PAY-1006 failed (ignored)
    # PAY-1002 (missing), PAY-1003 (duplicate), PAY-1004 (delayed) -> ALL start as 'candidate' (NO alerts yet!)
    r1 = run_check_and_verify(
        state_db=state_db,
        payment_collector=payments_col,
        order_collector=orders_initial,
        grace_minutes=10,
        now=t0,
    )
    assert r1.run_status == "ok"
    assert r1.newly_confirmed == []  # Zero alerts before grace period!
    cand_map = {c["payment_id"]: c["issue_type"] for c in r1.candidates}
    assert cand_map == {
        "PAY-1002": "missing_order",
        "PAY-1003": "duplicate_order",
        "PAY-1004": "missing_order",
    }
    assert "PAY-1001" not in cand_map  # Healthy
    assert "PAY-1005" not in cand_map  # Refunded -> zero false alarm
    assert "PAY-1006" not in cand_map  # Failed payment -> ignored

    # Run 2 at t0 + 11m using orders_after_delay.json (PAY-1004's delayed order arrived!)
    payments_col_t1 = CsvPaymentCollector(SAMPLE_DIR / "payments.csv", max_data_age_minutes=60, now_fn=lambda: t1)
    orders_after = JsonFixtureOrderCollector(SAMPLE_DIR / "orders_after_delay.json")
    r2 = run_check_and_verify(
        state_db=state_db,
        payment_collector=payments_col_t1,
        order_collector=orders_after,
        grace_minutes=10,
        now=t1,
    )
    assert r2.run_status == "ok"
    confirmed_map = {c["payment_id"]: c["issue_type"] for c in r2.newly_confirmed}
    assert confirmed_map == {
        "PAY-1002": "missing_order",
        "PAY-1003": "duplicate_order",
    }
    resolved_ids = [x["payment_id"] for x in r2.resolved_during_grace]
    assert resolved_ids == ["PAY-1004"]  # Delayed order resolved with ZERO false alarm!

    # Run 3 immediately after -> already confirmed, MUST NOT duplicate confirmed list!
    r3 = run_check_and_verify(
        state_db=state_db,
        payment_collector=payments_col_t1,
        order_collector=orders_after,
        grace_minutes=10,
        now=t1 + datetime.timedelta(minutes=5),
    )
    assert r3.newly_confirmed == []


def test_unreadable_corrupt_csv_reports_failed_never_healthy(tmp_path: Path) -> None:
    state_db = WatcherStateDB(tmp_path / "state.sqlite")
    bad_col = CsvPaymentCollector(SAMPLE_DIR / "payments_corrupt.csv")
    orders_col = JsonFixtureOrderCollector(SAMPLE_DIR / "orders_initial.json")

    res = run_check_and_verify(
        state_db=state_db,
        payment_collector=bad_col,
        order_collector=orders_col,
        grace_minutes=10,
    )
    assert res.run_status == "failed"
    assert "missing required column" in res.error_detail.lower()
    runs = state_db.list_runs()
    assert runs[0]["status"] == "failed"


def test_stale_payment_export_reports_stale_data_never_healthy(tmp_path: Path) -> None:
    state_db = WatcherStateDB(tmp_path / "state.sqlite")
    stale_now = datetime.datetime(2026, 12, 31, 14, 0, 0, tzinfo=UTC)  # ~4 hours after newest payment
    stale_col = CsvPaymentCollector(SAMPLE_DIR / "payments.csv", max_data_age_minutes=60, now_fn=lambda: stale_now)
    orders_col = JsonFixtureOrderCollector(SAMPLE_DIR / "orders_initial.json")

    res = run_check_and_verify(
        state_db=state_db,
        payment_collector=stale_col,
        order_collector=orders_col,
        grace_minutes=10,
        now=stale_now,
    )
    assert res.run_status == "stale_data"
    assert "stale" in res.error_detail.lower()
    assert state_db.list_runs()[0]["status"] == "stale_data"
