"""Business actions for the executable invoicing application.

The runtime will eventually supply typed records. Keeping this handler against a
mutable mapping makes its transaction-independent business behavior testable now.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from datetime import datetime, timezone
from typing import Any


class PostingError(ValueError):
    """The invoice cannot make the requested state transition."""


def allocate_invoice_number(sequence: int, invoice_date: Any) -> str:
    """Format a number allocated atomically by the persistence adapter."""

    year = getattr(invoice_date, "year", str(invoice_date)[:4])
    return f"INV-{year}-{sequence:04d}"


def post_invoice(
    invoice: MutableMapping[str, Any],
    *,
    principal: str,
    occurred_at: datetime | None = None,
) -> MutableMapping[str, Any]:
    """Post a draft exactly once and stamp its audit/concurrency fields."""

    status = invoice.get("status")
    if status == "posted":
        return invoice
    if status != "draft":
        raise PostingError(f"only draft invoices can be posted, not {status!r}")

    lines = invoice.get("lines") or []
    if not lines:
        raise PostingError("an invoice must contain at least one line")

    invoice["status"] = "posted"
    invoice["posted_at"] = occurred_at or datetime.now(timezone.utc)
    invoice["posted_by"] = principal
    return invoice


def number_invoice_lines(invoice: MutableMapping[str, Any]) -> None:
    """Number a draft's lines 1, 2, 3 in the order their numbers put them.

    A removed line leaves no gap, and two lines given the same number keep
    the order they were entered in. A posted or cancelled invoice keeps the
    numbers it was issued with.
    """

    if invoice.get("status") != "draft":
        return
    lines = invoice.get("lines")
    if not isinstance(lines, list):
        return
    ordered = sorted(
        enumerate(lines),
        key=lambda pair: (
            pair[1].get("line_number") is None,
            pair[1].get("line_number") or 0,
            pair[0],
        ),
    )
    for number, (_, line) in enumerate(ordered, start=1):
        if line.get("line_number") != number:
            line["line_number"] = number


def draft_invoice(customer: Mapping[str, Any], records: Any) -> dict[str, Any]:
    """Open a draft invoice for a customer, as the person running the action.

    `records` saves as that person: the invoice's defaults fill the date
    and currency, its generator allocates the number, and a person who
    may not write invoices is refused before anything lands.
    """

    created: dict[str, Any] = records.create(
        "sales.Invoice", {"customer": customer["id"]}
    )
    return created


def void_invoice(
    invoice: MutableMapping[str, Any],
    *,
    principal: str,
    reason: str,
    occurred_at: datetime | None = None,
) -> MutableMapping[str, Any]:
    """Cancel a draft exactly once and stamp who, when, and why.

    `cancelled` was a declared state with no action that produced it, while the
    demo data seeded an invoice already in it -- a record the application could
    neither create nor leave. The transition block now makes an unreachable
    state a compile error, which is what surfaced this.

    The reason is a required action parameter: a cancellation that cannot say
    why is the kind of record an auditor sends back. A rerun keeps the first
    stamps -- the void that already happened owns its story.
    """

    status = invoice.get("status")
    if status == "cancelled":
        return invoice
    if status != "draft":
        raise PostingError(f"only draft invoices can be voided, not {status!r}")

    invoice["status"] = "cancelled"
    invoice["cancelled_at"] = occurred_at or datetime.now(timezone.utc)
    invoice["cancelled_by"] = principal
    invoice["cancelled_reason"] = reason
    return invoice
