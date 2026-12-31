"""Phase 3 Tests: PII Masking, Prompt-Injection Resistance, 'Cause unknown' Fallback,
and Single-Alert Telegram Reporting (including run failure alerts).
"""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Type, TypeVar

from pydantic import BaseModel

from watcher.collectors.csv_payments import CsvPaymentCollector
from watcher.collectors.supabase_orders import JsonFixtureOrderCollector
from watcher.investigator import InvestigatorLLMOutput, investigate_incident
from watcher.state_db import WatcherStateDB
from watcher.telegram_bot import FakeTelegramTransport, send_incident_alert_once, send_run_failure_alert
from watcher.verifier import run_check_and_verify

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"
UTC = datetime.timezone.utc
T = TypeVar("T", bound=BaseModel)


class SpyMockLLM:
    def __init__(self) -> None:
        self.received_payloads: list[str] = []

    def generate_structured(self, system_prompt: str, user_payload: str, schema: Type[T]) -> T:
        self.received_payloads.append(user_payload)
        if "shipping_zone" in user_payload:
            out = InvestigatorLLMOutput(
                what_happened="Customer paid 1850 BDT, but the order was not saved in the database.",
                evidence=["SupabaseInsertError: column \"shipping_zone\" violates not-null constraint"],
                likely_cause="The order creation code failed because the shipping_zone field was missing, while still returning HTTP 200.",
                confidence="high",
            )
        else:
            out = InvestigatorLLMOutput(
                what_happened="Customer paid 3000 BDT, and two duplicate orders were created.",
                evidence=["duplicate webhook retry received; no UNIQUE constraint on orders.payment_id"],
                likely_cause="A retried payment webhook inserted a second order because payment_id has no unique constraint.",
                confidence="high",
            )
        return schema.model_validate(out.model_dump())


def test_pii_is_masked_before_llm_and_single_telegram_alert(tmp_path: Path) -> None:
    state_db = WatcherStateDB(tmp_path / "state.sqlite")
    t0 = datetime.datetime(2026, 12, 31, 10, 15, 0, tzinfo=UTC)
    t1 = t0 + datetime.timedelta(minutes=11)

    pcol0 = CsvPaymentCollector(SAMPLE_DIR / "payments.csv", max_data_age_minutes=60, now_fn=lambda: t0)
    pcol1 = CsvPaymentCollector(SAMPLE_DIR / "payments.csv", max_data_age_minutes=60, now_fn=lambda: t1)
    run_check_and_verify(state_db=state_db, payment_collector=pcol0, order_collector=JsonFixtureOrderCollector(SAMPLE_DIR / "orders_initial.json"), grace_minutes=10, now=t0)
    r2 = run_check_and_verify(state_db=state_db, payment_collector=pcol1, order_collector=JsonFixtureOrderCollector(SAMPLE_DIR / "orders_after_delay.json"), grace_minutes=10, now=t1)

    spy_llm = SpyMockLLM()
    tg = FakeTelegramTransport()

    for inc in r2.newly_confirmed:
        report = investigate_incident(
            state_db=state_db,
            incident=inc,
            llm=spy_llm,
            logs_path=SAMPLE_DIR / "app_logs.txt",
        )
        assert report.what_happened
        assert report.who_is_affected
        assert report.amount
        assert report.evidence
        assert report.confidence in {"high", "medium", "low"}

        # First alert sends; second alert on same incident MUST be deduplicated
        sent1 = send_incident_alert_once(state_db=state_db, incident=inc, report=report, transport=tg, owner_chat_id="999")
        assert sent1 is not None
        refreshed = state_db.get_incident(inc["payment_id"], inc["issue_type"])
        sent2 = send_incident_alert_once(state_db=state_db, incident=refreshed, report=report, transport=tg, owner_chat_id="999")
        assert sent2 is None

    assert len(tg.sent) == 2  # Exactly 1 alert for PAY-1002 and 1 alert for PAY-1003

    # Verify ZERO raw PII ever reached the LLM!
    combined_llm_in = "\n".join(spy_llm.received_payloads)
    for raw_pii in ("tanvir@example.com", "01700000002", "Tanvir Ahmed", "rafi@example.com", "Rafi Islam"):
        assert raw_pii not in combined_llm_in
    assert "[EMAIL_1]" in combined_llm_in
    assert "[PHONE_1]" in combined_llm_in


def test_weak_evidence_returns_cause_unknown(tmp_path: Path) -> None:
    state_db = WatcherStateDB(tmp_path / "state.sqlite")
    t0 = datetime.datetime(2026, 12, 31, 10, 15, 0, tzinfo=UTC)
    inc = state_db.upsert_candidate_or_update(
        payment_id="PAY-9999", issue_type="missing_order", amount="500", currency="BDT",
        customer_name="Unknown Case", customer_email="u@example.com", customer_phone="01711111111",
        matched_order_ids=[], now=t0,
    )
    report = investigate_incident(
        state_db=state_db,
        incident=inc,
        llm=SpyMockLLM(),
        logs_path=SAMPLE_DIR / "app_logs.txt",  # No lines mention PAY-9999!
    )
    assert report.likely_cause == "Cause unknown"
    assert report.confidence == "low"


def test_failed_check_sends_failure_alert_never_healthy(tmp_path: Path) -> None:
    state_db = WatcherStateDB(tmp_path / "state.sqlite")
    res = run_check_and_verify(
        state_db=state_db,
        payment_collector=CsvPaymentCollector(SAMPLE_DIR / "payments_corrupt.csv"),
        order_collector=JsonFixtureOrderCollector(SAMPLE_DIR / "orders_initial.json"),
    )
    assert res.run_status == "failed"
    tg = FakeTelegramTransport()
    msg = send_run_failure_alert(run_id=res.run_id, status=res.run_status, error_detail=res.error_detail, transport=tg, owner_chat_id="999")
    assert "Do not assume the store is healthy" in msg.text
    assert len(tg.sent) == 1
