"""A row rule that looks at a row of its own kind reads that row as stored.

A customer's visibility rule may follow `referred_by` to another customer,
or count the customers it referred. Holding that other customer to the same
rule would make its visibility hang on its own referrer's, and that one's on
the next -- a chain with no fixed end. So the rule reads a row of the kind it
is judging as stored, whether or not the reader may see it: what SQL has
always done, and now what the service's own check of a row agrees with
(ruled 2026-12-10). Before, the two disagreed and the whole list failed.

ADRIA (1) referred MORA (2), and MORA referred LOV (3); NONE (4) has no
referrer.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update

from test_associated_collections_absent import ADAPTERS, clerk, page, runtime
from test_policies_answered import _model, _policy
from test_policy_walks import REFERRED_BY
from tide.data import InMemoryRepository, SQLAlchemyRepository
from tide.data.repository import Repository
from tide.runtime import AuthorizationError
from tide.services import RecordsService

REFERRALS = (
    "models/crm/customer.yaml",
    "  referred_by: {type: reference, target: crm.Customer}\n",
    "  referred_by: {type: reference, target: crm.Customer}\n"
    "  referrals:\n"
    "    type: collection\n"
    "    target: crm.Customer\n"
    "    inverse: referred_by\n",
)


def _chain(repository: Repository) -> None:
    for identity, referrer in ((2, 1), (3, 2)):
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


def _codes(records: list[dict[str, Any]]) -> list[str]:
    return [record["code"] for record in records]


def _service(adapter: str, tmp_path: Path, criteria: str, *extra: Any) -> RecordsService:
    repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            REFERRED_BY,
            *extra,
            _policy("referrers", "crm.Customer", "list, read", criteria),
        ),
    )
    _chain(repository)
    return records


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_rule_reads_the_customer_it_walks_to_as_stored(
    adapter: str, tmp_path: Path
) -> None:
    """MORA is hidden -- ADRIA referred it -- yet LOV's rule reads MORA's code."""

    records = _service(
        adapter, tmp_path, "referred_by != null and referred_by.code != 'ADRIA'"
    )

    assert _codes(page(records, "crm.Customer")) == ["LOV"]
    assert records.get("crm.Customer", 3, clerk())["code"] == "LOV"
    with pytest.raises(AuthorizationError):
        records.get("crm.Customer", 2, clerk())


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_rule_counts_the_customers_of_its_own_kind_as_stored(
    adapter: str, tmp_path: Path
) -> None:
    """LOV is hidden -- it referred no one -- yet MORA's count reads it."""

    records = _service(
        adapter,
        tmp_path,
        "referred_by == null or count(referrals) > 0",
        REFERRALS,
    )

    assert _codes(page(records, "crm.Customer")) == ["ADRIA", "MORA", "NONE"]
    assert records.get("crm.Customer", 2, clerk())["code"] == "MORA"


LAST_INVOICE = (
    "models/crm/customer.yaml",
    "  active: {type: boolean, default: true, audit: values}\n",
    "  active: {type: boolean, default: true, audit: values}\n"
    "  last_invoice: {type: reference, target: sales.Invoice}\n",
)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_rule_that_loops_back_reads_the_row_it_started_from_as_stored(
    adapter: str, tmp_path: Path
) -> None:
    """Invoice -> customer -> invoice: the loop reads the invoice as stored.

    ADRIA's last invoice is LOV's invoice 3, which the invoice rule hides.
    Listing invoices, the invoice rule asks about ADRIA, and ADRIA's rule
    asks about invoice 3 -- an invoice, the kind already being judged, so
    it is read as stored and ADRIA passes. Listing customers, invoice 3 is
    the first invoice asked about: it is judged, hidden, and ADRIA with it.
    """

    repository, records = runtime(
        adapter,
        _model(
            tmp_path,
            LAST_INVOICE,
            _policy("not_lov", "sales.Invoice", "list, read", "customer.code != 'LOV'"),
            _policy(
                "last_numbered",
                "crm.Customer",
                "list, read",
                "last_invoice == null or last_invoice.number != null",
            ),
        ),
    )
    if isinstance(repository, InMemoryRepository):
        repository._records["crm.Customer"][1]["last_invoice"] = 3
    else:
        assert isinstance(repository, SQLAlchemyRepository)
        table = repository.table("crm.Customer")
        with repository.engine.begin() as connection:
            connection.execute(
                update(table).where(table.c["id"] == 1).values({table.c["last_invoice"]: 3})
            )

    assert [record["id"] for record in page(records, "sales.Invoice")] == [1, 2, 4, 5, 7, 8]
    assert records.get("sales.Invoice", 1, clerk())["number"] == "INV-2026-0001"
    assert _codes(page(records, "crm.Customer")) == ["MORA", "LOV", "NONE"]
