"""A page's collections load a level at a time, not a row at a time.

The SQL repository used to issue one SELECT per listed row per collection,
recursively -- a 25-row page of invoices asked for its lines 25 times. These
pin the batched shape: one statement per collection per nesting level per
``BATCH_IDENTITY_LIMIT`` parents, with the same rows, order and refusals.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
import re
from typing import Iterator

import pytest
from sqlalchemy import event

from tide import compile_project
from tide.data import QuerySpec, SQLAlchemyRepository, SortField
from tide.data.repository import RelationshipLoad, RelationshipLoadPlan
import tide.data.sqlalchemy as sqlalchemy_adapter
from tide.runtime import (
    Channel,
    Principal,
    RelationshipExpansionLimit,
    RequestContext,
)
from tide.services import RecordsService

ROOT = Path(__file__).parents[1]
INVOICING = ROOT / "applications" / "invoicing"
INVOICES = 25
CUSTOMERS = 3


def context() -> RequestContext:
    return RequestContext(
        principal=Principal("user:clerk", roles=frozenset({"sales_clerk"})),
        channel=Channel.TUI,
    )


def customer_of(invoice_id: int) -> int:
    return 1 + invoice_id % CUSTOMERS


def line(line_id: int, line_number: int) -> dict[str, object]:
    return {
        "id": line_id,
        "line_number": line_number,
        "description": f"Line {line_id}",
        "quantity": Decimal("1"),
        "unit_price": Decimal("1.00"),
        "product": 1,
        "total": Decimal("1.00"),
    }


def invoice(invoice_id: int, *, extra_line: bool = False) -> dict[str, object]:
    # Line ids run against line_number, so an order that followed the
    # primary key instead of the declared `order_by` would show.
    lines = [line(invoice_id * 10 + 2, 1), line(invoice_id * 10 + 1, 2)]
    if extra_line:
        lines.append(line(invoice_id * 10, 3))
    return {
        "id": invoice_id,
        "number": f"INV-B{invoice_id:03d}",
        "invoice_date": date(2026, 7, 15),
        "currency": "EUR",
        "status": "draft",
        "version": 1,
        "customer": customer_of(invoice_id),
        "total": Decimal(len(lines)),
        "lines": lines,
    }


class Statements:
    def __init__(self) -> None:
        self.seen: list[str] = []

    def count(self, pattern: str) -> int:
        return sum(1 for statement in self.seen if re.search(pattern, statement))


LINES = r"FROM SALES_INVOICE_LINE\b"
INVOICE_ROWS = r"FROM SALES_INVOICE\b"


@pytest.fixture
def repository() -> Iterator[SQLAlchemyRepository]:
    repository = SQLAlchemyRepository(
        compile_project(INVOICING), "sqlite+pysqlite:///:memory:"
    )
    repository.create_schema()
    repository.seed(
        "crm.Customer",
        [
            {
                "id": customer_id,
                "code": f"C{customer_id}",
                "name": f"Customer {customer_id}",
                "email": None,
                "active": True,
            }
            for customer_id in range(1, CUSTOMERS + 1)
        ],
    )
    repository.seed(
        "catalog.Product",
        [
            {
                "id": 1,
                "code": "TEST",
                "name": "Test product",
                "unit_price": Decimal("1.00"),
                "active": True,
            }
        ],
    )
    yield repository
    repository.dispose()


def seed_invoices(
    repository: SQLAlchemyRepository, *, extra_line_on: int | None = None
) -> None:
    # Inserted newest first, so an order that followed insertion instead of
    # the primary key would show too.
    repository.seed(
        "sales.Invoice",
        [
            invoice(invoice_id, extra_line=invoice_id == extra_line_on)
            for invoice_id in range(INVOICES, 0, -1)
        ],
    )


def capture(repository: SQLAlchemyRepository) -> Statements:
    statements = Statements()

    @event.listens_for(repository.engine, "before_cursor_execute")
    def capture_statement(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.seen.append(statement.upper())

    return statements


def page(records: RecordsService, entity: str) -> list[dict[str, object]]:
    return records.query(
        entity, QuerySpec(sort=(SortField("id"),), limit=INVOICES), context()
    )


def test_an_invoice_page_reads_its_lines_in_one_statement(
    repository: SQLAlchemyRepository,
) -> None:
    seed_invoices(repository)
    records = RecordsService(repository.model, repository)
    statements = capture(repository)

    listed = page(records, "sales.Invoice")

    assert statements.count(LINES) == 1
    assert [record["id"] for record in listed] == list(range(1, INVOICES + 1))
    for record in listed:
        lines = record["lines"]
        assert isinstance(lines, list)
        assert [(item["id"], item["line_number"]) for item in lines] == [
            (record["id"] * 10 + 2, 1),
            (record["id"] * 10 + 1, 2),
        ]


def test_a_customer_page_reads_no_invoices_and_no_lines(
    repository: SQLAlchemyRepository,
) -> None:
    # `invoices` is associated (no `cascade`): not part of a customer,
    # so a customer page reads none of them -- nor their lines.
    seed_invoices(repository)
    records = RecordsService(repository.model, repository)
    statements = capture(repository)

    listed = page(records, "crm.Customer")

    assert statements.count(INVOICE_ROWS) == 0
    assert statements.count(LINES) == 0
    assert [record["id"] for record in listed] == list(range(1, CUSTOMERS + 1))
    assert all("invoices" not in record for record in listed)


def test_children_keep_their_reference_to_the_parent(
    repository: SQLAlchemyRepository,
) -> None:
    # The SQL adapter's contract, two levels down, through a plan that
    # names the associated collection as a load. The service never does
    # (an associated collection is never part of a record) but the adapter
    # reads both kinds from the target table, and its rows keep the key
    # back to the parent either way: a line names its invoice.
    seed_invoices(repository)
    plan = RelationshipLoadPlan(
        loads=(
            RelationshipLoad(
                "crm.Customer", "invoices", "sales.Invoice", inverse="customer", key="id"
            ),
            RelationshipLoad(
                "sales.Invoice",
                "lines",
                "sales.InvoiceLine",
                "line_number",
                inverse="invoice",
                key="id",
            ),
        ),
    )

    customer = repository.get("crm.Customer", 1, relationships=plan)
    assert "invoices" not in repository.get("crm.Customer", 1)

    invoices = customer["invoices"]
    assert [item["id"] for item in invoices] == [3, 6, 9, 12, 15, 18, 21, 24]
    assert all(item["customer"] == 1 for item in invoices)
    assert all(
        line["invoice"] == item["id"] for item in invoices for line in item["lines"]
    )
    assert sum(len(item["lines"]) for item in invoices) == 16


def test_batches_split_at_the_identity_limit(
    repository: SQLAlchemyRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_invoices(repository)
    monkeypatch.setattr(sqlalchemy_adapter, "BATCH_IDENTITY_LIMIT", 10)
    records = RecordsService(repository.model, repository)
    statements = capture(repository)

    listed = page(records, "sales.Invoice")

    assert statements.count(LINES) == 3
    assert sum(len(record["lines"]) for record in listed) == INVOICES * 2  # type: ignore[arg-type]


def test_the_item_cap_refuses_whichever_parent_breaks_it(
    repository: SQLAlchemyRepository,
) -> None:
    seed_invoices(repository, extra_line_on=7)
    records = RecordsService(
        repository.model, repository, relationship_max_items=2
    )
    statements = capture(repository)

    with pytest.raises(RelationshipExpansionLimit, match="item"):
        page(records, "sales.Invoice")

    # The cap is applied per parent inside the statement, so a parent with
    # thousands of rows costs the cap plus one before it is refused. Only
    # the SQL can show that: the rows never reach Python to be counted.
    (line_statement,) = [s for s in statements.seen if re.search(LINES, s)]
    assert "ROW_NUMBER() OVER (PARTITION BY SALES_INVOICE_LINE.INVOICE_ID" in (
        line_statement
    )
    assert "__TIDE_RANK <=" in line_statement


def test_the_repository_refuses_a_parent_past_the_cap_on_its_own(
    repository: SQLAlchemyRepository,
) -> None:
    # The service checks the cap again as it projects; the repository may
    # not lean on that -- it is the layer that read the rows.
    seed_invoices(repository, extra_line_on=7)
    plan = RelationshipLoadPlan(
        loads=(
            RelationshipLoad(
                "sales.Invoice",
                "lines",
                "sales.InvoiceLine",
                "line_number",
                inverse="invoice",
                key="id",
            ),
        ),
        max_items=2,
    )

    with pytest.raises(RelationshipExpansionLimit, match="item"):
        repository.query(
            "sales.Invoice",
            QuerySpec(sort=(SortField("id"),), limit=INVOICES),
            relationships=plan,
        )


def test_a_parent_exactly_at_the_item_cap_is_not_refused(
    repository: SQLAlchemyRepository,
) -> None:
    seed_invoices(repository)
    records = RecordsService(
        repository.model, repository, relationship_max_items=2
    )

    listed = page(records, "sales.Invoice")

    assert [len(record["lines"]) for record in listed] == [2] * INVOICES  # type: ignore[arg-type]
