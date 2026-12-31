"""Phase 4 Tests: Recovery Drafter, Owner-Only Telegram Approval, Dry-Run Default,
Live Execution + Post-Verification, Run-Once Idempotency, and Proposal-Only Code Fixes.
"""

from __future__ import annotations

import datetime
import shutil
from decimal import Decimal
from pathlib import Path

from watcher.collectors.csv_payments import CsvPaymentCollector
from watcher.collectors.supabase_orders import JsonFixtureOrderCollector
from watcher.executor import JsonFixtureOrderWriter, execute_approved_action
from watcher.investigator import investigate_incident
from watcher.models import PaymentRecord
from watcher.recovery import draft_recovery_action
from watcher.state_db import WatcherStateDB
from watcher.telegram_bot import handle_telegram_approval_command
from watcher.verifier import run_check_and_verify

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"
UTC = datetime.timezone.utc


def _setup_confirmed_incidents(tmp_path: Path):
    state_db = WatcherStateDB(tmp_path / "state.sqlite")
    orders_copy = tmp_path / "orders.json"
    shutil.copy(SAMPLE_DIR / "orders_after_delay.json", orders_copy)

    t0 = datetime.datetime(2026, 12, 31, 10, 15, 0, tzinfo=UTC)
    t1 = t0 + datetime.timedelta(minutes=11)
    pcol0 = CsvPaymentCollector(SAMPLE_DIR / "payments.csv", max_data_age_minutes=60, now_fn=lambda: t0)
    pcol1 = CsvPaymentCollector(SAMPLE_DIR / "payments.csv", max_data_age_minutes=60, now_fn=lambda: t1)
    ocol = JsonFixtureOrderCollector(orders_copy)

    run_check_and_verify(state_db=state_db, payment_collector=pcol0, order_collector=ocol, grace_minutes=10, now=t0)
    r2 = run_check_and_verify(state_db=state_db, payment_collector=pcol1, order_collector=ocol, grace_minutes=10, now=t1)
    payments_by_id = {p.payment_id: p for p in pcol1.fetch_payments()}
    return state_db, orders_copy, ocol, r2.newly_confirmed, payments_by_id


def test_owner_only_telegram_approval_and_dry_run_default(tmp_path: Path) -> None:
    state_db, orders_copy, ocol, confirmed, payments_by_id = _setup_confirmed_incidents(tmp_path)
    inc = [i for i in confirmed if i["payment_id"] == "PAY-1002"][0]
    inv = investigate_incident(state_db=state_db, incident=inc, llm=None, logs_path=SAMPLE_DIR / "app_logs.txt")
    action = draft_recovery_action(state_db=state_db, incident=inc, investigation=inv, llm=None)
    assert action["status"] == "pending"

    writer = JsonFixtureOrderWriter(orders_copy)
    # 1. Cannot execute while pending
    res_unapproved = execute_approved_action(
        state_db=state_db, action_id=action["id"], writer=writer, order_collector=ocol,
        payment=payments_by_id["PAY-1002"], dry_run=True,
    )
    assert res_unapproved.executed is False

    # 2. Non-owner Telegram user CANNOT approve!
    bad_cmd = handle_telegram_approval_command(
        sender_telegram_user_id="888888",
        owner_telegram_user_id="123456",
        text=f"/approve {action['id']}",
        state_db=state_db,
    )
    assert bad_cmd.authorized is False
    assert state_db.get_recovery_action(action["id"])["status"] == "pending"

    # 3. Real owner approves -> runs in dry_run=True without modifying orders.json
    orders_before = orders_copy.read_text(encoding="utf-8")
    ok_cmd = handle_telegram_approval_command(
        sender_telegram_user_id="123456",
        owner_telegram_user_id="123456",
        text=f"/approve {action['id']}",
        state_db=state_db,
    )
    assert ok_cmd.authorized is True and ok_cmd.decision == "approved"

    res_dry = execute_approved_action(
        state_db=state_db, action_id=action["id"], writer=writer, order_collector=ocol,
        payment=payments_by_id["PAY-1002"], dry_run=True,
    )
    assert res_dry.executed is True and res_dry.dry_run is True
    assert orders_copy.read_text(encoding="utf-8") == orders_before  # Untouched!


def test_live_execution_repairs_both_missing_and_duplicate_verifies_and_never_runs_twice(tmp_path: Path) -> None:
    state_db, orders_copy, ocol, confirmed, payments_by_id = _setup_confirmed_incidents(tmp_path)
    writer = JsonFixtureOrderWriter(orders_copy)

    for inc in confirmed:
        inv = investigate_incident(state_db=state_db, incident=inc, llm=None, logs_path=SAMPLE_DIR / "app_logs.txt")
        action = draft_recovery_action(state_db=state_db, incident=inc, investigation=inv, llm=None)
        handle_telegram_approval_command(
            sender_telegram_user_id="123456", owner_telegram_user_id="123456",
            text=f"/approve {action['id']}", state_db=state_db,
        )

        # First live execution succeeds and post-verifies!
        res1 = execute_approved_action(
            state_db=state_db, action_id=action["id"], writer=writer, order_collector=ocol,
            payment=payments_by_id[inc["payment_id"]], dry_run=False,
        )
        assert res1.executed is True
        assert res1.verified is True
        assert state_db.get_incident(inc["payment_id"], inc["issue_type"])["status"] == "repaired"

        # Second execution attempt MUST be blocked (never runs twice!)
        res2 = execute_approved_action(
            state_db=state_db, action_id=action["id"], writer=writer, order_collector=ocol,
            payment=payments_by_id[inc["payment_id"]], dry_run=False,
        )
        assert res2.executed is False
        assert res2.already_executed is True


def test_code_fix_proposal_cannot_be_auto_executed(tmp_path: Path) -> None:
    state_db = WatcherStateDB(tmp_path / "state.sqlite")
    orders_copy = tmp_path / "orders.json"
    shutil.copy(SAMPLE_DIR / "orders_after_delay.json", orders_copy)
    t0 = datetime.datetime(2026, 12, 31, 10, 15, 0, tzinfo=UTC)
    inc = state_db.upsert_candidate_or_update(
        payment_id="PAY-1002", issue_type="missing_order", amount="1850", currency="BDT",
        customer_name="Tanvir", customer_email="t@e.com", customer_phone="01700000002", matched_order_ids=[], now=t0,
    )
    act = state_db.create_recovery_action(
        incident_id=inc["id"], execution_key="exec:code:1", action_type="code_fix_proposal",
        summary_plain_english="Add UNIQUE constraint on orders.payment_id", payload={"diff": "..."},
    )
    state_db.decide_recovery_action(act["id"], decision="approved", telegram_user_id="123456")
    res = execute_approved_action(
        state_db=state_db, action_id=act["id"],
        writer=JsonFixtureOrderWriter(orders_copy), order_collector=JsonFixtureOrderCollector(orders_copy),
        payment=PaymentRecord(payment_id="PAY-1002", status="succeeded", amount=Decimal("1850"), paid_at=t0),
        dry_run=False,
    )
    assert res.executed is False
    assert res.status == "proposal_only"
