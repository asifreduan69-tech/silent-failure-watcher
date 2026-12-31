"""Step 4: Verifier (Plain Python Code — NO LLM).
Coordinates Collector + Checker + State Store with the 10-minute grace period:
- First sight of a mismatch -> saved as 'candidate' (NO alert yet).
- Recheck after grace_minutes -> if still mismatched, promoted to 'confirmed'.
- If resolved during grace (delayed webhook) -> closed as 'resolved_during_grace' (zero false alarm).
- If refunded during grace -> closed as 'ignored_refunded' (zero false alarm).
- If Collector fails or data is stale -> records failed/stale_data run (NEVER reports healthy!).
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any, Optional

from watcher.checker import check_payments_against_orders
from watcher.collectors.base import CollectionError, OrderCollector, PaymentCollector, StaleDataError
from watcher.state_db import WatcherStateDB


@dataclass
class VerificationRunResult:
    run_id: int
    run_status: str  # ok | failed | stale_data
    error_detail: str = ""
    candidates: list[dict[str, Any]] = field(default_factory=list)
    newly_confirmed: list[dict[str, Any]] = field(default_factory=list)
    resolved_during_grace: list[dict[str, Any]] = field(default_factory=list)
    ignored_refunded: list[dict[str, Any]] = field(default_factory=list)


def _parse_iso(ts: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)


def run_check_and_verify(
    *,
    state_db: WatcherStateDB,
    payment_collector: PaymentCollector,
    order_collector: OrderCollector,
    grace_minutes: int = 10,
    now: Optional[datetime.datetime] = None,
) -> VerificationRunResult:
    run_now = now or datetime.datetime.now(datetime.timezone.utc)
    if run_now.tzinfo is None:
        run_now = run_now.replace(tzinfo=datetime.timezone.utc)

    run_id = state_db.start_run(run_now)

    # 1. Collect (never swallow errors or report healthy on failure/stale data!)
    try:
        payments = payment_collector.fetch_payments()
        orders = order_collector.fetch_orders()
    except StaleDataError as exc:
        state_db.log_step(run_id, "ERROR", "collector", str(exc), run_now)
        state_db.finish_run(run_id, status="stale_data", error_detail=str(exc), now=run_now)
        return VerificationRunResult(run_id=run_id, run_status="stale_data", error_detail=str(exc))
    except CollectionError as exc:
        state_db.log_step(run_id, "ERROR", "collector", str(exc), run_now)
        state_db.finish_run(run_id, status="failed", error_detail=str(exc), now=run_now)
        return VerificationRunResult(run_id=run_id, run_status="failed", error_detail=str(exc))

    # 2. Check (pure deterministic code)
    summary = check_payments_against_orders(payments, orders)
    healthy_set = set(summary.healthy_payment_ids)
    refunded_set = set(summary.refunded_payment_ids)

    candidates: list[dict[str, Any]] = []
    newly_confirmed: list[dict[str, Any]] = []
    resolved_during_grace: list[dict[str, Any]] = []
    ignored_refunded: list[dict[str, Any]] = []

    # 3. Close any prior 'candidate' incidents that resolved or refunded during the grace window
    for open_cand in state_db.list_incidents(status="candidate"):
        pid = open_cand["payment_id"]
        if pid in refunded_set:
            updated = state_db.set_incident_status(open_cand["id"], "ignored_refunded", run_now)
            ignored_refunded.append(updated)
            state_db.log_step(run_id, "INFO", "verifier", f"Payment {pid} refunded during grace -> ignored_refunded", run_now)
        elif pid in healthy_set:
            updated = state_db.set_incident_status(open_cand["id"], "resolved_during_grace", run_now)
            resolved_during_grace.append(updated)
            state_db.log_step(run_id, "INFO", "verifier", f"Payment {pid} resolved during grace -> no alert", run_now)

    # 4. Record or promote current mismatches
    for mm in summary.mismatches:
        p = mm.payment
        inc = state_db.upsert_candidate_or_update(
            payment_id=p.payment_id,
            issue_type=mm.issue_type,
            amount=str(p.amount),
            currency=p.currency,
            customer_name=p.customer_name,
            customer_email=p.customer_email,
            customer_phone=p.customer_phone,
            matched_order_ids=mm.matched_order_ids,
            now=run_now,
        )
        if inc["status"] in {"confirmed", "alerted", "repaired"}:
            continue

        elapsed_min = (run_now - _parse_iso(inc["first_seen_at"])).total_seconds() / 60.0
        if elapsed_min >= grace_minutes:
            confirmed = state_db.set_incident_status(inc["id"], "confirmed", run_now)
            newly_confirmed.append(confirmed)
            state_db.log_step(
                run_id, "WARN", "verifier",
                f"CONFIRMED {mm.issue_type} for {p.payment_id} after {elapsed_min:.1f}m grace",
                run_now,
            )
        else:
            candidates.append(inc)
            state_db.log_step(
                run_id, "INFO", "verifier",
                f"Candidate {mm.issue_type} for {p.payment_id} (waiting {grace_minutes}m grace)",
                run_now,
            )

    state_db.finish_run(
        run_id,
        status="ok",
        payments_count=summary.payments_total,
        orders_count=summary.orders_total,
        confirmed_count=len(newly_confirmed),
        now=run_now,
    )
    return VerificationRunResult(
        run_id=run_id,
        run_status="ok",
        candidates=candidates,
        newly_confirmed=newly_confirmed,
        resolved_during_grace=resolved_during_grace,
        ignored_refunded=ignored_refunded,
    )
