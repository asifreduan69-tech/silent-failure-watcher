"""Separate SQLite workflow state store (never writes to client production DB).
Prevents duplicate alerts and duplicate recovery executions.
"""

from __future__ import annotations

import datetime
import json
import sqlite3
from pathlib import Path
from typing import Any, Optional


def _iso(dt: Optional[datetime.datetime] = None) -> str:
    val = dt or datetime.datetime.now(datetime.timezone.utc)
    if val.tzinfo is None:
        val = val.replace(tzinfo=datetime.timezone.utc)
    return val.astimezone(datetime.timezone.utc).replace(microsecond=0).isoformat()


class WatcherStateDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS check_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL CHECK (status IN ('running','ok','failed','stale_data')),
                    payments_count INTEGER NOT NULL DEFAULT 0,
                    orders_count INTEGER NOT NULL DEFAULT 0,
                    confirmed_count INTEGER NOT NULL DEFAULT 0,
                    error_detail TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS incidents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    payment_id TEXT NOT NULL,
                    issue_type TEXT NOT NULL CHECK (issue_type IN ('missing_order','duplicate_order')),
                    status TEXT NOT NULL CHECK (status IN (
                        'candidate','confirmed','resolved_during_grace','ignored_refunded','alerted','repaired'
                    )),
                    first_seen_at TEXT NOT NULL,
                    last_checked_at TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    customer_name TEXT NOT NULL DEFAULT '',
                    customer_email TEXT NOT NULL DEFAULT '',
                    customer_phone TEXT NOT NULL DEFAULT '',
                    matched_order_ids_json TEXT NOT NULL DEFAULT '[]',
                    alert_sent_at TEXT,
                    telegram_message_id TEXT,
                    UNIQUE (payment_id, issue_type)
                );

                CREATE TABLE IF NOT EXISTS investigations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    incident_id INTEGER NOT NULL UNIQUE,
                    what_happened TEXT NOT NULL,
                    who_is_affected TEXT NOT NULL,
                    amount_display TEXT NOT NULL,
                    evidence_json TEXT NOT NULL DEFAULT '[]',
                    likely_cause TEXT NOT NULL,
                    confidence TEXT NOT NULL CHECK (confidence IN ('high','medium','low')),
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS recovery_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    incident_id INTEGER NOT NULL,
                    execution_key TEXT NOT NULL UNIQUE,
                    action_type TEXT NOT NULL,
                    summary_plain_english TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL CHECK (status IN (
                        'pending','approved','rejected','executed_dry_run','executed_live','failed'
                    )),
                    approved_by_telegram_id TEXT,
                    decided_at TEXT,
                    executed_at TEXT,
                    verified_after_exec INTEGER NOT NULL DEFAULT 0,
                    result_note TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS run_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER,
                    level TEXT NOT NULL,
                    step TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES check_runs(id) ON DELETE CASCADE
                );
                """
            )
        finally:
            conn.close()

    # --- Check Runs ---
    def start_run(self, now: Optional[datetime.datetime] = None) -> int:
        conn = self.connect()
        try:
            cur = conn.execute(
                "INSERT INTO check_runs (started_at, status) VALUES (?, 'running')",
                (_iso(now),),
            )
            return int(cur.lastrowid)
        finally:
            conn.close()

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        payments_count: int = 0,
        orders_count: int = 0,
        confirmed_count: int = 0,
        error_detail: str = "",
        now: Optional[datetime.datetime] = None,
    ) -> None:
        conn = self.connect()
        try:
            conn.execute(
                """
                UPDATE check_runs
                SET finished_at = ?, status = ?, payments_count = ?, orders_count = ?,
                    confirmed_count = ?, error_detail = ?
                WHERE id = ?
                """,
                (_iso(now), status, payments_count, orders_count, confirmed_count, error_detail, run_id),
            )
        finally:
            conn.close()

    def list_runs(self) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM check_runs ORDER BY id DESC").fetchall()]
        finally:
            conn.close()

    # --- Incidents (Candidate -> Confirmed / Resolved / Refunded) ---
    def get_incident(self, payment_id: str, issue_type: str) -> Optional[dict[str, Any]]:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM incidents WHERE payment_id = ? AND issue_type = ?",
                (payment_id, issue_type),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def upsert_candidate_or_update(
        self,
        *,
        payment_id: str,
        issue_type: str,
        amount: str,
        currency: str,
        customer_name: str,
        customer_email: str,
        customer_phone: str,
        matched_order_ids: list[str],
        now: datetime.datetime,
    ) -> dict[str, Any]:
        ts = _iso(now)
        conn = self.connect()
        try:
            existing = conn.execute(
                "SELECT * FROM incidents WHERE payment_id = ? AND issue_type = ?",
                (payment_id, issue_type),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE incidents
                    SET last_checked_at = ?, matched_order_ids_json = ?
                    WHERE id = ?
                    """,
                    (ts, json.dumps(matched_order_ids), existing["id"]),
                )
                return dict(conn.execute("SELECT * FROM incidents WHERE id = ?", (existing["id"],)).fetchone())

            cur = conn.execute(
                """
                INSERT INTO incidents (
                    payment_id, issue_type, status, first_seen_at, last_checked_at,
                    amount, currency, customer_name, customer_email, customer_phone, matched_order_ids_json
                ) VALUES (?, ?, 'candidate', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payment_id, issue_type, ts, ts, amount, currency,
                    customer_name, customer_email, customer_phone, json.dumps(matched_order_ids),
                ),
            )
            return dict(conn.execute("SELECT * FROM incidents WHERE id = ?", (cur.lastrowid,)).fetchone())
        finally:
            conn.close()

    def set_incident_status(self, incident_id: int, status: str, now: datetime.datetime) -> dict[str, Any]:
        conn = self.connect()
        try:
            conn.execute(
                "UPDATE incidents SET status = ?, last_checked_at = ? WHERE id = ?",
                (status, _iso(now), incident_id),
            )
            return dict(conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone())
        finally:
            conn.close()

    def list_incidents(self, *, status: Optional[str] = None) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM incidents WHERE status = ? ORDER BY id ASC", (status,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM incidents ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def log_step(self, run_id: Optional[int], level: str, step: str, message: str, now: Optional[datetime.datetime] = None) -> None:
        conn = self.connect()
        try:
            conn.execute(
                "INSERT INTO run_logs (run_id, level, step, message, created_at) VALUES (?, ?, ?, ?, ?)",
                (run_id, level, step, message, _iso(now)),
            )
        finally:
            conn.close()

    # --- Investigations ---
    def save_investigation(
        self,
        *,
        incident_id: int,
        what_happened: str,
        who_is_affected: str,
        amount_display: str,
        evidence: list[str],
        likely_cause: str,
        confidence: str,
        now: Optional[datetime.datetime] = None,
    ) -> dict[str, Any]:
        conn = self.connect()
        try:
            conn.execute(
                """
                INSERT INTO investigations (
                    incident_id, what_happened, who_is_affected, amount_display,
                    evidence_json, likely_cause, confidence, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(incident_id) DO UPDATE SET
                    what_happened = excluded.what_happened,
                    who_is_affected = excluded.who_is_affected,
                    amount_display = excluded.amount_display,
                    evidence_json = excluded.evidence_json,
                    likely_cause = excluded.likely_cause,
                    confidence = excluded.confidence
                """,
                (
                    incident_id,
                    what_happened,
                    who_is_affected,
                    amount_display,
                    json.dumps(evidence, ensure_ascii=False),
                    likely_cause,
                    confidence,
                    _iso(now),
                ),
            )
            return dict(conn.execute("SELECT * FROM investigations WHERE incident_id = ?", (incident_id,)).fetchone())
        finally:
            conn.close()

    def get_investigation(self, incident_id: int) -> Optional[dict[str, Any]]:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM investigations WHERE incident_id = ?", (incident_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def mark_incident_alerted(
        self,
        incident_id: int,
        *,
        telegram_message_id: str,
        now: Optional[datetime.datetime] = None,
    ) -> bool:
        """Atomically marks incident alerted ONLY if alert_sent_at IS NULL (zero duplicate alerts)."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE incidents
                SET status = 'alerted', alert_sent_at = ?, telegram_message_id = ?, last_checked_at = ?
                WHERE id = ? AND alert_sent_at IS NULL
                """,
                (_iso(now), telegram_message_id, _iso(now), incident_id),
            )
            conn.execute("COMMIT")
            return cur.rowcount == 1
        finally:
            conn.close()

    # --- Recovery Actions (Human Approval & Run-Once Idempotency) ---
    def create_recovery_action(
        self,
        *,
        incident_id: int,
        execution_key: str,
        action_type: str,
        summary_plain_english: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        conn = self.connect()
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO recovery_actions (
                    incident_id, execution_key, action_type, summary_plain_english, payload_json, status
                ) VALUES (?, ?, ?, ?, ?, 'pending')
                """,
                (incident_id, execution_key, action_type, summary_plain_english, json.dumps(payload, ensure_ascii=False)),
            )
            return dict(
                conn.execute("SELECT * FROM recovery_actions WHERE execution_key = ?", (execution_key,)).fetchone()
            )
        finally:
            conn.close()

    def get_recovery_action(self, action_id: int) -> Optional[dict[str, Any]]:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM recovery_actions WHERE id = ?", (action_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_recovery_actions(self, *, status: Optional[str] = None) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            if status:
                rows = conn.execute("SELECT * FROM recovery_actions WHERE status = ? ORDER BY id ASC", (status,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM recovery_actions ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def decide_recovery_action(
        self,
        action_id: int,
        *,
        decision: str,
        telegram_user_id: str,
        now: Optional[datetime.datetime] = None,
    ) -> Optional[dict[str, Any]]:
        if decision not in {"approved", "rejected"}:
            raise ValueError("decision must be 'approved' or 'rejected'")
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE recovery_actions
                SET status = ?, approved_by_telegram_id = ?, decided_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (decision, str(telegram_user_id), _iso(now), action_id),
            )
            conn.execute("COMMIT")
            if cur.rowcount != 1:
                return None
            return dict(conn.execute("SELECT * FROM recovery_actions WHERE id = ?", (action_id,)).fetchone())
        finally:
            conn.close()

    def mark_recovery_executed(
        self,
        action_id: int,
        *,
        final_status: str,
        verified_after_exec: bool,
        result_note: str,
        now: Optional[datetime.datetime] = None,
    ) -> bool:
        """Atomically marks an approved action executed ONLY ONCE (executed_at IS NULL)."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE recovery_actions
                SET status = ?, executed_at = ?, verified_after_exec = ?, result_note = ?
                WHERE id = ? AND status = 'approved' AND executed_at IS NULL
                """,
                (final_status, _iso(now), 1 if verified_after_exec else 0, result_note, action_id),
            )
            conn.execute("COMMIT")
            return cur.rowcount == 1
        finally:
            conn.close()
