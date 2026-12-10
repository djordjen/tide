"""The terminal judges a record the way REST does: with the rows its rules walk to.

The list paints rows, the form decides which fields it offers to edit and
which actions it offers, all on the terminal's side of the wire -- over the
records service in-process, over the remote twin when connected to a
server. Each now asks the service it holds for the record's state values,
the record with the rows its conditions walk to, read as this principal
reads them; before, a rule walking `customer.code` painted nothing, locked
the field and hid the action on every record. The form also reads the
virtual calculated fields a read works out, which a session never held.

Invoice 2 is Mora Trade's (`MORA`) and invoice 3 Lovćen Studio's (`LOV`);
invoices 2, 5 and 8 are Mora's.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from test_associated_collections_absent import BASE_URL, TOKEN, _http_client
from test_rule_walks import (
    _MORA_PAINTED,
    INVOICE,
    LOV_INVOICE,
    MORA,
    MORA_INVOICE,
    _app,
    _services,
)
from textual.widgets import Button, DataTable
from textual_support import wait_until

from tide.api.client import TideApiClient
from tide.api.remote import RemoteRecordsService
from tide.appearance import record_appearance
from tide.runtime import Channel, Principal, RequestContext
from tide.security import PROTECTED
from tide.services import ActionService, RecordsService
from tide.tui import TideApp
from tide.tui.form import RecordEditScreen, _record_action_button_id


def _terminal(records: RecordsService, actions: ActionService) -> TideApp:
    return TideApp(
        records.model,
        records,
        RequestContext(
            Principal("user:clerk", roles=frozenset({"sales_clerk"})),
            channel=Channel.TUI,
        ),
        actions=actions,
        view_name="sales.Invoice.browse",
    )


def _style_of(cell: Any) -> str | None:
    spans = getattr(cell, "spans", ())
    return str(spans[0].style) if spans else None


async def _open(app: TideApp, pilot: Any, identity: int) -> RecordEditScreen:
    await wait_until(
        pilot, lambda: bool(app.screen.query("#records")), description="the list"
    )
    app.open_record(identity)
    await wait_until(
        pilot,
        lambda: isinstance(app.screen, RecordEditScreen)
        and bool(app.screen.query("#save-form")),
        description=f"invoice {identity}'s form",
    )
    screen = app.screen
    assert isinstance(screen, RecordEditScreen)
    return screen


def test_the_terminal_list_paints_the_rows_whose_customer_it_walks_to(
    tmp_path: Path,
) -> None:
    records, actions = _services(tmp_path, "memory", [_MORA_PAINTED])
    app = _terminal(records, actions)

    async def drive() -> set[str]:
        async with app.run_test(size=(140, 40)) as pilot:
            await wait_until(
                pilot,
                lambda: bool(app.screen.query("#records"))
                and app.query_one("#records", DataTable).row_count == 9,
                description="nine invoices",
            )
            table = app.query_one("#records", DataTable)
            return {
                str(key.value)
                for key in table.rows
                if _style_of(table.get_row(key)[0]) == "red"
            }

    assert asyncio.run(drive()) == {"2", "5", "8"}


def test_the_terminal_form_locks_a_field_by_the_customer_it_walks_to(
    tmp_path: Path,
) -> None:
    records, actions = _services(
        tmp_path,
        "memory",
        [
            (
                INVOICE,
                "  currency:\n",
                "  currency:\n    immutable_when: \"customer.code == 'MORA'\"\n",
            )
        ],
    )

    async def offered(identity: int) -> set[str]:
        app = _terminal(records, actions)
        async with app.run_test(size=(140, 40)) as pilot:
            screen = await _open(app, pilot, identity)
            return set(screen._editors)

    mora = asyncio.run(offered(MORA_INVOICE))
    lov = asyncio.run(offered(LOV_INVOICE))

    assert "currency" not in mora
    assert "invoice_date" in mora
    assert "currency" in lov


def test_the_terminal_form_offers_an_action_by_the_customer_it_walks_to(
    tmp_path: Path,
) -> None:
    records, actions = _services(
        tmp_path,
        "memory",
        [
            (
                INVOICE,
                '    enabled_when: "count(lines) > 0"\n',
                "    enabled_when: \"count(lines) > 0 and customer.code != 'MORA'\"\n",
            )
        ],
    )

    async def post_enabled(identity: int) -> bool:
        app = _terminal(records, actions)
        async with app.run_test(size=(140, 40)) as pilot:
            screen = await _open(app, pilot, identity)
            button = screen.query_one(f"#{_record_action_button_id('post')}", Button)
            return bool(button.display) and not button.disabled

    assert asyncio.run(post_enabled(MORA_INVOICE)) is False
    assert asyncio.run(post_enabled(LOV_INVOICE)) is True


def test_the_terminal_form_reads_a_calculated_field_its_lock_reads(
    tmp_path: Path,
) -> None:
    """A session holds what is stored; a virtual field is worked out on read.

    The form judged its locks over the session alone, so a lock reading a
    virtual calculated field read nothing there and offered an edit the
    commit then refused.
    """

    records, actions = _services(
        tmp_path,
        "memory",
        [
            (
                INVOICE,
                "  lines:\n",
                "  customer_code:\n"
                "    type: string\n"
                "    computed:\n"
                '      expression: "customer.code"\n'
                "      materialization: virtual\n"
                "\n"
                "  lines:\n",
            ),
            (
                INVOICE,
                "  currency:\n",
                "  currency:\n    immutable_when: \"customer_code == 'MORA'\"\n",
            ),
        ],
    )

    async def offered(identity: int) -> set[str]:
        app = _terminal(records, actions)
        async with app.run_test(size=(140, 40)) as pilot:
            screen = await _open(app, pilot, identity)
            return set(screen._editors)

    assert "currency" not in asyncio.run(offered(MORA_INVOICE))
    assert "currency" in asyncio.run(offered(LOV_INVOICE))


def _remote_state(
    records: RecordsService, actions: ActionService, role: str
) -> dict[str, Any]:
    app = _app(records, actions, role)
    model = records.model
    with _http_client(app) as transport:
        client = TideApiClient(model, BASE_URL, TOKEN, http_client=transport)
        session = client.connect()
        context = RequestContext(
            Principal(session.principal, roles=frozenset(session.roles)),
            channel=Channel.TUI,
        )
        remote = RemoteRecordsService(model, client, session)
        record = remote.get("sales.Invoice", MORA_INVOICE, context)
        (state,) = remote.state_values("sales.Invoice", (record,), context)
    return state


def test_the_remote_twin_walks_as_the_server_lets_its_reader(
    tmp_path: Path,
) -> None:
    records, actions = _services(tmp_path, "memory", [_MORA_PAINTED])
    rules = records.model.entity("sales.Invoice").metadata["appearance"]

    clerk_state = _remote_state(records, actions, "sales_clerk")
    viewer_state = _remote_state(records, actions, "summary_viewer")

    assert clerk_state["customer"]["code"] == "MORA"
    assert clerk_state["customer"]["id"] == MORA
    assert record_appearance(rules, clerk_state).record == "danger"
    # The summary viewer may not list customers: the walk is withheld whole,
    # and a rule over it cannot be evaluated for them.
    assert viewer_state["customer"] is PROTECTED
    assert record_appearance(rules, viewer_state).record is None


def test_the_remote_twin_receives_a_withheld_field_withheld(
    tmp_path: Path,
) -> None:
    records, actions = _services(
        tmp_path,
        "memory",
        [
            (
                INVOICE,
                "appearance:\n",
                "appearance:\n"
                "  - name: not_lov\n"
                "    when: \"customer.code != 'LOV'\"\n"
                "    emphasis: danger\n",
            ),
            (
                "security/policies.yaml",
                "field_policies:\n",
                "field_policies:\n"
                "  - entity: crm.Customer\n"
                "    field: code\n"
                "    read: crm.customer.audit\n"
                "\n",
            ),
        ],
    )
    rules = records.model.entity("sales.Invoice").metadata["appearance"]

    clerk_state = _remote_state(records, actions, "sales_clerk")
    auditor_state = _remote_state(records, actions, "auditor")

    assert clerk_state["customer"]["code"] is PROTECTED
    assert record_appearance(rules, clerk_state).record is None
    assert record_appearance(rules, auditor_state).record == "danger"


def test_a_related_list_paints_the_rows_whose_customer_it_walks_to(
    tmp_path: Path,
) -> None:
    """Mora's own form lists Mora's invoices: every row is Mora's, and red."""

    records, actions = _services(tmp_path, "memory", [_MORA_PAINTED])
    app = TideApp(
        records.model,
        records,
        RequestContext(
            Principal("user:clerk", roles=frozenset({"sales_clerk"})),
            channel=Channel.TUI,
        ),
        actions=actions,
        view_name="crm.Customer.browse",
    )

    async def drive() -> list[str | None]:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app.open_record(MORA)
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, RecordEditScreen)
                and bool(app.screen.query("#related-records-invoices"))
                and app.screen.query_one("#related-records-invoices", DataTable).row_count
                == 3,
                description="Mora's three invoices",
            )
            table = app.screen.query_one("#related-records-invoices", DataTable)
            return [_style_of(table.get_row_at(row)[0]) for row in range(3)]

    assert asyncio.run(drive()) == ["red", "red", "red"]
