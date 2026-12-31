"""Read-only CSV Payment Collector with strict schema validation and staleness detection."""

from __future__ import annotations

import csv
import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from watcher.collectors.base import CollectionError, StaleDataError
from watcher.models import PaymentRecord

REQUIRED_BASE_COLUMNS = {"payment_id", "status", "paid_at"}


def _parse_utc(raw: str) -> datetime.datetime:
    cleaned = raw.strip().replace("Z", "+00:00")
    dt = datetime.datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


class CsvPaymentCollector:
    def __init__(
        self,
        csv_path: Path,
        *,
        max_data_age_minutes: Optional[int] = None,
        now_fn=None,
    ) -> None:
        self.csv_path = Path(csv_path)
        self.max_data_age_minutes = max_data_age_minutes
        self._now_fn = now_fn or (lambda: datetime.datetime.now(datetime.timezone.utc))

    def fetch_payments(self) -> list[PaymentRecord]:
        if not self.csv_path.exists():
            raise CollectionError(f"Payments CSV file not found: {self.csv_path}")

        try:
            text = self.csv_path.read_text(encoding="utf-8-sig")
        except Exception as exc:
            raise CollectionError(f"Could not read payments CSV ({self.csv_path}): {exc}") from exc

        if not text.strip():
            raise CollectionError(f"Payments CSV is empty: {self.csv_path}")

        reader = csv.DictReader(text.splitlines())
        headers = {h.strip() for h in (reader.fieldnames or []) if h}
        missing = sorted(REQUIRED_BASE_COLUMNS - headers)
        has_amount = ("amount" in headers) or ("amount_bdt" in headers)
        if not has_amount:
            missing.append("amount (or amount_bdt)")
        if missing:
            raise CollectionError(
                f"Unreadable payments CSV: missing required column(s): {', '.join(missing)}"
            )

        records: list[PaymentRecord] = []
        for row_idx, row in enumerate(reader, start=2):
            pid = (row.get("payment_id") or "").strip()
            if not pid:
                raise CollectionError(f"Payments CSV row {row_idx}: missing payment_id")
            raw_amt = row.get("amount") if row.get("amount") not in (None, "") else row.get("amount_bdt")
            try:
                amt = Decimal((raw_amt or "").replace(",", "").strip())
            except InvalidOperation as exc:
                raise CollectionError(f"Payments CSV row {row_idx}: invalid amount '{raw_amt}'") from exc
            try:
                paid_at = _parse_utc(row.get("paid_at") or "")
            except Exception as exc:
                raise CollectionError(f"Payments CSV row {row_idx}: invalid paid_at '{row.get('paid_at')}'") from exc

            status = (row.get("status") or "").strip().lower()
            refunded_raw = (row.get("refunded") or "false").strip().lower()
            refunded = refunded_raw in {"true", "1", "yes"} or status == "refunded"
            currency = (row.get("currency") or "BDT").strip().upper()
            cust_name = (row.get("customer_name") or row.get("customer") or "").strip()

            records.append(
                PaymentRecord(
                    payment_id=pid,
                    status=status,
                    amount=amt,
                    currency=currency,
                    refunded=refunded,
                    customer_name=cust_name,
                    customer_email=(row.get("customer_email") or "").strip(),
                    customer_phone=(row.get("customer_phone") or "").strip(),
                    paid_at=paid_at,
                )
            )

        if not records:
            raise CollectionError(f"Payments CSV has header but zero rows: {self.csv_path}")

        if self.max_data_age_minutes is not None:
            newest = max(r.paid_at for r in records)
            age_min = (self._now_fn() - newest).total_seconds() / 60.0
            if age_min > self.max_data_age_minutes:
                raise StaleDataError(
                    f"Payment export is stale: newest payment is {age_min:.1f} minutes old "
                    f"(limit: {self.max_data_age_minutes} min)."
                )

        return records
