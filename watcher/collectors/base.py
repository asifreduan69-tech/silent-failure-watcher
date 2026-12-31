"""Read-only Collector protocols (CSV / Google Sheet / SSLCommerz / bKash / Supabase)."""

from __future__ import annotations

from typing import Protocol

from watcher.models import OrderRecord, PaymentRecord


class CollectionError(RuntimeError):
    """Raised when a data source is unreadable, corrupt, missing columns, or unreachable."""


class StaleDataError(RuntimeError):
    """Raised when collected data is older than max_data_age_minutes."""


class PaymentCollector(Protocol):
    def fetch_payments(self) -> list[PaymentRecord]: ...


class OrderCollector(Protocol):
    def fetch_orders(self) -> list[OrderRecord]: ...
