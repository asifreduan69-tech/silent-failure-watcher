"""Step 9: Guarded Executor (Plain Python Code — Separate Write Credential).
- Performs ONLY owner-approved data actions (never auto-merges code fix proposals).
- Runs in dry-run mode by default (dry_run=True) until owner explicitly turns it off.
- Never executes the same approved action twice.
- Re-reads orders via OrderCollector after execution to verify the repair succeeded.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

from watcher.checker import check_payments_against_orders
from watcher.collectors.base import OrderCollector
from watcher.models import PaymentRecord
from watcher.state_db import WatcherStateDB


class OrderWriteAdapter(Protocol):
    def create_order(self, *, order_id: str, payment_id: str, amount: str, currency: str) -> None: ...

    def void_orders(self, *, order_ids: list[str]) -> None: ...


class JsonFixtureOrderWriter:
    """Local JSON order writer for safe pilot testing."""

    def __init__(self, json_path: Path) -> None:
        self.json_path = Path(json_path)

    def create_order(self, *, order_id: str, payment_id: str, amount: str, currency: str) -> None:
        rows = json.loads(self.json_path.read_text(encoding="utf-8"))
        rows.append(
            {
                "order_id": order_id,
                "payment_id": payment_id,
                "amount": float(amount),
                "currency": currency,
                "status": "confirmed",
                "created_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
            }
        )
        self.json_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")

    def void_orders(self, *, order_ids: list[str]) -> None:
        void_set = set(order_ids)
        rows = json.loads(self.json_path.read_text(encoding="utf-8"))
        for row in rows:
            if row.get("order_id") in void_set:
                row["status"] = "void"
        self.json_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")


class SupabaseOrderWriter:
    """Uses the SEPARATE SUPABASE_WRITE_KEY credential — NEVER used by Collector or Verifier."""

    def __init__(self, *, supabase_url: str, write_key: str, table: str = "orders") -> None:
        if not supabase_url or not write_key:
            raise ValueError("SUPABASE_URL and SUPABASE_WRITE_KEY are required for live execution.")
        self.endpoint = f"{supabase_url.rstrip('/')}/rest/v1/{table}"
        self.headers = {
            "apikey": write_key,
            "Authorization": f"Bearer {write_key}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        }

    def create_order(self, *, order_id: str, payment_id: str, amount: str, currency: str) -> None:
        resp = httpx.post(
            self.endpoint,
            headers=self.headers,
            json={
                "order_id": order_id,
                "payment_id": payment_id,
                "amount": float(amount),
                "currency": currency,
                "status": "confirmed",
                "created_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
            },
            timeout=15.0,
        )
        resp.raise_for_status()

    def void_orders(self, *, order_ids: list[str]) -> None:
        for oid in order_ids:
            resp = httpx.patch(
                self.endpoint,
                params={"order_id": f"eq.{oid}"},
                headers=self.headers,
                json={"status": "void"},
                timeout=15.0,
            )
            resp.raise_for_status()


@dataclass(frozen=True)
class ExecutionResult:
    executed: bool
    dry_run: bool
    already_executed: bool
    verified: bool
    status: str
    note: str


def execute_approved_action(
    *,
    state_db: WatcherStateDB,
    action_id: int,
    writer: OrderWriteAdapter,
    order_collector: OrderCollector,
    payment: PaymentRecord,
    dry_run: bool = True,
) -> ExecutionResult:
    action = state_db.get_recovery_action(action_id)
    if not action:
        return ExecutionResult(False, dry_run, False, False, "not_found", f"Action #{action_id} not found.")

    if action["executed_at"] is not None or action["status"] in {"executed_dry_run", "executed_live"}:
        return ExecutionResult(
            False, dry_run, True, bool(action["verified_after_exec"]), action["status"],
            f"Blocked duplicate execution: action #{action_id} already ran at {action['executed_at']}.",
        )

    if action["status"] != "approved":
        return ExecutionResult(
            False, dry_run, False, False, action["status"],
            f"Blocked: action #{action_id} is '{action['status']}', not 'approved'.",
        )

    action_type = action["action_type"]
    if action_type == "code_fix_proposal":
        return ExecutionResult(
            False, dry_run, False, False, "proposal_only",
            "Code fixes are proposals only and are never auto-merged or auto-applied.",
        )

    payload: dict[str, Any] = json.loads(action["payload_json"] or "{}")

    if dry_run:
        note = f"[DRY RUN] Would execute {action_type} with payload={payload}. No client DB changes made."
        claimed = state_db.mark_recovery_executed(
            action_id, final_status="executed_dry_run", verified_after_exec=False, result_note=note
        )
        if not claimed:
            return ExecutionResult(False, True, True, False, "executed_dry_run", "Already executed.")
        return ExecutionResult(True, True, False, False, "executed_dry_run", note)

    # Live execution (only when dry_run=False and owner approved)
    if action_type == "create_missing_order":
        writer.create_order(
            order_id=payload["order_id"],
            payment_id=payload["payment_id"],
            amount=str(payload["amount"]),
            currency=payload["currency"],
        )
    elif action_type == "void_duplicate_order":
        writer.void_orders(order_ids=list(payload.get("void_order_ids", [])))
    else:
        return ExecutionResult(False, False, False, False, "unsupported", f"Unsupported action_type: {action_type}")

    # Post-execution verification: re-read orders and confirm payment now has EXACTLY 1 active order
    updated_orders = order_collector.fetch_orders()
    recheck = check_payments_against_orders([payment], updated_orders)
    verified = payment.payment_id in recheck.healthy_payment_ids

    note = (
        f"Executed {action_type} and verified: {payment.payment_id} now has exactly 1 active order."
        if verified
        else f"Executed {action_type}, but post-verification found mismatch still present!"
    )
    state_db.mark_recovery_executed(
        action_id,
        final_status="executed_live" if verified else "failed",
        verified_after_exec=verified,
        result_note=note,
    )
    if verified:
        state_db.set_incident_status(action["incident_id"], "repaired", datetime.datetime.now(datetime.timezone.utc))

    return ExecutionResult(True, False, False, verified, "executed_live" if verified else "failed", note)
