"""A line's own field locks: each stored line judged on its own (ruled 1B).

An owned row's field may declare `immutable_when`, and it holds that field
on that line only: the commit refuses a change to it, REST names the line's
locked fields beside the line, and both line editors close the field on
that row while its neighbours stay open. Before, the declaration was
accepted and read by nothing.

A lock judges the line as stored, with its owner as stored and the rows it
walks to -- what the record-level lock judges, one level down. A line not
stored yet has no stored value to keep, and is not held to its fields'
locks; what closes a collection to new lines is the owner's lock on it.

Invoice 3's line sells product LIC, invoice 6's sells CONS; invoice 2 is
Mora's and invoice 3 Lovćen's. All four are drafts.
"""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from test_associated_collections_absent import (
    ADAPTERS,
    BASE_URL,
    TOKEN,
    _http_client,
    clerk,
)
from test_rule_walks import LINE, _app, _get, _services
from tide.api.client import TideApiClient
from tide.api.remote import RemoteRecordsService
from tide.runtime import Channel, ImmutableFieldError, Principal, RequestContext
from tide.services import RecordsService

LICENSED_PRICE = (
    LINE,
    "  unit_price:\n",
    "  unit_price:\n    immutable_when: \"product.code == 'LIC'\"\n",
)
MORA_QUANTITY = (
    LINE,
    "  quantity:\n",
    "  quantity:\n    immutable_when: \"invoice.customer.code == 'MORA'\"\n",
)


def _edit_line(
    records: RecordsService, invoice: int, **changes: Any
) -> dict[str, Any]:
    session = records.begin_edit("sales.Invoice", invoice, clerk())
    lines = deepcopy(session.values["lines"])
    lines[0].update(changes)
    session.set("lines", lines)
    return records.commit(session, clerk())


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_lock_holds_its_field_on_that_line_only(
    tmp_path: Path, adapter: str
) -> None:
    records, _actions = _services(tmp_path, adapter, [LICENSED_PRICE])

    with pytest.raises(ImmutableFieldError) as refused:
        _edit_line(records, 3, unit_price=Decimal("999.00"))
    saved = _edit_line(records, 3, description="Licence, renewed")
    cheaper = _edit_line(records, 6, unit_price=Decimal("80.00"))

    assert refused.value.field == "unit_price"
    assert saved["lines"][0]["description"] == "Licence, renewed"
    assert cheaper["lines"][0]["unit_price"] == Decimal("80.00")


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_lock_judges_the_line_as_stored(
    tmp_path: Path, adapter: str
) -> None:
    """Changing the product in the same save neither opens nor closes the lock."""

    records, _actions = _services(tmp_path, adapter, [LICENSED_PRICE])

    with pytest.raises(ImmutableFieldError):
        _edit_line(records, 3, product=1, unit_price=Decimal("85.00"))
    moved = _edit_line(records, 6, product=3, unit_price=Decimal("1100.00"))

    assert moved["lines"][0]["unit_price"] == Decimal("1100.00")


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_lock_reads_through_its_owner(tmp_path: Path, adapter: str) -> None:
    records, _actions = _services(tmp_path, adapter, [MORA_QUANTITY])

    with pytest.raises(ImmutableFieldError):
        _edit_line(records, 2, quantity=Decimal("5"))
    saved = _edit_line(records, 3, quantity=Decimal("5"))

    assert saved["lines"][0]["quantity"] == Decimal("5")


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_new_line_is_not_held_to_its_fields_locks(
    tmp_path: Path, adapter: str
) -> None:
    records, _actions = _services(tmp_path, adapter, [LICENSED_PRICE])
    session = records.begin_edit("sales.Invoice", 3, clerk())
    lines = deepcopy(session.values["lines"])
    lines.append(
        {
            "line_number": 2,
            "description": "Second seat",
            "quantity": Decimal("1"),
            "unit_price": Decimal("1000.00"),
            "product": 3,
        }
    )
    session.set("lines", lines)

    saved = records.commit(session, clerk())

    assert [line["unit_price"] for line in saved["lines"]] == [
        Decimal("1200.00"),
        Decimal("1000.00"),
    ]


def _locked(line: dict[str, Any]) -> list[str] | None:
    return (line.get("_tide") or {}).get("locked_fields")


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_rest_names_each_lines_locked_fields(tmp_path: Path, adapter: str) -> None:
    records, actions = _services(tmp_path, adapter, [LICENSED_PRICE, MORA_QUANTITY])
    app = _app(records, actions, "sales_clerk")

    mora, lov, consulting = _get(
        app, "/api/v1/invoices/2", "/api/v1/invoices/3", "/api/v1/invoices/6"
    )

    assert _locked(mora["lines"][0]) == ["quantity"]
    assert _locked(lov["lines"][0]) == ["unit_price"]
    assert _locked(consulting["lines"][0]) is None


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_lock_over_a_withheld_value_holds_for_that_reader(
    tmp_path: Path, adapter: str
) -> None:
    """The clerk may not read a product's code, so the lock cannot be judged."""

    records, actions = _services(
        tmp_path,
        adapter,
        [
            LICENSED_PRICE,
            (
                "security/policies.yaml",
                "field_policies:\n",
                "field_policies:\n"
                "  - entity: catalog.Product\n"
                "    field: code\n"
                "    read: crm.customer.audit\n"
                "\n",
            ),
        ],
    )

    (clerks,) = _get(_app(records, actions, "sales_clerk"), "/api/v1/invoices/6")
    (auditors,) = _get(_app(records, actions, "auditor"), "/api/v1/invoices/6")

    assert _locked(clerks["lines"][0]) == ["unit_price"]
    assert _locked(auditors["lines"][0]) is None


def test_the_remote_twin_reads_a_line_lock_and_walks_for_it(tmp_path: Path) -> None:
    records, actions = _services(tmp_path, "memory", [LICENSED_PRICE])
    app = _app(records, actions, "sales_clerk")
    model = records.model
    with _http_client(app) as transport:
        client = TideApiClient(model, BASE_URL, TOKEN, http_client=transport)
        session = client.connect()
        context = RequestContext(
            Principal(session.principal, roles=frozenset(session.roles)),
            channel=Channel.TUI,
        )
        remote = RemoteRecordsService(model, client, session)
        record = remote.get("sales.Invoice", 3, context)
        (state,) = remote.state_values("sales.Invoice", (record,), context)

    assert record["lines"][0]["unit_price"] == Decimal("1200.00")
    assert state["lines"][0]["product"]["code"] == "LIC"
    assert state["lines"][0]["invoice"]["id"] == 3


def test_the_terminal_closes_a_locked_field_on_that_line_only(tmp_path: Path) -> None:
    import asyncio

    from test_rule_walks_terminal import _open, _terminal

    records, actions = _services(tmp_path, "memory", [LICENSED_PRICE])

    async def closed(identity: int) -> dict[str, bool]:
        app = _terminal(records, actions)
        async with app.run_test(size=(140, 40)) as pilot:
            screen = await _open(app, pilot, identity)
            pane = screen.collections["lines"]
            await pilot.pause()
            return {
                name: editor.disabled
                for name, editor in pane.editors.items()
                if name in {"unit_price", "description"}
            }

    assert asyncio.run(closed(3)) == {"unit_price": True, "description": False}
    assert asyncio.run(closed(6)) == {"unit_price": False, "description": False}
