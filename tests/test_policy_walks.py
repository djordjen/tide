"""Row rules that walk a reference, answered alike by both adapters.

A row policy may read the record a reference names (`customer.code` on an
invoice), and the row it reaches is held to that entity's own read
criteria -- which may walk further, or count rows of their own. SQL
translates all of it from the model, in the statement that reads the row.
The in-memory store holds plain rows, so it is told which references each
entity's criteria walk, and checks every row it reaches the way SQL does:
against the reached entity's criteria, unless the rule being answered is
already that entity's (the guard that keeps a policy from recursing into
itself).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update

from test_associated_collections_absent import ADAPTERS, clerk, page, runtime
from test_policies_answered import INVOICE_BROWSE, _model, _policy
from tide.data import (
    FilterCondition,
    InMemoryRepository,
    QuerySpec,
    SortField,
    SQLAlchemyRepository,
)
from tide.data.repository import Repository
from tide.runtime import AuthorizationError
from tide.services import RecordsService

# Demo data: ADRIA (1) holds invoices 1, 4, 7; MORA (2) 2, 5 (cancelled), 8;
# LOV (3) 3, 6, 9; the runtime adds customer 4, NONE, with no invoices.


def _ids(records: list[dict[str, Any]]) -> list[Any]:
    return [record["id"] for record in records]


def _rename_customer(repository: Repository, identity: int, name: str) -> None:
    """Rename a customer behind the service's back."""

    if isinstance(repository, InMemoryRepository):
        repository._records["crm.Customer"][identity]["name"] = name
        return
    assert isinstance(repository, SQLAlchemyRepository)
    table = repository.table("crm.Customer")
    with repository.engine.begin() as connection:
        connection.execute(
            update(table).where(table.c["id"] == identity).values({table.c["name"]: name})
        )


def _fourth_adria_invoice(repository: Repository) -> None:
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


def _browse_filter(name: str, criteria: str) -> tuple[str, str, str]:
    return (
        INVOICE_BROWSE,
        "filters:\n",
        "filters:\n"
        f"  {name}:\n"
        f"    label: {name}\n"
        f'    criteria: "{criteria}"\n',
    )


def _filtered(records: RecordsService, name: str) -> list[Any]:
    return _ids(
        records.query(
            "sales.Invoice",
            QuerySpec(
                named_filter=("sales.Invoice.browse", name),
                sort=(SortField("id"),),
                limit=20,
            ),
            clerk(),
        )
    )


# --- the root's own policy -------------------------------------------------------


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_policy_reading_the_customer_lists_and_reads_what_it_should(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            _policy("not_lovcen", "sales.Invoice", "list, read", "customer.code != 'LOV'"),
        ),
    )

    listed = page(records, "sales.Invoice")
    read = records.get("sales.Invoice", 2, clerk())
    with pytest.raises(AuthorizationError):
        records.get("sales.Invoice", 3, clerk())

    assert _ids(listed) == [1, 2, 4, 5, 7, 8]
    assert read["customer"] == 2


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_update_policy_reading_the_customer_is_asked_again_at_commit(
    adapter: str, tmp_path: Path
) -> None:
    repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            _policy("named_customers", "sales.Invoice", "update", "customer.name != 'Gone'"),
        ),
    )
    kept = records.begin_edit("sales.Invoice", 2, clerk())
    kept.set("currency", "USD")
    lost = records.begin_edit("sales.Invoice", 3, clerk())
    lost.set("currency", "USD")
    _rename_customer(repository, 3, "Gone")

    committed = records.commit(kept, clerk())
    with pytest.raises(AuthorizationError):
        records.commit(lost, clerk())

    assert committed["currency"] == "USD"


# --- the rows a walk reaches ------------------------------------------------------


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_customer_a_walk_reaches_is_held_to_its_count(
    adapter: str, tmp_path: Path
) -> None:
    """Only ADRIA, with four invoices, may be read; the others read as no one."""

    repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            _policy("busy_customers", "crm.Customer", "list, read", "count(invoices) > 3"),
            _browse_filter("anyone", "customer.code != 'XYZ'"),
        ),
    )
    _fourth_adria_invoice(repository)

    assert _filtered(records, "anyone") == [1, 4, 7, 10]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_counted_invoice_is_held_to_a_policy_reading_its_customer(
    adapter: str, tmp_path: Path
) -> None:
    """MORA's invoices are hidden, so MORA counts none and is not listed."""

    _repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            _policy("invoiced_customers", "crm.Customer", "list, read", "count(invoices) > 0"),
            _policy("not_mora", "sales.Invoice", "list, read", "customer.code != 'MORA'"),
        ),
    )

    assert _ids(page(records, "crm.Customer")) == [1, 3]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_is_held_to_a_policy_reading_its_product(
    adapter: str, tmp_path: Path
) -> None:
    """Invoice 7's only line sells the annual license (product 3)."""

    _repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            _policy("no_licenses", "sales.InvoiceLine", "list, read", "product.code != 'LIC'"),
        ),
    )

    licensed = records.get("sales.Invoice", 7, clerk())
    consulting = records.get("sales.Invoice", 1, clerk())

    assert licensed["lines"] == []
    assert [line["product"] for line in consulting["lines"]] == [1]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_calculated_field_walks_only_to_a_customer_the_count_admits(
    adapter: str, tmp_path: Path
) -> None:
    """Filtering by a value read through the customer reads no one else's."""

    customer_code = (
        "models/sales/invoice.yaml",
        "  customer:\n",
        "  customer_code:\n"
        "    type: string\n"
        "    computed:\n"
        '      expression: "customer.code"\n'
        "      materialization: virtual\n"
        "\n  customer:\n",
    )
    repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            _policy("busy_customers", "crm.Customer", "list, read", "count(invoices) > 3"),
            customer_code,
        ),
    )
    _fourth_adria_invoice(repository)

    listed = records.query(
        "sales.Invoice",
        QuerySpec(
            filters=(FilterCondition("customer_code", "eq", "ADRIA"),),
            sort=(SortField("customer_code", descending=True), SortField("id")),
            limit=20,
        ),
        clerk(),
    )

    assert _ids(listed) == [1, 4, 7, 10]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_calculated_walk_counts_like_the_query_it_is_part_of(
    adapter: str, tmp_path: Path
) -> None:
    """MORA's cancelled invoice is hidden from the list, and still counted.

    The walk is part of an invoice query, so the customer's count of
    invoices does not apply the invoice's own criteria again -- the guard
    the SQL translator keeps, so a rule cannot recurse into itself. MORA
    counts three and is read; its live invoices carry its code.
    """

    customer_code = (
        "models/sales/invoice.yaml",
        "  customer:\n",
        "  customer_code:\n"
        "    type: string\n"
        "    computed:\n"
        '      expression: "customer.code"\n'
        "      materialization: virtual\n"
        "\n  customer:\n",
    )
    _repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            _policy("busy_customers", "crm.Customer", "list, read", "count(invoices) > 2"),
            _policy("live_invoices", "sales.Invoice", "list, read", "status != 'cancelled'"),
            customer_code,
        ),
    )

    listed = records.query(
        "sales.Invoice",
        QuerySpec(
            filters=(FilterCondition("customer_code", "eq", "MORA"),),
            sort=(SortField("id"),),
            limit=20,
        ),
        clerk(),
    )

    assert _ids(listed) == [2, 8]


# --- what the service checks again over a row it was handed ------------------


REFERRED_BY = (
    "models/crm/customer.yaml",
    "  active: {type: boolean, default: true, audit: values}\n",
    "  active: {type: boolean, default: true, audit: values}\n"
    "  referred_by: {type: reference, target: crm.Customer}\n",
)
# A customer ADRIA referred is not to be read; one with no referrer is.
NOT_ADRIAS = _policy(
    "not_adrias",
    "crm.Customer",
    "list, read",
    "referred_by == null or referred_by.code != 'ADRIA'",
)


def _referrals(repository: Repository) -> None:
    """ADRIA referred MORA, and NONE referred LOV."""

    for identity, referrer in ((2, 1), (3, 4)):
        if isinstance(repository, InMemoryRepository):
            repository._records["crm.Customer"][identity]["referred_by"] = referrer
            continue
        assert isinstance(repository, SQLAlchemyRepository)
        table = repository.table("crm.Customer")
        with repository.engine.begin() as connection:
            connection.execute(
                update(table)
                .where(table.c["id"] == identity)
                .values({table.c["referred_by"]: referrer})
            )


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_calculated_field_reads_through_a_customer_whose_policy_walks(
    adapter: str, tmp_path: Path
) -> None:
    """LOV is read: NONE referred it, not ADRIA. MORA is not."""

    customer_code = (
        "models/sales/invoice.yaml",
        "  customer:\n",
        "  customer_code:\n"
        "    type: string\n"
        "    computed:\n"
        '      expression: "customer.code"\n'
        "      materialization: virtual\n"
        "\n  customer:\n",
    )
    repository, records = runtime(
        adapter, _model(tmp_path, REFERRED_BY, NOT_ADRIAS, customer_code)
    )
    _referrals(repository)

    listed = page(records, "sales.Invoice")

    assert [(record["id"], record["customer_code"]) for record in listed] == [
        (1, "ADRIA"),
        (2, None),
        (3, "LOV"),
        (4, "ADRIA"),
        (5, None),
        (6, "LOV"),
        (7, "ADRIA"),
        (8, None),
        (9, "LOV"),
    ]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_reference_display_names_a_customer_whose_policy_walks(
    adapter: str, tmp_path: Path
) -> None:
    repository, records = runtime(adapter, _model(tmp_path, REFERRED_BY, NOT_ADRIAS))
    _referrals(repository)
    invoices = page(records, "sales.Invoice")

    displays = records.reference_displays("sales.Invoice", invoices, clerk())

    assert displays.display("crm.Customer", 1) == "ADRIA - Adria Consulting"
    assert displays.display("crm.Customer", 2) is None
    assert displays.display("crm.Customer", 3) == "LOV - Lovćen Studio"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_reference_display_holds_the_invoice_to_the_customer_it_walks_to(
    adapter: str, tmp_path: Path
) -> None:
    """A line names its invoice; the invoice is read only through an
    admitted customer, and the customer only with four invoices."""

    repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            _policy("busy_customers", "crm.Customer", "list, read", "count(invoices) > 3"),
            _policy("known_customers", "sales.Invoice", "list, read", "customer.code != 'XYZ'"),
        ),
    )
    _fourth_adria_invoice(repository)
    lines = [
        {"id": 1, "invoice": 1, "product": 1},
        {"id": 2, "invoice": 2, "product": 2},
    ]

    displays = records.reference_displays("sales.InvoiceLine", lines, clerk())

    assert displays.display("sales.Invoice", 1) == "INV-2026-0001"
    assert displays.display("sales.Invoice", 2) is None


# --- a reference to a row the reader may not see -----------------------------


def _retire_mora(repository: Repository) -> None:
    if isinstance(repository, InMemoryRepository):
        repository._records["crm.Customer"][2]["active"] = False
        return
    assert isinstance(repository, SQLAlchemyRepository)
    table = repository.table("crm.Customer")
    with repository.engine.begin() as connection:
        connection.execute(
            update(table).where(table.c["id"] == 2).values({table.c["active"]: False})
        )


ACTIVE_CUSTOMERS = _policy("active_only", "crm.Customer", "list, read", "active == true")


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_hidden_customer_still_fills_the_reference_to_it(
    adapter: str, tmp_path: Path
) -> None:
    """MORA is retired, so hidden; its invoices still name a customer.

    `customer == null` reads the reference, which holds MORA's key; only
    what is read through it is missing. The store holding plain rows read
    the hidden row as no customer at all and let MORA's invoices through.
    """

    repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            ACTIVE_CUSTOMERS,
            _policy(
                "mora_or_nobody",
                "sales.Invoice",
                "list, read",
                "customer == null or customer.code == 'MORA'",
            ),
        ),
    )
    _retire_mora(repository)

    assert _ids(page(records, "sales.Invoice")) == []


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_hidden_customer_reads_as_a_row_with_nothing_in_it(
    adapter: str, tmp_path: Path
) -> None:
    """The statement reads MORA's code as missing, and so does the check after it.

    The service's own check of each row read a hidden customer as a refusal
    and failed the whole list, where the statement had read it as a row
    with nothing in it and kept MORA's invoices.
    """

    repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            ACTIVE_CUSTOMERS,
            _policy(
                "code_unknown_or_not_lov",
                "sales.Invoice",
                "list, read",
                "customer.code == null or customer.code != 'LOV'",
            ),
        ),
    )
    _retire_mora(repository)

    assert _ids(page(records, "sales.Invoice")) == [1, 2, 4, 5, 7, 8]
    assert records.get("sales.Invoice", 2, clerk())["customer"] == 2
