"""Pydantic domain models for Collector, Checker, Verifier, Investigator & Recovery."""

from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field

IssueType = Literal["missing_order", "duplicate_order"]
IncidentStatus = Literal[
    "candidate",
    "confirmed",
    "resolved_during_grace",
    "ignored_refunded",
    "alerted",
    "repaired",
]
ConfidenceLevel = Literal["high", "medium", "low"]


class PaymentRecord(BaseModel):
    payment_id: str
    status: str  # normalized lowercase: succeeded | paid | refunded | failed | pending
    amount: Decimal
    currency: str = "BDT"
    refunded: bool = False
    customer_name: str = ""
    customer_email: str = ""
    customer_phone: str = ""
    paid_at: datetime.datetime


class OrderRecord(BaseModel):
    order_id: str
    payment_id: str
    amount: Decimal
    currency: str = "BDT"
    status: str = "confirmed"
    created_at: datetime.datetime


class CheckMismatch(BaseModel):
    payment: PaymentRecord
    issue_type: IssueType
    matched_order_ids: list[str] = Field(default_factory=list)


class CheckSummary(BaseModel):
    payments_total: int
    payments_eligible: int
    orders_total: int
    healthy_payment_ids: list[str] = Field(default_factory=list)
    refunded_payment_ids: list[str] = Field(default_factory=list)
    ignored_non_success_ids: list[str] = Field(default_factory=list)
    mismatches: list[CheckMismatch] = Field(default_factory=list)
