"""A record report's detail over an associated collection.

A customer's invoices are not part of the customer, so a customer report
cannot read them off the record any more. It lists them the way every other
surface does: the invoice query with the related edge, as the reader --
the owner's read, the collection field's read and the invoices' own list
grant and row policies all apply -- and refuses rather than truncates when
there are more than a report lists.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import tide.reporting.service as reporting_service
from invoicing_variants import rewritten_project
from tide import compile_project
from tide.data import InMemoryRepository, QuerySpec
from tide.reporting import ReportService
from tide.runtime import AuthorizationError, Channel, Principal, RequestContext
from tide.services import RecordsService
from tide.tui import seed_demo_data

MORA = 2
POLICIES = "security/policies.yaml"
STATEMENT = (
    "report: crm.statement\n"
    "title: Customer statement\n"
    "entity: crm.Customer\n"
    "permission: sales.invoice.report\n"
    "parameters:\n"
    "  customer_id: {type: integer, required: true}\n"
    "query:\n"
    '  criteria: "id == $customer_id"\n'
    "bands:\n"
    "  record_header:\n"
    "    - field: name\n"
    "      label: Customer\n"
    "  detail:\n"
    "    source: invoices\n"
    # The customer column is the inverse -- an odd thing to print on a
    # statement, and here so the detail's references must come named.
    "    columns: [number, status, customer, total]\n"
)


def _service(
    tmp_path: Path,
    *replacements: tuple[str, str, str],
) -> tuple[ReportService, list[QuerySpec], list[str]]:
    project = rewritten_project(tmp_path, replacements)
    (project / "reports/crm").mkdir(parents=True, exist_ok=True)
    (project / "reports/crm/statement.yaml").write_text(STATEMENT, encoding="utf-8")
    model = compile_project(project)
    repository = InMemoryRepository()
    seed_demo_data(model, repository)
    records = RecordsService(model, repository)
    asked: list[QuerySpec] = []
    query_page = records.query_page

    def recording(entity: str, query: QuerySpec, context: RequestContext) -> Any:
        asked.append(query)
        return query_page(entity, query, context)

    records.query_page = recording  # type: ignore[method-assign]
    read: list[str] = []
    get = records.get

    def reading(entity: str, identity: Any, context: RequestContext) -> Any:
        read.append(entity)
        return get(entity, identity, context)

    records.get = reading  # type: ignore[method-assign]
    return ReportService(model, records), asked, read


def _clerk() -> RequestContext:
    return RequestContext(
        Principal("report:user", roles=frozenset({"sales_clerk"})),
        channel=Channel.TUI,
    )


def test_a_record_report_lists_an_associated_collection_through_the_edge(
    tmp_path: Path,
) -> None:
    service, asked, read = _service(tmp_path)

    document = service.build_for_record("crm.statement", MORA, _clerk())

    assert [column.name for column in document.detail.columns] == [
        "number",
        "status",
        "customer",
        "total",
    ]
    assert [[cell.text for cell in row] for row in document.detail.rows] == [
        ["INV-2026-0002", "Draft", "MORA - Mora Trade", "480.00"],
        ["INV-2026-0005", "Cancelled", "MORA - Mora Trade", "240.00"],
        ["INV-2026-0008", "Draft", "MORA - Mora Trade", "720.00"],
    ]
    # One query, by the edge, asking for as many rows as a report lists.
    assert [(query.related, query.limit) for query in asked] == [
        (("crm.Customer", "invoices", MORA), 500)
    ]
    # The customer is read once, as the report's record. The invoices'
    # page already names it, so no row costs a read of its own.
    assert read == ["crm.Customer"]


def test_a_record_report_refuses_more_rows_than_it_lists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _asked, _read = _service(tmp_path)
    monkeypatch.setattr(reporting_service, "REPORT_ROW_LIMIT", 2)

    # Three invoices, two allowed: a statement that silently dropped one
    # would be wrong in a way nobody reading it could tell.
    with pytest.raises(ValueError, match="more than 2"):
        service.build_for_record("crm.statement", MORA, _clerk())


def test_a_record_report_over_rows_the_reader_may_not_list_is_refused(
    tmp_path: Path,
) -> None:
    # The clerk keeps the report grant but may not list invoices.
    service, _asked, _read = _service(
        tmp_path,
        (
            POLICIES,
            "      - catalog.product.delete\n      - sales.invoice.read\n",
            "      - catalog.product.delete\n",
        ),
    )

    with pytest.raises(AuthorizationError):
        service.build_for_record("crm.statement", MORA, _clerk())
