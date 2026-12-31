"""Phase 5: Full Watcher Cycle, Exponential Retries, Run Logs, and 15-Minute Scheduler Loop."""

from __future__ import annotations

import datetime
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from watcher.collectors.base import CollectionError, OrderCollector, PaymentCollector, StaleDataError
from watcher.config import WatcherConfig
from watcher.investigator import investigate_incident
from watcher.llm import LLMProvider
from watcher.recovery import draft_recovery_action
from watcher.state_db import WatcherStateDB
from watcher.telegram_bot import (
    TelegramTransport,
    format_recovery_approval_prompt,
    send_incident_alert_once,
    send_run_failure_alert,
)
from watcher.verifier import VerificationRunResult, run_check_and_verify


class RetryingPaymentCollector:
    """Wraps any PaymentCollector with bounded exponential-backoff retries on transient CollectionError."""

    def __init__(
        self,
        inner: PaymentCollector,
        *,
        max_retries: int = 3,
        base_delay_seconds: float = 0.5,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.inner = inner
        self.max_retries = max(1, max_retries)
        self.base_delay_seconds = base_delay_seconds
        self.sleep_fn = sleep_fn
        self.attempts_made = 0

    def fetch_payments(self):
        delay = self.base_delay_seconds
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            self.attempts_made = attempt
            try:
                return self.inner.fetch_payments()
            except StaleDataError:
                raise  # Stale data won't be fixed by an immediate retry
            except CollectionError as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    break
                self.sleep_fn(delay)
                delay *= 2.0
        assert last_exc is not None
        raise last_exc


@dataclass
class CycleReport:
    verification: VerificationRunResult
    alerts_sent: int = 0
    drafts_created: list[dict[str, Any]] = field(default_factory=list)
    failure_alert_sent: bool = False


def run_watcher_cycle(
    *,
    config: WatcherConfig,
    state_db: WatcherStateDB,
    payment_collector: PaymentCollector,
    order_collector: OrderCollector,
    llm: Optional[LLMProvider],
    telegram: TelegramTransport,
    now: Optional[datetime.datetime] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> CycleReport:
    retrying_payments = RetryingPaymentCollector(
        payment_collector, max_retries=config.max_retries, base_delay_seconds=0.5, sleep_fn=sleep_fn
    )
    ver = run_check_and_verify(
        state_db=state_db,
        payment_collector=retrying_payments,
        order_collector=order_collector,
        grace_minutes=config.grace_minutes,
        now=now,
    )
    owner_chat = config.owner_telegram_chat_id or "OWNER_CHAT"

    if ver.run_status != "ok":
        send_run_failure_alert(
            run_id=ver.run_id,
            status=ver.run_status,
            error_detail=ver.error_detail,
            transport=telegram,
            owner_chat_id=owner_chat,
        )
        state_db.log_step(ver.run_id, "ERROR", "reporter", f"Sent failure alert ({ver.run_status})", now)
        return CycleReport(verification=ver, failure_alert_sent=True)

    alerts_sent = 0
    drafts_created: list[dict[str, Any]] = []

    for inc in ver.newly_confirmed:
        report = investigate_incident(
            state_db=state_db,
            incident=inc,
            llm=llm,
            logs_path=config.logs_path,
            code_repo_path=config.code_repo_path,
        )
        state_db.log_step(
            ver.run_id, "INFO", "investigator",
            f"Investigated {inc['payment_id']} ({inc['issue_type']}): confidence={report.confidence}",
            now,
        )

        sent = send_incident_alert_once(
            state_db=state_db,
            incident=inc,
            report=report,
            transport=telegram,
            owner_chat_id=owner_chat,
        )
        if sent is not None:
            alerts_sent += 1
            state_db.log_step(ver.run_id, "INFO", "reporter", f"Alert sent for incident #{inc['id']}", now)

        draft = draft_recovery_action(
            state_db=state_db,
            incident=inc,
            investigation=report,
            llm=llm,
        )
        drafts_created.append(draft)
        telegram.send_text(chat_id=owner_chat, text=format_recovery_approval_prompt(draft))
        state_db.log_step(ver.run_id, "INFO", "recovery", f"Queued repair draft #{draft['id']} (pending approval)", now)

    return CycleReport(verification=ver, alerts_sent=alerts_sent, drafts_created=drafts_created)


def run_schedule_loop(
    *,
    config: WatcherConfig,
    cycle_fn: Callable[[], CycleReport],
    max_iterations: Optional[int] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Runs the watcher every config.interval_minutes (default 15m)."""
    interval_sec = max(1, config.interval_minutes * 60)
    count = 0
    while max_iterations is None or count < max_iterations:
        cycle_fn()
        count += 1
        if max_iterations is not None and count >= max_iterations:
            break
        sleep_fn(interval_sec)
    return count
