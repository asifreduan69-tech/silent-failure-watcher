"""Step 6: Plain-Language Telegram Reporter (single alert per incident, outage/stale alerts)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from watcher.investigator import InvestigationReport
from watcher.state_db import WatcherStateDB


@dataclass(frozen=True)
class TelegramSentMessage:
    chat_id: str
    message_id: str
    text: str


class TelegramTransport(Protocol):
    def send_text(self, *, chat_id: str, text: str) -> TelegramSentMessage: ...


class FakeTelegramTransport:
    def __init__(self) -> None:
        self.sent: list[TelegramSentMessage] = []

    def send_text(self, *, chat_id: str, text: str) -> TelegramSentMessage:
        msg = TelegramSentMessage(chat_id=chat_id, message_id=f"FAKE-TG-{len(self.sent) + 1}", text=text)
        self.sent.append(msg)
        return msg


class LiveTelegramTransport:
    def __init__(self, bot_token: str) -> None:
        if not bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN is required for LiveTelegramTransport.")
        self.base_url = f"https://api.telegram.org/bot{bot_token}"

    def send_text(self, *, chat_id: str, text: str) -> TelegramSentMessage:
        resp = httpx.post(
            f"{self.base_url}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        msg_id = str(data.get("result", {}).get("message_id", "unknown"))
        return TelegramSentMessage(chat_id=chat_id, message_id=msg_id, text=text)


def format_incident_alert(report: InvestigationReport) -> str:
    ev_preview = "\n".join(f"  - {e}" for e in report.evidence[:3]) if report.evidence else "  - No log evidence found"
    return (
        f"[Silent Failure Alert #{report.incident_id}]\n"
        f"What happened: {report.what_happened}\n"
        f"Customer affected: {report.who_is_affected}\n"
        f"Amount: {report.amount}\n"
        f"Likely cause: {report.likely_cause}\n"
        f"Confidence: {report.confidence}\n"
        f"Evidence:\n{ev_preview}"
    )


def format_run_failure_alert(run_id: int, status: str, error_detail: str) -> str:
    return (
        f"[Watcher Check Failed — Run #{run_id}]\n"
        f"Status: {status}\n"
        f"Details: {error_detail}\n"
        f"Note: Payments and orders could NOT be verified. Do not assume the store is healthy."
    )


def send_incident_alert_once(
    *,
    state_db: WatcherStateDB,
    incident: dict[str, Any],
    report: InvestigationReport,
    transport: TelegramTransport,
    owner_chat_id: str,
) -> TelegramSentMessage | None:
    """Sends at most ONE Telegram alert per incident (atomic alert_sent_at guard)."""
    if incident.get("alert_sent_at") is not None:
        return None
    text = format_incident_alert(report)
    sent = transport.send_text(chat_id=owner_chat_id, text=text)
    marked = state_db.mark_incident_alerted(incident["id"], telegram_message_id=sent.message_id)
    return sent if marked else None


def send_run_failure_alert(
    *,
    run_id: int,
    status: str,
    error_detail: str,
    transport: TelegramTransport,
    owner_chat_id: str,
) -> TelegramSentMessage:
    text = format_run_failure_alert(run_id, status, error_detail)
    return transport.send_text(chat_id=owner_chat_id, text=text)


def format_recovery_approval_prompt(action: dict[str, Any]) -> str:
    return (
        f"[Repair Proposal #{action['id']} — Pending Your Approval]\n"
        f"Action: {action['action_type']}\n"
        f"Plan: {action['summary_plain_english']}\n"
        f"Reply '/approve {action['id']}' to approve or '/reject {action['id']}' to reject."
    )


@dataclass(frozen=True)
class ApprovalCommandResult:
    authorized: bool
    handled: bool
    action_id: int | None
    decision: str | None
    message: str


def handle_telegram_approval_command(
    *,
    sender_telegram_user_id: str,
    owner_telegram_user_id: str,
    text: str,
    state_db: WatcherStateDB,
) -> ApprovalCommandResult:
    """Accepts /approve <id> or /reject <id> STRICTLY from OWNER_TELEGRAM_USER_ID."""
    if not owner_telegram_user_id or str(sender_telegram_user_id).strip() != str(owner_telegram_user_id).strip():
        return ApprovalCommandResult(
            authorized=False,
            handled=False,
            action_id=None,
            decision=None,
            message="Unauthorized: approvals are accepted ONLY from the owner's Telegram ID.",
        )

    parts = text.strip().split()
    if len(parts) != 2 or parts[0].lower() not in {"/approve", "/reject"} or not parts[1].isdigit():
        return ApprovalCommandResult(
            authorized=True,
            handled=False,
            action_id=None,
            decision=None,
            message="Unrecognized command. Use '/approve <id>' or '/reject <id>'.",
        )

    cmd = parts[0].lower()
    action_id = int(parts[1])
    decision = "approved" if cmd == "/approve" else "rejected"
    updated = state_db.decide_recovery_action(
        action_id,
        decision=decision,
        telegram_user_id=str(sender_telegram_user_id),
    )
    if not updated:
        return ApprovalCommandResult(
            authorized=True,
            handled=False,
            action_id=action_id,
            decision=None,
            message=f"Action #{action_id} is not pending (not found or already decided).",
        )
    return ApprovalCommandResult(
        authorized=True,
        handled=True,
        action_id=action_id,
        decision=decision,
        message=f"Action #{action_id} marked '{decision}' by owner.",
    )
