"""Step 3: Checker (Plain Python Code — NO LLM).
Promise 1: Every successful, non-refunded payment has EXACTLY ONE matching order.
- 1 order -> healthy
- 0 orders -> missing_order
- >1 orders -> duplicate_order
- refunded -> ignored (zero false alarm)
- non-succeeded -> ignored
"""

from __future__ import annotations

from watcher.models import CheckMismatch, CheckSummary, OrderRecord, PaymentRecord

SUCCESS_STATUSES = {"success", "succeeded", "paid", "completed"}


def check_payments_against_orders(
    payments: list[PaymentRecord],
    orders: list[OrderRecord],
) -> CheckSummary:
    orders_by_payment: dict[str, list[OrderRecord]] = {}
    for o in orders:
        if o.status in {"cancelled", "void"}:
            continue
        orders_by_payment.setdefault(o.payment_id, []).append(o)

    healthy_ids: list[str] = []
    refunded_ids: list[str] = []
    ignored_ids: list[str] = []
    mismatches: list[CheckMismatch] = []
    eligible = 0

    for p in payments:
        if p.refunded or p.status == "refunded":
            refunded_ids.append(p.payment_id)
            continue
        if p.status not in SUCCESS_STATUSES:
            ignored_ids.append(p.payment_id)
            continue

        eligible += 1
        matched = orders_by_payment.get(p.payment_id, [])
        if len(matched) == 1:
            healthy_ids.append(p.payment_id)
        elif len(matched) == 0:
            mismatches.append(CheckMismatch(payment=p, issue_type="missing_order", matched_order_ids=[]))
        else:
            mismatches.append(
                CheckMismatch(
                    payment=p,
                    issue_type="duplicate_order",
                    matched_order_ids=[o.order_id for o in matched],
                )
            )

    return CheckSummary(
        payments_total=len(payments),
        payments_eligible=eligible,
        orders_total=len(orders),
        healthy_payment_ids=healthy_ids,
        refunded_payment_ids=refunded_ids,
        ignored_non_success_ids=ignored_ids,
        mismatches=mismatches,
    )
