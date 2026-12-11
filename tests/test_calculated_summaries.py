"""A calculated field a query can compute is summarized, and a report sorts by it.

Such a field -- one value from one row, or a count of rows the database
answers -- already sorted, filtered and paged like a stored column. It is now
added up too: a browse's footer and a query's summaries answer for it over
the whole filtered set, and a summary report may sort by it. Three things
are pinned because each was a way to be subtly wrong:

- the total is the total of the values a person reads, rounded to the scale
  the field declares, in both repositories -- and SQL Server, which refuses
  to aggregate an expression holding a subquery, is asked through a derived
  table;
- a summary is asked only by a reader who could sort by the field, and every
  renderer offers one only to that reader, because one refused summary
  refuses the whole page it rides on;
- what a query cannot compute (a count of the record's own lines) is refused
  where it is declared, not when the report runs.
"""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

import pytest

from test_associated_collections_absent import (
    ADAPTERS,
    BASE_URL,
    TOKEN,
    _http_client,
    clerk,
    runtime,
)
from test_calculated_field_queries import (
    MANIFEST,
    ORDER_BROWSE,
    VIEW,
    _context,
    _project,
    _seed,
)
from test_database_answered import CANCELLED_HIDDEN, COUNTED, CUSTOMER_READER, _compiled
from tide import CompilationFailed, compile_project
from tide.data import (
    FilterCondition,
    InMemoryRepository,
    QuerySpec,
    SQLAlchemyRepository,
    SortField,
    SummaryRequest,
)
from tide.runtime import AuthorizationError, Channel, Principal, RequestContext
from tide.services import RecordsService

# Every field `buyer_home` reads is one the packer may read; the customer
# it walks through is not. It is the field that tells the entity gate from
# the field gate -- `buyer` reads a surname the packer is refused anyway.
SUMMED_BROWSE = ORDER_BROWSE + "summaries:\n  amount: sum\n  buyer_home: count\n"


@pytest.fixture(params=ADAPTERS)
def records(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[RecordsService]:
    model = compile_project(_project(tmp_path))
    if request.param == "memory":
        repository: InMemoryRepository | SQLAlchemyRepository = InMemoryRepository()
    else:
        repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        repository.create_schema()
    _seed(repository)
    yield RecordsService(model, repository)
    if isinstance(repository, SQLAlchemyRepository):
        repository.dispose()


def _summaries(
    records: RecordsService,
    requests: tuple[SummaryRequest, ...],
    role: str = "operator",
    **query: Any,
) -> dict[tuple[str, str], Any]:
    page = records.query_page(
        "demo.Order",
        QuerySpec(sort=(SortField("id"),), limit=2, summaries=requests, **query),
        _context(role),
    )
    return {
        (request.field, request.function): value
        for request, value in page.summaries or ()
    }


# --- the totals ---------------------------------------------------------------


def test_a_calculated_field_is_summarized_over_the_whole_set(
    records: RecordsService,
) -> None:
    """Two rows a page, six orders: the totals answer for all six."""

    answered = _summaries(
        records,
        (
            SummaryRequest("amount", "sum"),
            SummaryRequest("amount", "count"),
            SummaryRequest("amount", "avg"),
            SummaryRequest("amount", "min"),
            SummaryRequest("amount", "max"),
            SummaryRequest("unit_share", "sum"),
            SummaryRequest("unit_share", "avg"),
            SummaryRequest("due", "min"),
            SummaryRequest("due", "max"),
            SummaryRequest("buyer", "count"),
            SummaryRequest("buyer", "min"),
            SummaryRequest("buyer", "max"),
        ),
    )

    assert answered == {
        # Order 4 has no quantity, so no amount: counted out, as SQL does.
        ("amount", "sum"): Decimal("3540.28"),
        ("amount", "count"): 5,
        ("amount", "avg"): Decimal("708.06"),
        ("amount", "min"): Decimal("0.30"),
        ("amount", "max"): Decimal("1500.00"),
        # The sum of the four-place values a person reads, not of the
        # unrounded quotients -- and the average at the field's own scale.
        ("unit_share", "sum"): Decimal("1186.6950"),
        ("unit_share", "avg"): Decimal("237.3390"),
        ("due", "min"): date(2026, 2, 9),
        ("due", "max"): date(2027, 1, 19),
        # Order 5's customer is archived and order 4 has none: the walk
        # reaches nobody for either, so four buyers are counted.
        ("buyer", "count"): 4,
        ("buyer", "min"): "Ana Zoric",
        ("buyer", "max"): "Ceca Markovic",
    }


def test_a_calculated_total_follows_the_filters_and_the_named_filter(
    records: RecordsService,
) -> None:
    large = _summaries(
        records,
        (SummaryRequest("amount", "sum"),),
        filters=(FilterCondition("band", "eq", "large"),),
    )
    northern = _summaries(
        records,
        (SummaryRequest("amount", "sum"), SummaryRequest("buyer", "count")),
        named_filter=(VIEW, "northern"),
    )

    assert large == {("amount", "sum"): Decimal("3500.00")}
    assert northern == {
        ("amount", "sum"): Decimal("40.28"),
        ("buyer", "count"): 2,
    }


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_what_the_database_counts_is_summarized_too(
    adapter: str, tmp_path: Path
) -> None:
    """A per-row count of rows the record does not hold, added up.

    This is the shape SQL Server refuses to aggregate directly -- a sum of
    a correlated subquery -- so it is the shape worth adding up on both
    repositories.
    """

    _repository, records = runtime(adapter, _compiled(tmp_path, *COUNTED))

    page = records.query_page(
        "crm.Customer",
        QuerySpec(
            limit=1,
            summaries=(
                SummaryRequest("invoice_count", "sum"),
                SummaryRequest("invoiced", "sum"),
                SummaryRequest("invoiced", "avg"),
                SummaryRequest("last_invoiced", "max"),
            ),
        ),
        clerk(),
    )

    assert dict(page.summaries or ()) == {
        SummaryRequest("invoice_count", "sum"): 9,
        SummaryRequest("invoiced", "sum"): Decimal("7802.50"),
        # 7802.50 / 4 is 1950.625: half to even, as every average is.
        SummaryRequest("invoiced", "avg"): Decimal("1950.62"),
        SummaryRequest("last_invoiced", "max"): date(2026, 7, 17),
    }


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_counted_total_counts_only_the_rows_its_reader_may_read(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(
        adapter, _compiled(tmp_path, *COUNTED, CANCELLED_HIDDEN)
    )

    page = records.query_page(
        "crm.Customer",
        QuerySpec(
            limit=1,
            summaries=(
                SummaryRequest("invoice_count", "sum"),
                SummaryRequest("invoiced", "sum"),
            ),
        ),
        clerk(),
    )

    # MORA's cancelled invoice is not this reader's to read, so it is in
    # neither MORA's count nor the total of the counts.
    assert dict(page.summaries or ()) == {
        SummaryRequest("invoice_count", "sum"): 8,
        SummaryRequest("invoiced", "sum"): Decimal("7562.50"),
    }


# --- who may ask --------------------------------------------------------------


def test_a_total_is_asked_only_by_a_reader_who_may_read_what_it_reaches(
    records: RecordsService,
) -> None:
    # The packer holds no permission on customers, so a buyer is not
    # something it may count; an amount reads only the order's own row.
    with pytest.raises(AuthorizationError):
        _summaries(records, (SummaryRequest("buyer", "count"),), "packer")
    # Every field it reads is the packer's to read; the customer is not.
    with pytest.raises(AuthorizationError):
        _summaries(records, (SummaryRequest("buyer_home", "count"),), "packer")
    assert _summaries(records, (SummaryRequest("amount", "sum"),), "packer") == {
        ("amount", "sum"): Decimal("3540.28")
    }
    # The clerk may read customers but not an order's profit.
    with pytest.raises(AuthorizationError):
        _summaries(records, (SummaryRequest("profit", "sum"),), "clerk")


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_reader_who_may_not_read_invoices_is_not_told_their_total(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(
        adapter, _compiled(tmp_path, *COUNTED, CUSTOMER_READER)
    )
    reader = RequestContext(
        Principal("user:reader", roles=frozenset({"customer_reader"})),
        channel=Channel.TUI,
    )

    # A count reads no invoice field, so only the entity decides; a sum
    # of totals is refused by the field it reads as well.
    for request in (
        SummaryRequest("invoice_count", "sum"),
        SummaryRequest("invoiced", "sum"),
    ):
        with pytest.raises(AuthorizationError):
            records.query_page(
                "crm.Customer", QuerySpec(summaries=(request,)), reader
            )


def test_a_field_a_query_cannot_compute_is_still_not_added_up(
    records: RecordsService,
) -> None:
    with pytest.raises(ValueError, match="line_count"):
        _summaries(records, (SummaryRequest("line_count", "sum"),))


# --- the declaration ----------------------------------------------------------


def test_a_browse_may_declare_a_total_of_a_calculated_column(tmp_path: Path) -> None:
    model = compile_project(
        _project(
            tmp_path,
            order_browse=ORDER_BROWSE
            + "summaries:\n  amount: sum\n  unit_share: avg\n  due: max\n  buyer: count\n",
        )
    )

    assert model.views[VIEW].data["summaries"] == {
        "amount": "sum",
        "unit_share": "avg",
        "due": "max",
        "buyer": "count",
    }


def test_a_column_no_query_can_compute_is_refused_a_total(tmp_path: Path) -> None:
    with pytest.raises(CompilationFailed) as caught:
        compile_project(
            _project(
                tmp_path,
                order_browse=ORDER_BROWSE + "summaries:\n  line_count: sum\n",
            )
        )

    (diagnostic,) = [
        diagnostic
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "TIDE284"
    ]
    # Says which field and why, in the words the filter refusal uses.
    assert "'line_count'" in diagnostic.message
    assert "a query cannot compute" in diagnostic.message
    assert "count(lines)" in diagnostic.message


# --- the doors ----------------------------------------------------------------


def _api_app(tmp_path: Path, role: str) -> Any:
    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app

    model = compile_project(_project(tmp_path, order_browse=SUMMED_BROWSE))
    repository = InMemoryRepository()
    _seed(repository)
    return build_fastapi_app(
        model,
        RecordsService(model, repository),
        DevelopmentTokenAuthenticator(
            TOKEN,
            Principal("api:test", roles=frozenset({role})),
        ),
    )


def test_rest_answers_a_calculated_total(tmp_path: Path) -> None:
    with _http_client(_api_app(tmp_path, "operator")) as client:
        response = client.post(
            "/api/v1/orders/_query",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={
                "limit": 1,
                "summaries": [
                    {"field": "amount", "function": "sum"},
                    {"field": "buyer", "function": "count"},
                ],
            },
        )

    assert response.status_code == 200, response.text
    assert response.json()["summaries"] == [
        {"field": "amount", "function": "sum", "value": "3540.28"},
        {"field": "buyer", "function": "count", "value": 4},
    ]


def test_the_manifest_offers_a_calculated_total_only_to_a_reader_who_may_ask(
    tmp_path: Path,
) -> None:
    def offered(role: str) -> list[dict[str, str]]:
        with _http_client(_api_app(tmp_path / role, role)) as client:
            manifest = client.get(
                "/api/v1/_tide/presentation",
                headers={"Authorization": f"Bearer {TOKEN}"},
            ).json()
        return list(manifest["views"][VIEW]["summaries"])

    assert offered("operator") == [
        {"field": "amount", "function": "sum"},
        {"field": "buyer_home", "function": "count"},
    ]
    # Offering the region count to the packer would refuse the packer's
    # whole page, not one number.
    assert offered("packer") == [{"field": "amount", "function": "sum"}]


def test_the_remote_twin_never_says_a_total_is_askable_when_the_server_would_refuse(
    tmp_path: Path,
) -> None:
    from tide.api.client import TideApiClient
    from tide.api.remote import RemoteRecordsService

    def askable(role: str) -> dict[str, bool]:
        app = _api_app(tmp_path / role, role)
        model = compile_project(_project(tmp_path / f"{role}-client", order_browse=SUMMED_BROWSE))
        with _http_client(app) as transport:
            client = TideApiClient(model, BASE_URL, TOKEN, http_client=transport)
            session = client.connect()
            context = RequestContext(
                Principal(session.principal, roles=frozenset(session.roles)),
                channel=Channel.TUI,
            )
            remote = RemoteRecordsService(model, client, session)
            return {
                name: remote.calculated_field_readable("demo.Order", name, context)
                for name in ("amount", "buyer", "buyer_home", "code")
            }

    assert askable("packer") == {
        "amount": True,
        "buyer": False,
        "buyer_home": False,
        "code": True,
    }
    # The operator may read regions too, but no region is exposed over
    # REST, so the session cannot say so: the twin answers no rather than
    # risk a refused page. An offer missed, never a refusal invited.
    assert askable("operator") == {
        "amount": True,
        "buyer": True,
        "buyer_home": False,
        "code": True,
    }


def _terminal(tmp_path: Path, role: str) -> Any:
    from tide.tui.app import TideApp

    model = compile_project(_project(tmp_path, order_browse=SUMMED_BROWSE))
    repository = InMemoryRepository()
    _seed(repository)
    return TideApp(
        model,
        RecordsService(model, repository),
        RequestContext(Principal(f"tui:{role}", roles=frozenset({role})), channel=Channel.TUI),
        page_size=3,
        source_label="test data",
    )


@pytest.mark.parametrize(
    ("role", "bar"),
    (
        # Formatted as the column is: the amount declares no money format.
        ("operator", "Amount Sum 3540.28  ·  Buyer Home Count 3"),
        # The packer's page still loads: the region count is not asked.
        ("packer", "Amount Sum 3540.28"),
    ),
)
def test_the_terminal_shows_a_calculated_total_to_whoever_may_ask(
    tmp_path: Path, role: str, bar: str
) -> None:
    from textual.widgets import DataTable, Static

    from textual_support import wait_until

    app = _terminal(tmp_path, role)

    async def shown() -> str:
        async with app.run_test(size=(140, 30)) as pilot:
            summary = app.query_one("#browse-summary", Static)
            await wait_until(
                pilot,
                lambda: app.query_one("#records", DataTable).row_count > 0
                and bool(str(summary.content)),
                description="the first batch and its totals",
            )
            return str(summary.content)

    assert asyncio.run(shown()) == bar


def test_a_summary_reaches_sql_server_through_a_derived_table(tmp_path: Path) -> None:
    """SQL Server refuses SUM((SELECT ...)) outright (error 130).

    A total of a walked or counted value is taken over a derived table of
    the values instead, which every dialect answers.
    """

    from sqlalchemy.dialects import mssql

    model = compile_project(_project(tmp_path))
    repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
    try:
        records = RecordsService(model, repository)
        plan = records._relationship_plan("demo.Order", _context(), operations=("list",))
        statement = str(
            repository._aggregate_statement(
                "demo.Order",
                (
                    SummaryRequest("buyer", "count"),
                    SummaryRequest("amount", "sum"),
                    SummaryRequest("amount", "count"),
                ),
                relationships=plan,
            ).compile(dialect=mssql.dialect())
        ).upper()
    finally:
        repository.dispose()

    assert "FROM (SELECT" in statement
    assert "SUM((SELECT" not in statement and "COUNT((SELECT" not in statement
    assert "COUNT(TIDE_SUMMARY." in statement and "SUM(TIDE_SUMMARY." in statement


# --- the report ---------------------------------------------------------------


def _report_project(tmp_path: Path, body: str) -> Path:
    project = _project(tmp_path)
    (project / "tide.yaml").write_text(
        MANIFEST + "reports: {paths: [reports]}\n", encoding="utf-8"
    )
    (project / "reports").mkdir()
    (project / "reports" / "orders.yaml").write_text(
        "report: demo.orders\n"
        "title: Orders\n"
        "entity: demo.Order\n"
        "kind: summary\n"
        "unrestricted: true\n"
        "aggregates: [{name: orders, function: count}]\n" + body,
        encoding="utf-8",
    )
    return project


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_summary_report_sorts_by_a_calculated_field(
    adapter: str, tmp_path: Path
) -> None:
    from tide.reporting.service import ReportService

    model = compile_project(
        _report_project(
            tmp_path, "columns: [code, amount]\nquery: {sort: [-amount, code]}\n"
        )
    )
    if adapter == "memory":
        repository: InMemoryRepository | SQLAlchemyRepository = InMemoryRepository()
    else:
        repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        repository.create_schema()
    _seed(repository)
    try:
        document = ReportService(model, RecordsService(model, repository)).build(
            "demo.orders", {}, _context()
        )
    finally:
        if isinstance(repository, SQLAlchemyRepository):
            repository.dispose()

    # Largest first, ties by code, and the order with no amount where a
    # descending list puts an empty value: first.
    assert [row[0].text for row in document.detail.rows] == [
        "A-4",
        "A-2",
        "A-3",
        "A-5",
        "A-1",
        "A-6",
    ]


@pytest.mark.parametrize(
    "body",
    (
        "query: {sort: [line_count]}\n",
        'query: {criteria: "line_count > 0"}\n',
        # A listing arrives sorted by its groups, so a group is a sort too.
        "columns: [code]\ngroup_by: [{field: line_count}]\n",
    ),
)
def test_a_report_asking_a_query_for_what_it_cannot_compute_is_refused(
    tmp_path: Path, body: str
) -> None:
    with pytest.raises(CompilationFailed) as caught:
        compile_project(_report_project(tmp_path, body))

    refusals = [
        diagnostic.message
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "TIDE257"
    ]
    assert len(refusals) == 1, caught.value.diagnostics
    assert "'line_count'" in refusals[0] and "count(lines)" in refusals[0]


def test_a_grouped_total_of_such_a_field_still_compiles_and_runs(tmp_path: Path) -> None:
    """Without columns the rows are grouped in hand and nothing is sorted."""

    from tide.reporting.service import ReportService

    model = compile_project(
        _report_project(tmp_path, "group_by: [{field: line_count}]\n")
    )
    repository = InMemoryRepository()
    _seed(repository)
    document = ReportService(model, RecordsService(model, repository)).build(
        "demo.orders", {}, _context()
    )

    assert [(row[0].text, row[1].text) for row in document.detail.rows] == [
        ("0", "4"),
        ("1", "1"),
        ("2", "1"),
    ]


@pytest.mark.parametrize(
    ("role", "refused"),
    (
        ("operator", set()),
        # The surname and the profit are withheld field by field...
        ("clerk", {"label", "buyer", "profit"}),
        # ...and the customer entity as a whole, walked to by three; the
        # packer holds no permission on the profit either.
        ("packer", {"label", "buyer", "buyer_home", "profit"}),
    ),
)
def test_the_terminal_offers_a_sort_only_where_the_server_would_answer(
    tmp_path: Path, role: str, refused: set[str]
) -> None:
    from textual.widgets import DataTable

    from textual_support import wait_until

    app = _terminal(tmp_path, role)

    async def offered() -> tuple[str, ...]:
        async with app.run_test(size=(140, 30)) as pilot:
            await wait_until(
                pilot,
                lambda: app.query_one("#records", DataTable).row_count > 0,
                description="the first batch",
            )
            return tuple(app.sort_fields)

    sorts = asyncio.run(offered())

    columns = ORDER_BROWSE.split("columns: [", 1)[1].split("]", 1)[0]
    shown = [name.strip() for name in columns.replace("\n", " ").split(",")]
    assert list(sorts) == [
        name for name in shown if name != "line_count" and name not in refused
    ]
    # Every offer is one the server answers for this reader.
    for name in sorts:
        app.records.query_page(
            "demo.Order", QuerySpec(sort=(SortField(name),), limit=1), _context(role)
        )
