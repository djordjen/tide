"""Row rules over rows a record does not hold, answered where the rows are (D2a).

A row policy, a lookup filter or a named criterion may count an associated
collection: it is a question about the target table, and the repository
answers it in the statement that reads the row -- a correlated subquery in
SQL, the in-memory store's own rows on a scratch copy. Nothing re-evaluates
such a rule over a row in hand, which no longer carries the rows; where no
fresh read answered it, the service asks the repository again, and no
related row comes back.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import event, update

from invoicing_variants import rewritten_project, with_runtime
from test_associated_collections_absent import ADAPTERS, TOKEN, clerk, page, runtime
from tide import compile_project
from tide.calculated import AssociatedRows
from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app
from tide.compiler.normalized import ApplicationModel
from tide.data import InMemoryRepository, QuerySpec, SQLAlchemyRepository, SortField
from tide.data.repository import RelationshipLoadPlan, Repository
from tide.runtime import AuthorizationError, Principal
from tide.runtime.errors import ValidationFailed
from tide.services import RecordsService

POLICIES = "security/policies.yaml"
CUSTOMER = "models/crm/customer.yaml"
INVOICE = "models/sales/invoice.yaml"
INVOICE_BROWSE = "views/sales/invoice-browse.yaml"
# A row read is a statement selecting the invoice's columns; a count is a
# subquery that names none of them.
INVOICE_ROWS = re.compile(r"SALES_INVOICE\.NUMBER\b")


def _policy(name: str, entity: str, operations: str, criteria: str) -> tuple[str, str, str]:
    return (
        POLICIES,
        "row_policies:\n",
        "row_policies:\n"
        f"  - id: {name}\n"
        f"    entity: {entity}\n"
        f"    operations: [{operations}]\n"
        f'    criteria: "{criteria}"\n'
        "\n",
    )


INVOICED_ONLY = _policy(
    "invoiced_customers", "crm.Customer", "list, read, update", "count(invoices) > 0"
)
LIVE_INVOICES = _policy(
    "live_invoices", "sales.Invoice", "list, read", "status != 'cancelled'"
)


def _model(tmp_path: Path, *rewrites: tuple[str, str, str]) -> ApplicationModel:
    return compile_project(rewritten_project(tmp_path, rewrites))


def _statements(repository: Repository) -> list[str]:
    assert isinstance(repository, SQLAlchemyRepository)
    statements: list[str] = []

    @event.listens_for(repository.engine, "before_cursor_execute")
    def capture(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append(statement.upper())

    return statements


def _move_invoices(repository: Repository, source: int, target: int) -> None:
    """Reassign every invoice of ``source`` behind the service's back."""

    if isinstance(repository, InMemoryRepository):
        for row in repository._records["sales.Invoice"].values():
            if row["customer"] == source:
                row["customer"] = target
        return
    assert isinstance(repository, SQLAlchemyRepository)
    table = repository.table("sales.Invoice")
    customer = table.c["customer"]  # keyed by field name, stored as customer_id
    with repository.engine.begin() as connection:
        connection.execute(
            update(table).where(customer == source).values({customer: target})
        )


# --- the reads ---------------------------------------------------------------


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_policy_counting_invoices_admits_the_rows_it_should(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(adapter, _model(tmp_path, INVOICED_ONLY))

    listed = page(records, "crm.Customer")
    read = records.get("crm.Customer", 2, clerk())
    with pytest.raises(AuthorizationError):
        records.get("crm.Customer", 4, clerk())

    assert [record["id"] for record in listed] == [1, 2, 3]
    assert read["code"] == "MORA"
    for shown in (*listed, read):
        assert "invoices" not in shown


def test_reading_a_customer_reads_no_invoice_rows(tmp_path: Path) -> None:
    repository, records = runtime("sql", _model(tmp_path, INVOICED_ONLY))
    statements = _statements(repository)

    page(records, "crm.Customer")
    records.get("crm.Customer", 2, clerk())

    assert not [s for s in statements if INVOICE_ROWS.search(s)]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_reference_display_honours_a_count_of_what_the_reader_may_read(
    adapter: str, tmp_path: Path
) -> None:
    """MORA has three invoices, one cancelled: the reader may read two."""

    _repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            _policy("busy_customers", "crm.Customer", "list, read", "count(invoices) > 2"),
            LIVE_INVOICES,
        ),
    )
    invoices = records.query(
        "sales.Invoice", QuerySpec(sort=(SortField("id"),), limit=20), clerk()
    )

    displays = records.reference_displays("sales.Invoice", invoices, clerk())

    assert displays.display("crm.Customer", 1) == "ADRIA - Adria Consulting"
    assert displays.display("crm.Customer", 2) is None


# --- the commit ----------------------------------------------------------------


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_commit_is_refused_when_the_counted_rows_left_in_between(
    adapter: str, tmp_path: Path
) -> None:
    repository, records = runtime(adapter, _model(tmp_path, INVOICED_ONLY))
    kept = records.begin_edit("crm.Customer", 1, clerk())
    kept.set("name", "Adria Consulting d.o.o.")
    lost = records.begin_edit("crm.Customer", 3, clerk())
    lost.set("name", "Lovćen")
    _move_invoices(repository, 3, 2)

    committed = records.commit(kept, clerk())
    with pytest.raises(AuthorizationError):
        records.commit(lost, clerk())

    assert committed["name"] == "Adria Consulting d.o.o."
    assert "invoices" not in committed


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_refused_row_is_refused_before_its_values_are_checked(
    adapter: str, tmp_path: Path
) -> None:
    """The write would refuse the row too; asking first means a person
    who may not update it is told so, not what is wrong with the values."""

    repository, records = runtime(adapter, _model(tmp_path, INVOICED_ONLY))
    lost = records.begin_edit("crm.Customer", 3, clerk())
    lost.set("name", None)
    _move_invoices(repository, 3, 2)

    with pytest.raises(AuthorizationError):
        records.commit(lost, clerk())


def test_a_commit_asks_for_the_count_and_reads_no_invoice_rows(tmp_path: Path) -> None:
    repository, records = runtime("sql", _model(tmp_path, INVOICED_ONLY))
    session = records.begin_edit("crm.Customer", 1, clerk())
    session.set("name", "Adria Consulting d.o.o.")
    statements = _statements(repository)

    records.commit(session, clerk())

    assert not [s for s in statements if INVOICE_ROWS.search(s)]


# --- the lookup filter ---------------------------------------------------------


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_lookup_filter_counting_invoices_is_asked_of_the_repository(
    adapter: str, tmp_path: Path
) -> None:
    """Customer 4 has none, ADRIA three: only the first may be newly chosen."""

    _repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            (
                INVOICE,
                "    inverse: invoices\n",
                "    inverse: invoices\n"
                '    lookup_filter: "count(invoices) < 3"\n',
            ),
        ),
    )
    accepted = records.begin_edit("sales.Invoice", 2, clerk())
    accepted.set("customer", 4)
    refused = records.begin_edit("sales.Invoice", 8, clerk())
    refused.set("customer", 1)

    assert records.commit(accepted, clerk())["customer"] == 4
    with pytest.raises(ValidationFailed) as failure:
        records.commit(refused, clerk())
    assert [issue.rule for issue in failure.value.issues] == ["lookup_filter"]


# --- the advisory ----------------------------------------------------------------


def test_rest_names_no_writable_field_on_a_row_the_update_policy_refuses(
    tmp_path: Path,
) -> None:
    model = _model(
        tmp_path,
        _policy("invoiced_updates", "crm.Customer", "update", "count(invoices) > 0"),
    )
    repository = InMemoryRepository()
    from tide.tui import seed_demo_data

    seed_demo_data(model, repository)
    repository.seed(
        "crm.Customer",
        [{"id": 4, "code": "NONE", "name": "No invoices yet", "email": None, "active": True}],
    )
    app = build_fastapi_app(
        model,
        with_runtime(RecordsService(model, repository)),
        DevelopmentTokenAuthenticator(
            TOKEN, Principal("api:test", roles=frozenset({"sales_clerk"}))
        ),
    )
    headers = {"Authorization": f"Bearer {TOKEN}"}

    async def exercise() -> tuple[httpx.Response, httpx.Response]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            return (
                await client.get("/api/v1/customers/1", headers=headers),
                await client.get("/api/v1/customers/4", headers=headers),
            )

    invoiced, uninvoiced = asyncio.run(exercise())

    assert invoiced.status_code == uninvoiced.status_code == 200
    writable: Any = (invoiced.json().get("_tide") or {}).get("writable_fields")
    assert "name" in writable
    # The REST model spells an absent `_tide` as null.
    assert "writable_fields" not in (uninvoiced.json().get("_tide") or {})


# --- what the store lays on stays there -----------------------------------------


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_count_is_not_held_to_the_expansion_cap(
    adapter: str, tmp_path: Path
) -> None:
    """A thousand and one invoices is a number, not a list to show."""

    count = (
        CUSTOMER,
        "  invoices:\n",
        "  invoice_count:\n"
        "    type: integer\n"
        "    computed:\n"
        '      expression: "count(invoices)"\n'
        "      materialization: virtual\n"
        "\n  invoices:\n",
    )
    repository, records = runtime(adapter, _model(tmp_path, INVOICED_ONLY, count))
    repository.seed(
        "sales.Invoice",
        [
            {
                "id": 100 + index,
                "number": f"INV-BULK-{index:04d}",
                "invoice_date": date(2026, 8, 1),
                "currency": "EUR",
                "status": "draft",
                "version": 1,
                "customer": 4,
                "lines": [],
                "total": Decimal("0.00"),
            }
            for index in range(records.relationship_max_items + 1)
        ],
    )

    read = records.get("crm.Customer", 4, clerk())

    assert read["invoice_count"] == records.relationship_max_items + 1


def test_the_memory_store_returns_none_of_the_rows_it_counted() -> None:
    repository = InMemoryRepository()
    repository.seed("crm.Customer", [{"id": 1, "code": "A", "name": "A", "active": True}])
    repository.seed(
        "sales.Invoice",
        [{"id": 1, "number": "N-1", "customer": 1, "status": "draft", "lines": []}],
    )
    plan = RelationshipLoadPlan(
        associated=(
            AssociatedRows(
                source="crm.Customer",
                field="invoices",
                target="sales.Invoice",
                inverse="customer",
                key="id",
            ),
        ),
    )

    read = repository.get(
        "crm.Customer", 1, row_criteria=("count(invoices) == 1",), relationships=plan
    )
    listed = repository.query(
        "crm.Customer",
        QuerySpec(sort=(SortField("id"),)),
        row_criteria=("count(invoices) == 1",),
        relationships=plan,
    )
    many = repository.get_many(
        "crm.Customer", [1], row_criteria=("count(invoices) == 1",), relationships=plan
    )

    assert [row["id"] for row in listed] == [1] and list(many) == [1]
    for row in (read, *listed, *many.values()):
        assert "invoices" not in row


# --- counting through a reference ---------------------------------------------


def _busy_customer(threshold: int) -> tuple[str, str, str]:
    return (
        INVOICE_BROWSE,
        "filters:\n",
        "filters:\n"
        "  busy_customer:\n"
        "    label: Busy customer\n"
        f'    criteria: "count(customer.invoices) > {threshold}"\n',
    )


def _busy_invoices(records: RecordsService) -> list[Any]:
    listed = records.query(
        "sales.Invoice",
        QuerySpec(
            named_filter=("sales.Invoice.browse", "busy_customer"),
            sort=(SortField("id"),),
            limit=20,
        ),
        clerk(),
    )
    return [record["id"] for record in listed]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_named_filter_counts_the_rows_of_the_record_it_walks_to(
    adapter: str, tmp_path: Path
) -> None:
    """ADRIA gets a fourth invoice; only ADRIA's invoices are busy."""

    repository, records = runtime(adapter, _model(tmp_path, _busy_customer(3)))
    repository.seed(
        "sales.Invoice",
        [
            {
                "id": 10,
                "number": "INV-2026-0010",
                "invoice_date": date(2026, 7, 19),
                "currency": "EUR",
                "status": "draft",
                "version": 1,
                "customer": 1,
                "lines": [],
                "total": Decimal("0.00"),
            }
        ],
    )

    assert _busy_invoices(records) == [1, 4, 7, 10]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_counting_the_queried_entity_does_not_apply_its_own_criteria_again(
    adapter: str, tmp_path: Path
) -> None:
    """MORA's cancelled invoice is hidden, and still counted.

    Counting invoices from an invoice's rule is counting the entity whose
    rule this is: the SQL translator does not reapply that entity's own
    criteria inside it -- the guard that keeps a policy from recursing into
    itself -- and the in-memory store follows it. So MORA counts three, and
    its two live invoices are busy; only the cancelled one is not listed.
    """

    _repository, records = runtime(
        adapter, _model(tmp_path, LIVE_INVOICES, _busy_customer(2))
    )

    assert _busy_invoices(records) == [1, 2, 3, 4, 6, 7, 8, 9]
