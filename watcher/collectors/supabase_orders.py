"""Read-only Order Collectors:
1. SupabaseOrderCollector (uses SUPABASE_READONLY_KEY via PostgREST GET only — never writes!)
2. JsonFixtureOrderCollector (for sample data files & deterministic offline tests)
"""

from __future__ import annotations

import datetime
import json
from decimal import Decimal
from pathlib import Path

import httpx

from watcher.collectors.base import CollectionError
from watcher.models import OrderRecord


def _parse_utc(raw: str) -> datetime.datetime:
    cleaned = raw.strip().replace("Z", "+00:00")
    dt = datetime.datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _row_to_order(row: dict, idx: int) -> OrderRecord:
    try:
        return OrderRecord(
            order_id=str(row["order_id"]).strip(),
            payment_id=str(row["payment_id"]).strip(),
            amount=Decimal(str(row["amount"])),
            currency=str(row.get("currency", "BDT")).strip().upper(),
            status=str(row.get("status", "confirmed")).strip().lower(),
            created_at=_parse_utc(str(row["created_at"])),
        )
    except Exception as exc:
        raise CollectionError(f"Unreadable order record at index {idx}: {exc}") from exc


class JsonFixtureOrderCollector:
    def __init__(self, json_path: Path) -> None:
        self.json_path = Path(json_path)

    def fetch_orders(self) -> list[OrderRecord]:
        if not self.json_path.exists():
            raise CollectionError(f"Orders JSON file not found: {self.json_path}")
        try:
            data = json.loads(self.json_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CollectionError(f"Corrupt orders JSON ({self.json_path}): {exc}") from exc
        if not isinstance(data, list):
            raise CollectionError(f"Orders JSON must be a list of order objects: {self.json_path}")
        return [_row_to_order(row, i) for i, row in enumerate(data)]


class SupabaseOrderCollector:
    """Strictly read-only (HTTP GET only) against the client's Supabase table."""

    def __init__(self, *, supabase_url: str, readonly_key: str, table: str = "orders") -> None:
        if not supabase_url or not readonly_key:
            raise CollectionError("SUPABASE_URL and SUPABASE_READONLY_KEY are required for SupabaseOrderCollector.")
        self.endpoint = f"{supabase_url.rstrip('/')}/rest/v1/{table}"
        self.readonly_key = readonly_key

    def fetch_orders(self) -> list[OrderRecord]:
        headers = {
            "apikey": self.readonly_key,
            "Authorization": f"Bearer {self.readonly_key}",
            "Accept": "application/json",
        }
        try:
            resp = httpx.get(
                self.endpoint,
                params={"select": "order_id,payment_id,amount,currency,status,created_at"},
                headers=headers,
                timeout=15.0,
            )
            resp.raise_for_status()
            rows = resp.json()
        except Exception as exc:
            raise CollectionError(f"Failed to read orders from Supabase: {exc}") from exc

        if not isinstance(rows, list):
            raise CollectionError("Unexpected non-list response from Supabase orders table.")
        return [_row_to_order(row, i) for i, row in enumerate(rows)]
