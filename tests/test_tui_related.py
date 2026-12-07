"""The terminal's related list: an associated collection on a record screen.

A customer's invoices are not part of the customer. The record screen lists
them in a pane of their own -- the invoice browse's columns less the one
naming the customer -- read through the invoice query with the related edge
a page at a time, and never part of what the screen saves.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.pilot import Pilot
from textual.widgets import DataTable, Static

from invoicing_variants import INVOICING, rewritten_project
from textual_support import wait_until
from tide import compile_project
from tide.data import InMemoryRepository, QuerySpec
from tide.runtime import Channel, Principal, RequestContext
from tide.services import ActionService, RecordsService
from tide.tui import TideApp, configure_application_runtime, seed_demo_data
from tide.tui.form import RecordEditScreen

ADRIA = 1
TABLE = "#related-records-invoices"
STATUS = "#related-status-invoices"
POLICIES = "security/policies.yaml"


def _app(
    project: Path = INVOICING,
    *,
    role: str = "sales_clerk",
) -> tuple[TideApp, list[QuerySpec]]:
    model = compile_project(project)
    repository = InMemoryRepository()
    seed_demo_data(model, repository)
    records = RecordsService(model, repository)
    actions = ActionService(model, records)
    configure_application_runtime(model, records, actions)
    asked: list[QuerySpec] = []
    query_page = records.query_page

    def recording(entity: str, query: QuerySpec, context: RequestContext) -> Any:
        if query.related is not None:
            asked.append(query)
        return query_page(entity, query, context)

    records.query_page = recording  # type: ignore[method-assign]
    app = TideApp(
        model,
        records,
        RequestContext(
            principal=Principal("demo:user", roles=frozenset({role})),
            channel=Channel.TUI,
        ),
        actions=actions,
        view_name="crm.Customer.browse",
    )
    return app, asked


async def _open(pilot: Pilot[object], app: TideApp, identity: int) -> RecordEditScreen:
    await pilot.pause()
    app.open_record(identity)
    await wait_until(
        pilot,
        lambda: isinstance(app.screen, RecordEditScreen),
        description="the customer's record screen",
    )
    screen = app.screen
    assert isinstance(screen, RecordEditScreen)
    return screen


def _cells(table: DataTable[Any], row: int) -> list[str]:
    return [
        cell.plain if isinstance(cell, Text) else str(cell)
        for cell in table.get_row_at(row)
    ]


def _status(screen: RecordEditScreen) -> str:
    return str(screen.query_one(STATUS, Static).render())


def test_a_customer_lists_its_own_invoices_through_the_edge() -> None:
    app, asked = _app()

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            screen = await _open(pilot, app, ADRIA)
            table = screen.query_one(TABLE, DataTable)
            await wait_until(
                pilot, lambda: table.row_count == 3, description="three invoices"
            )
            # The invoice browse's columns, less the customer the list is
            # already inside.
            assert [str(column.label.plain) for column in table.ordered_columns] == [
                "Number",
                "Invoice Date",
                "Due Date",
                "Status",
                "Total",
            ]
            assert [_cells(table, row)[0] for row in range(3)] == [
                "INV-2026-0001",
                "INV-2026-0004",
                "INV-2026-0007",
            ]
            assert "3 records loaded" in _status(screen)
            assert "All available records loaded" in _status(screen)

    asyncio.run(scenario())

    # One page, asked by edge -- never read off the customer.
    assert len(asked) == 1
    assert asked[0].related == ("crm.Customer", "invoices", ADRIA)
    assert asked[0].limit == 25


def test_the_list_pages_on_the_server_as_the_cursor_reaches_the_end(
    tmp_path: Path,
) -> None:
    project = rewritten_project(
        tmp_path,
        (
            (
                "views/sales/invoice-browse.yaml",
                "settings:\n  default: true\n",
                "settings:\n  default: true\n  page_size: 2\n",
            ),
        ),
    )
    app, asked = _app(project)

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            screen = await _open(pilot, app, ADRIA)
            table = screen.query_one(TABLE, DataTable)
            await wait_until(
                pilot, lambda: table.row_count == 2, description="the first page"
            )
            assert "Scroll for more" in _status(screen)

            # PageDown lands on the last loaded row, which asks for more.
            table.focus()
            await pilot.press("pagedown")
            await wait_until(
                pilot, lambda: table.row_count == 3, description="the second page"
            )
            assert _cells(table, 2)[0] == "INV-2026-0007"
            assert "All available records loaded" in _status(screen)

            # Reaching the last row once everything has arrived asks nothing.
            await pilot.press("down")
            await wait_until(
                pilot, lambda: table.cursor_row == 2, description="the last row"
            )
            for _ in range(3):
                await pilot.pause()

    asyncio.run(scenario())

    assert [query.cursor is None for query in asked] == [True, False]
    assert all(query.limit == 2 for query in asked)
    assert all(query.related == ("crm.Customer", "invoices", ADRIA) for query in asked)


def test_an_owner_with_no_invoices_says_so() -> None:
    app, _asked = _app()

    app.records.repository.seed(
        "crm.Customer",
        ({"id": 4, "code": "EMPTY", "name": "Nobody Yet", "email": None, "active": True},),
    )

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            screen = await _open(pilot, app, 4)
            table = screen.query_one(TABLE, DataTable)
            await wait_until(
                pilot,
                lambda: "No Invoices" in _status(screen),
                description="the empty list's words",
            )
            assert table.row_count == 0

    asyncio.run(scenario())


def test_a_create_screen_has_no_related_list() -> None:
    app, asked = _app()

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            app.action_create_record()
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, RecordEditScreen),
                description="the create screen",
            )
            screen = app.screen
            assert isinstance(screen, RecordEditScreen)
            assert screen.session.is_new
            # No owner yet, so nothing to list -- and nothing asked.
            assert len(screen.query(TABLE)) == 0

    asyncio.run(scenario())
    assert asked == []


def test_saving_the_customer_never_touches_its_invoices() -> None:
    app, _asked = _app()

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            screen = await _open(pilot, app, ADRIA)
            table = screen.query_one(TABLE, DataTable)
            await wait_until(
                pilot, lambda: table.row_count == 3, description="three invoices"
            )
            assert "invoices" not in screen.session.values
            screen.session.set("name", "Adria Group")
            assert screen.session.changed_fields == frozenset({"name"})

    asyncio.run(scenario())


def test_the_list_leaves_out_a_column_this_reader_may_not_read(
    tmp_path: Path,
) -> None:
    project = rewritten_project(
        tmp_path,
        (
            (
                POLICIES,
                "field_policies:\n",
                "field_policies:\n"
                "  - entity: sales.Invoice\n"
                "    field: total\n"
                "    read: sales.invoice.audit\n"
                "\n",
            ),
        ),
    )
    app, _asked = _app(project)

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            screen = await _open(pilot, app, ADRIA)
            table = screen.query_one(TABLE, DataTable)
            await wait_until(
                pilot, lambda: table.row_count == 3, description="three invoices"
            )
            assert [str(column.label.plain) for column in table.ordered_columns] == [
                "Number",
                "Invoice Date",
                "Due Date",
                "Status",
            ]

    asyncio.run(scenario())


FOLDERS: dict[str, str] = {
    "tide.yaml": (
        'schema_version: "0.1"\n'
        "application: {name: Folders, version: 0.1.0}\n"
        "database: {mode: managed}\n"
        "model: {paths: [models]}\n"
        "views: {paths: [views]}\n"
        "security: {paths: [security]}\n"
    ),
    "security/policies.yaml": (
        "permissions:\n- docs.all\nroles:\n  operator:\n    grants: [docs.all]\n"
    ),
    "models/folder.yaml": (
        "entity: docs.Folder\n"
        "display: name\n"
        "expose: {tui: true}\n"
        "permissions: {list: docs.all, read: docs.all, update: docs.all}\n"
        "fields:\n"
        "  id: {type: integer, primary_key: true}\n"
        "  name: {type: string, length: 40}\n"
        "  documents: {type: collection, target: docs.Document, inverse: folder}\n"
    ),
    "models/person.yaml": (
        "entity: docs.Person\n"
        "display: name\n"
        "expose: {tui: true}\n"
        "permissions: {list: docs.all, read: docs.all}\n"
        "fields:\n"
        "  id: {type: integer, primary_key: true}\n"
        "  name: {type: string, length: 40}\n"
    ),
    "models/document.yaml": (
        "entity: docs.Document\n"
        "display: title\n"
        "expose: {tui: true}\n"
        "permissions: {list: docs.all, read: docs.all, update: docs.all}\n"
        "fields:\n"
        "  id: {type: integer, primary_key: true}\n"
        "  title: {type: string, length: 80}\n"
        "  folder: {type: reference, target: docs.Folder}\n"
        "  owner: {type: reference, target: docs.Person}\n"
        "  file_name: {type: string, length: 100}\n"
        "  file_type: {type: string, length: 30}\n"
        "  download_name:\n"
        "    type: string\n"
        '    computed: {expression: "concat(title, file_type)"}\n'
        "  scan:\n"
        "    type: file\n"
        "    remote: {key: [file_name, file_type], filename: download_name}\n"
    ),
    "views/folder-browse.yaml": (
        "view: docs.Folder.browse\nentity: docs.Folder\nkind: browse\ncolumns: [name]\n"
    ),
    "views/folder-edit.yaml": (
        "view: docs.Folder.edit\nentity: docs.Folder\nkind: form\n"
        "layout:\n- group: Folder\n  rows:\n  - [name]\n"
        "- collection: documents\n  view: docs.Document.browse\n"
    ),
    "views/document-browse.yaml": (
        "view: docs.Document.browse\nentity: docs.Document\nkind: browse\n"
        "columns: [title, owner, scan, folder]\n"
    ),
}


def test_a_related_row_is_drawn_the_way_its_browse_draws_it(tmp_path: Path) -> None:
    """A file reads as its name and a reference as what it points at.

    The list is the browse's list, so a cell says what the browse's cell
    says: the document's own file name, not that something is attached, and
    the owner's name from the page without a read of the owner.
    """

    project = tmp_path / "folders"
    for relative, text in FOLDERS.items():
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    model = compile_project(project)
    repository = InMemoryRepository()
    repository.seed("docs.Folder", ({"id": 1, "name": "Travel"},))
    repository.seed("docs.Person", ({"id": 1, "name": "Ana"},))
    repository.seed(
        "docs.Document",
        (
            {
                "id": 1,
                "title": "Passport",
                "folder": 1,
                "owner": 1,
                "file_name": "2f9c41e1",
                "file_type": ".pdf",
            },
            {
                "id": 2,
                "title": "Visa",
                "folder": 1,
                "owner": None,
                "file_name": "",
                "file_type": "",
            },
        ),
    )
    records = RecordsService(model, repository)
    read: list[str] = []
    get = records.get

    def recording(entity: str, identity: Any, context: RequestContext) -> Any:
        read.append(entity)
        return get(entity, identity, context)

    records.get = recording  # type: ignore[method-assign]
    app = TideApp(
        model,
        records,
        RequestContext(
            principal=Principal("demo:user", roles=frozenset({"operator"})),
            channel=Channel.TUI,
        ),
        view_name="docs.Folder.browse",
    )

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            screen = await _open(pilot, app, 1)
            table = screen.query_one("#related-records-documents", DataTable)
            await wait_until(
                pilot, lambda: table.row_count == 2, description="two documents"
            )
            assert _cells(table, 0) == ["Passport", "Ana", "Passport.pdf"]
            assert _cells(table, 1) == ["Visa", "", ""]

    asyncio.run(scenario())
    assert "docs.Person" not in read


def test_a_related_row_wears_its_appearance_like_a_browse_row() -> None:
    app, _asked = _app()

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            screen = await _open(pilot, app, 2)
            table = screen.query_one(TABLE, DataTable)
            await wait_until(
                pilot, lambda: table.row_count == 3, description="three invoices"
            )
            numbers = [_cells(table, row)[0] for row in range(3)]
            cancelled = table.get_row_at(numbers.index("INV-2026-0005"))
            draft = table.get_row_at(numbers.index("INV-2026-0002"))
            # The cancelled invoice is muted in every cell, as in the browse;
            # a draft with a total says nothing.
            assert all(
                isinstance(cell, Text)
                and [str(span.style) for span in cell.spans] == ["dim"]
                for cell in cancelled
            )
            assert not any(isinstance(cell, Text) and cell.spans for cell in draft)

    asyncio.run(scenario())


def test_no_related_list_for_a_reader_who_may_not_list_the_rows(
    tmp_path: Path,
) -> None:
    # The clerk may read customers but not invoices: the edge would refuse
    # the list, so the screen offers none and asks nothing.
    project = rewritten_project(
        tmp_path,
        (
            (
                POLICIES,
                "      - catalog.product.delete\n      - sales.invoice.read\n",
                "      - catalog.product.delete\n",
            ),
        ),
    )
    app, asked = _app(project)

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            screen = await _open(pilot, app, ADRIA)
            await pilot.pause()
            assert len(screen.query(TABLE)) == 0

    asyncio.run(scenario())
    assert asked == []


def test_no_related_list_where_the_rows_could_not_be_read(tmp_path: Path) -> None:
    # The collection field withheld from the clerk: the list it would show
    # is the edge the service refuses, so the screen offers none.
    project = rewritten_project(
        tmp_path,
        (
            (
                POLICIES,
                "field_policies:\n",
                "field_policies:\n"
                "  - entity: crm.Customer\n"
                "    field: invoices\n"
                "    read: sales.invoice.audit\n"
                "\n",
            ),
        ),
    )
    app, asked = _app(project)

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            screen = await _open(pilot, app, ADRIA)
            await pilot.pause()
            assert len(screen.query(TABLE)) == 0

    asyncio.run(scenario())
    assert asked == []
