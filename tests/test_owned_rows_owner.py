"""An owned row carries the reference to the record it belongs to.

An invoice's lines are part of the invoice, and each says which invoice:
``line.invoice`` is the invoice's identity on every surface and on both
adapters, whether the line was seeded, read or just created. The owner
assigns it -- a caller never supplies it, and whatever a line in hand says
is replaced by the record it is saved with. A rule on a line reads the
invoice through it: while the invoice is being edited, the invoice as it
stands in the edit, unsaved changes included; on a read, the invoice as
stored.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from test_associated_collections_absent import ADAPTERS, TOKEN, clerk, page, runtime
from test_policies_answered import _model, _policy
from tide.compiler.normalized import ApplicationModel
from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app
from tide.data import InMemoryRepository
from tide.data.repository import Repository
from tide.mcp import RuntimeMcpService
from tide.reporting import ReportService
from tide.runtime import (
    Channel,
    ImmutableFieldError,
    Principal,
    RequestContext,
    ValidationFailed,
)
from tide.runtime.application import configure_application_runtime
from tide.services import ActionService, AuditHistoryService, RecordsService


LINE = "models/sales/invoice_line.yaml"

# Demo data: invoices 2, 3, 6 and 8 are drafts with one line each (the
# line's id is the invoice's), 1, 4 and 7 are posted, 5 is cancelled, and 9
# is a draft with no lines.
POSTED = 1
DRAFT = 2
CANCELLED = 5


def _line_field(name: str, expression: str, materialization: str) -> tuple[str, str, str]:
    return (
        LINE,
        "  total:\n",
        f"  {name}:\n"
        "    type: string\n"
        "    computed:\n"
        f'      expression: "{expression}"\n'
        f"      materialization: {materialization}\n"
        "\n"
        "  total:\n",
    )


def _line_rule(name: str, assertion: str, message: str) -> tuple[str, str, str]:
    return (
        LINE,
        "validations:\n",
        "validations:\n"
        f"  - id: {name}\n"
        f'    assert: "{assertion}"\n'
        f"    message: {message}\n",
    )


NO_XXX = _line_rule(
    "line_currency_known",
    "invoice.currency != 'XXX'",
    "A line cannot be sold in XXX.",
)


def _new_invoice(currency: str = "EUR") -> dict[str, Any]:
    return {
        "invoice_date": date(2026, 7, 20),
        "currency": currency,
        "customer": 1,
        "lines": [
            {
                "line_number": number,
                "description": f"Line {number}",
                "quantity": Decimal("1"),
                "unit_price": Decimal("85.00"),
                "product": 1,
            }
            for number in (1, 2)
        ],
    }


def _runtime(adapter: str, model: ApplicationModel) -> tuple[Repository, RecordsService]:
    """The demo runtime with the application's handlers registered."""

    repository, records = runtime(adapter, model)
    configure_application_runtime(model, records, ActionService(model, records))
    return repository, records


def _owners(record: dict[str, Any]) -> list[Any]:
    return [line["invoice"] for line in record["lines"]]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_names_its_invoice_on_every_service_path(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = _runtime(adapter, _model(tmp_path))

    read = records.get("sales.Invoice", DRAFT, clerk())
    listed = page(records, "sales.Invoice")
    created = records.commit(
        records.create("sales.Invoice", clerk(), _new_invoice()), clerk()
    )
    reread = records.get("sales.Invoice", created["id"], clerk())
    session = records.begin_edit("sales.Invoice", DRAFT, clerk())

    assert _owners(read) == [DRAFT]
    assert all(_owners(record) == [record["id"]] * len(record["lines"]) for record in listed)
    assert _owners(created) == [created["id"], created["id"]]
    assert _owners(reread) == [created["id"], created["id"]]
    assert _owners(session.values) == [DRAFT]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_rest_and_mcp_name_the_invoice_a_line_belongs_to(
    adapter: str, tmp_path: Path
) -> None:
    model = _model(tmp_path)
    _repository, records = runtime(adapter, model)
    actions = ActionService(model, records)
    configure_application_runtime(model, records, actions)
    mcp = RuntimeMcpService(
        model,
        records,
        actions=actions,
        audits=AuditHistoryService(
            model, actions.execution_store, records, records.security
        ),
        reports=ReportService(model, records),
    )
    app = build_fastapi_app(
        model,
        records,
        DevelopmentTokenAuthenticator(
            TOKEN, Principal("api:test", roles=frozenset({"sales_clerk"}))
        ),
        actions=actions,
    )
    headers = {"Authorization": f"Bearer {TOKEN}"}

    async def exercise() -> tuple[httpx.Response, httpx.Response]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            return (
                await client.get(f"/api/v1/invoices/{DRAFT}", headers=headers),
                await client.post(
                    "/api/v1/invoices",
                    headers=headers,
                    json={
                        "invoice_date": "2026-07-20",
                        "currency": "EUR",
                        "customer": 1,
                        "lines": [
                            {
                                "line_number": 1,
                                "description": "Consulting",
                                "quantity": "1",
                                "unit_price": "85.00",
                                "product": 1,
                            }
                        ],
                    },
                ),
            )

    rest, created = asyncio.run(exercise())
    record = mcp.record(
        "sales.Invoice",
        str(DRAFT),
        RequestContext(
            Principal("mcp:test", roles=frozenset({"sales_clerk"})),
            channel=Channel.MCP,
        ),
    ).model_dump(mode="json")

    assert rest.status_code == 200
    assert _owners(rest.json()) == [DRAFT]
    assert created.status_code == 201, created.text
    assert _owners(created.json()) == [created.json()["id"]]
    assert _owners(record["record"]) == [DRAFT]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_calculation_reads_its_invoice(adapter: str, tmp_path: Path) -> None:
    _repository, records = _runtime(
        adapter,
        _model(tmp_path, _line_field("invoice_number", "invoice.number", "virtual")),
    )

    read = records.get("sales.Invoice", DRAFT, clerk())
    created = records.commit(
        records.create("sales.Invoice", clerk(), _new_invoice()), clerk()
    )

    assert [line["invoice_number"] for line in read["lines"]] == ["INV-2026-0002"]
    assert [line["invoice_number"] for line in created["lines"]] == [
        created["number"],
        created["number"],
    ]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_policy_over_its_invoice_admits_the_lines_it_should(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = _runtime(
        adapter,
        _model(
            tmp_path,
            _policy(
                "lines_of_live_invoices",
                "sales.InvoiceLine",
                "list, read",
                "invoice.status != 'cancelled'",
            ),
        ),
    )

    created = records.commit(
        records.create("sales.Invoice", clerk(), _new_invoice()), clerk()
    )

    assert [line["id"] for line in records.get("sales.Invoice", DRAFT, clerk())["lines"]] == [
        DRAFT
    ]
    assert records.get("sales.Invoice", CANCELLED, clerk())["lines"] == []
    assert len(records.get("sales.Invoice", created["id"], clerk())["lines"]) == 2
    assert {
        record["id"]: len(record["lines"]) for record in page(records, "sales.Invoice")
    }[DRAFT] == 1


def test_the_in_memory_store_takes_a_lines_invoice_from_where_the_line_is_held(
    tmp_path: Path,
) -> None:
    # Here a line lives inside its invoice, so that is what it belongs to --
    # whatever the stored row says, or does not.
    repository, records = runtime("memory", _model(tmp_path))
    assert isinstance(repository, InMemoryRepository)
    lines = repository._records["sales.Invoice"][DRAFT]["lines"]
    del lines[0]["invoice"]
    lines.append({**lines[0], "id": 100, "line_number": 2, "invoice": 3})

    assert _owners(records.get("sales.Invoice", DRAFT, clerk())) == [DRAFT, DRAFT]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_invoice_assigns_its_lines_and_never_asks_about_them(
    adapter: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, records = _runtime(adapter, _model(tmp_path))
    asked: list[tuple[str, Any]] = []
    exists: Callable[[str, Any], bool] = repository.exists

    def counting(entity: str, identity: Any) -> bool:
        asked.append((entity, identity))
        return exists(entity, identity)

    monkeypatch.setattr(repository, "exists", counting)
    session = records.begin_edit("sales.Invoice", DRAFT, clerk())
    lines = [dict(line) for line in session.values["lines"]]
    lines[0]["invoice"] = 3
    lines.append(
        {
            "line_number": 2,
            "description": "Added",
            "quantity": Decimal("1"),
            "unit_price": Decimal("85.00"),
            "product": 1,
            "invoice": 999,
        }
    )
    session.set("lines", lines)

    committed = records.commit(session, clerk())

    assert _owners(committed) == [DRAFT, DRAFT]
    assert _owners(records.get("sales.Invoice", DRAFT, clerk())) == [DRAFT, DRAFT]
    assert [line["id"] for line in records.get("sales.Invoice", 3, clerk())["lines"]] == [3]
    assert [entity for entity, _identity in asked if entity == "sales.Invoice"] == []


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_rule_reads_the_invoice_as_it_is_being_edited(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = _runtime(adapter, _model(tmp_path, NO_XXX))

    refused = records.begin_edit("sales.Invoice", DRAFT, clerk())
    refused.set("currency", "XXX")
    with pytest.raises(ValidationFailed, match="A line cannot be sold in XXX"):
        records.commit(refused, clerk())

    with pytest.raises(ValidationFailed, match="A line cannot be sold in XXX"):
        records.commit(
            records.create("sales.Invoice", clerk(), _new_invoice("XXX")), clerk()
        )

    accepted = records.begin_edit("sales.Invoice", DRAFT, clerk())
    accepted.set("currency", "USD")
    assert records.commit(accepted, clerk())["currency"] == "USD"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_calculation_a_line_rule_reads_sees_the_invoice_as_edited(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = _runtime(
        adapter,
        _model(
            tmp_path,
            _line_field("sold_in", "invoice.currency", "virtual"),
            _line_rule(
                "line_currency_known", "sold_in != 'XXX'", "A line cannot be sold in XXX."
            ),
        ),
    )

    refused = records.begin_edit("sales.Invoice", DRAFT, clerk())
    refused.set("currency", "XXX")
    with pytest.raises(ValidationFailed, match="A line cannot be sold in XXX"):
        records.commit(refused, clerk())

    accepted = records.begin_edit("sales.Invoice", DRAFT, clerk())
    accepted.set("currency", "USD")
    assert records.commit(accepted, clerk())["currency"] == "USD"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_stored_line_calculation_takes_the_invoice_as_edited(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = _runtime(
        adapter,
        _model(tmp_path, _line_field("sold_in", "invoice.currency", "stored")),
    )

    session = records.begin_edit("sales.Invoice", DRAFT, clerk())
    session.set("currency", "USD")
    committed = records.commit(session, clerk())
    created = records.commit(
        records.create("sales.Invoice", clerk(), _new_invoice("GBP")), clerk()
    )

    assert [line["sold_in"] for line in committed["lines"]] == ["USD"]
    assert [
        line["sold_in"] for line in records.get("sales.Invoice", DRAFT, clerk())["lines"]
    ] == ["USD"]
    assert [line["sold_in"] for line in created["lines"]] == ["GBP", "GBP"]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_posted_invoices_lines_are_frozen_by_the_invoices_own_lock(
    adapter: str, tmp_path: Path
) -> None:
    # What freezes them is the lock `post` derives on `lines`. The lines
    # once declared `invoice.status != 'draft'` on each field as well, and
    # nothing read those.
    _repository, records = _runtime(adapter, _model(tmp_path))
    session = records.begin_edit("sales.Invoice", POSTED, clerk())
    lines = [dict(line) for line in session.values["lines"]]
    lines[0]["quantity"] = Decimal("11")
    session.set("lines", lines)

    with pytest.raises(ImmutableFieldError, match="'lines'"):
        records.commit(session, clerk())
