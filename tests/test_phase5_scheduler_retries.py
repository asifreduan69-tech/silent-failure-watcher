"""Phase 5 Tests: Retries, Full Cycle Run Logs (No PII), Failure Alerts & Schedule Loop."""

from __future__ import annotations

import datetime
from pathlib import Path

from watcher.collectors.base import CollectionError
from watcher.collectors.csv_payments import CsvPaymentCollector
from watcher.collectors.supabase_orders import JsonFixtureOrderCollector
from watcher.config import WatcherConfig
from watcher.scheduler import run_schedule_loop, run_watcher_cycle
from watcher.state_db import WatcherStateDB
from watcher.telegram_bot import FakeTelegramTransport

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"
UTC = datetime.timezone.utc


class FlakyPaymentCollector:
    def __init__(self, inner, fail_times: int) -> None:
        self.inner = inner
        self.fail_times = fail_times
        self.calls = 0

    def fetch_payments(self):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise CollectionError(f"Transient network glitch #{self.calls}")
        return self.inner.fetch_payments()


def test_transient_collector_error_retries_and_succeeds(tmp_path: Path) -> None:
    cfg = WatcherConfig.load()
    db = WatcherStateDB(tmp_path / "state.sqlite")
    t0 = datetime.datetime(2026, 12, 31, 10, 15, 0, tzinfo=UTC)
    flaky = FlakyPaymentCollector(
        CsvPaymentCollector(SAMPLE_DIR / "payments.csv", max_data_age_minutes=60, now_fn=lambda: t0),
        fail_times=2,
    )
    tg = FakeTelegramTransport()
    rep = run_watcher_cycle(
        config=cfg,
        state_db=db,
        payment_collector=flaky,
        order_collector=JsonFixtureOrderCollector(SAMPLE_DIR / "orders_initial.json"),
        llm=None,
        telegram=tg,
        now=t0,
        sleep_fn=lambda _: None,
    )
    assert rep.verification.run_status == "ok"
    assert flaky.calls == 3
    assert rep.failure_alert_sent is False


def test_persistent_collector_failure_alerts_owner_never_healthy(tmp_path: Path) -> None:
    cfg = WatcherConfig.load()
    db = WatcherStateDB(tmp_path / "state.sqlite")
    t0 = datetime.datetime(2026, 12, 31, 10, 15, 0, tzinfo=UTC)
    always_fail = FlakyPaymentCollector(
        CsvPaymentCollector(SAMPLE_DIR / "payments.csv", max_data_age_minutes=60, now_fn=lambda: t0),
        fail_times=5,
    )
    tg = FakeTelegramTransport()
    rep = run_watcher_cycle(
        config=cfg,
        state_db=db,
        payment_collector=always_fail,
        order_collector=JsonFixtureOrderCollector(SAMPLE_DIR / "orders_initial.json"),
        llm=None,
        telegram=tg,
        now=t0,
        sleep_fn=lambda _: None,
    )
    assert rep.verification.run_status == "failed"
    assert rep.failure_alert_sent is True
    assert len(tg.sent) == 1
    assert "Do not assume the store is healthy" in tg.sent[0].text


def test_schedule_loop_runs_configured_iterations(tmp_path: Path) -> None:
    cfg = WatcherConfig.load()
    ticks: list[int] = []
    ran = run_schedule_loop(
        config=cfg,
        cycle_fn=lambda: ticks.append(1),  # type: ignore[arg-type,return-value]
        max_iterations=3,
        sleep_fn=lambda _: None,
    )
    assert ran == 3
    assert len(ticks) == 3
