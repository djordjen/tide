"""A view's named filter is an expression, applied where the rows are read.

A browse view declares ``filters: {name: {label, criteria}}`` and the
criteria is the whole expression language -- ``or``, a path through a
reference, a function, an aggregate over a collection. What travels is the
filter's *name* beside the view that declares it; the service resolves the
name to its declared criteria and hands them to the repository the way a
lookup filter's are handed. Nothing a client sends is ever an expression.

Every layer sits in this one suite because the feature is one declaration
reaching all of them, and the way it used to break was a layer quietly
dropping any criteria that was not a list of ``field op literal``.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

import pytest

from tide import CompilationFailed, compile_project
from tide.data import (
    FilterCondition,
    InMemoryRepository,
    QuerySpec,
    SQLAlchemyRepository,
    SortField,
    SummaryRequest,
)
from tide.data.sql_expressions import QueryTranslationError
from tide.runtime import (
    AuthorizationError,
    Channel,
    InvalidQueryCursor,
    Principal,
    RequestContext,
)
from tide.runtime.errors import QueryFieldError
from tide.services import RecordsService

VIEW = "demo.Order.browse"

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: NamedFilters, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "views: {paths: [views]}\n"
    "security: {paths: [security]}\n"
)

# ``margin`` and a customer's ``region`` are readable only with demo.detail,
# which the clerk is not granted. A named filter is a question the *person*
# chooses to ask, so one that reads either is not theirs to ask.
POLICIES = (
    "permissions:\n"
    "- demo.all\n"
    "- demo.detail\n"
    "- demo.customers\n"
    "- tide.records.export\n"
    "roles:\n"
    "  operator:\n"
    "    grants:\n"
    "    - demo.all\n"
    "    - demo.customers\n"
    "    - demo.detail\n"
    "    - tide.records.export\n"
    "  clerk:\n"
    "    grants:\n"
    "    - demo.all\n"
    "    - demo.customers\n"
    "    - tide.records.export\n"
    "  packer:\n"
    "    grants:\n"
    "    - demo.all\n"
    "field_policies:\n"
    "- entity: demo.Order\n"
    "  field: margin\n"
    "  read: demo.detail\n"
    "- entity: demo.Customer\n"
    "  field: region\n"
    "  read: demo.detail\n"
    # An archived customer is not there to be read -- by a person or by a
    # filter that walks to it.
    "row_policies:\n"
    "- id: live_customers\n"
    "  entity: demo.Customer\n"
    "  operations: [list, read]\n"
    "  criteria: 'archived == false'\n"
)

PERMISSIONS = (
    "permissions: {list: demo.all, read: demo.all, create: demo.all,"
    " update: demo.all}\n"
)

CUSTOMER = (
    "entity: demo.Customer\n"
    "display: name\n"
    "expose:\n"
    "  rest:\n"
    "    path: customers\n"
    "    operations: [list, get]\n"
    # Its own permission, so a role can be allowed orders and not customers.
    "permissions: {list: demo.customers, read: demo.customers,"
    " create: demo.customers, update: demo.customers}\n"
    "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  name: {type: string, length: 60, required: true}\n"
    "  region: {type: string, length: 20}\n"
    "  vip: {type: boolean, default: false}\n"
    "  archived: {type: boolean, default: false}\n"
)

ORDER = (
    "entity: demo.Order\n"
    "display: code\n"
    "expose:\n"
    "  tui: true\n"
    "  rest:\n"
    "    path: orders\n"
    "    operations: [list, get]\n"
    + PERMISSIONS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  code: {type: string, length: 40, required: true}\n"
    "  status: {type: string, length: 20}\n"
    "  total: {type: decimal, precision: 12, scale: 2}\n"
    "  margin: {type: decimal, precision: 12, scale: 2}\n"
    "  placed: {type: date}\n"
    "  customer:\n"
    "    type: reference\n"
    "    target: demo.Customer\n"
    "    storage: customer_id\n"
    "  lines:\n"
    "    type: collection\n"
    "    target: demo.Line\n"
    "    inverse: order\n"
    "    cascade: [create, update]\n"
    "    orphan_delete: true\n"
)

LINE = (
    "entity: demo.Line\n"
    + PERMISSIONS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  quantity: {type: integer}\n"
    "  order:\n"
    "    type: reference\n"
    "    target: demo.Order\n"
    "    storage: order_id\n"
    "    inverse: lines\n"
    "    required: true\n"
    "    on_delete: cascade\n"
)

ORDER_BROWSE = (
    "view: demo.Order.browse\n"
    "entity: demo.Order\n"
    "kind: browse\n"
    "columns: [code, status, total, placed, customer]\n"
    "filters:\n"
    "  drafts:\n"
    "    label: Draft orders\n"
    "    criteria: \"status == 'draft'\"\n"
    "  attention:\n"
    "    label: Needs attention\n"
    "    criteria: \"status == 'draft' or total >= 1000\"\n"
    "  acme:\n"
    "    label: ACME, a hundred and up\n"
    "    criteria: \"customer.name == 'ACME' and total >= 100\"\n"
    "  december:\n"
    "    label: Placed in a December\n"
    "    criteria: 'placed != null and month(placed) == 12'\n"
    "  unlined:\n"
    "    label: Without lines\n"
    "    criteria: 'count(lines) == 0'\n"
    "  thin:\n"
    "    label: Thin margin\n"
    "    criteria: 'margin != null and margin < 10'\n"
    "  northern:\n"
    "    label: Northern customers\n"
    "    criteria: \"customer.region == 'north'\"\n"
)

ORDER_EDIT = (
    "view: demo.Order.edit\n"
    "entity: demo.Order\n"
    "kind: form\n"
    "layout:\n"
    "- group: Order\n"
    "  rows:\n"
    "  - - code\n"
    "    - status\n"
)

CUSTOMER_BROWSE = (
    "view: demo.Customer.browse\n"
    "entity: demo.Customer\n"
    "kind: browse\n"
    "columns: [name]\n"
    "filters:\n"
    "  vips:\n"
    "    label: VIPs\n"
    "    criteria: 'vip == true'\n"
)

CUSTOMERS = [
    {"id": 1, "name": "ACME", "region": "north", "vip": True, "archived": False},
    {"id": 2, "name": "Borealis", "region": "north", "vip": False, "archived": False},
    {"id": 3, "name": "Zed", "region": "south", "vip": False, "archived": False},
    # Named and placed exactly like a customer two filters look for, and
    # archived: the row policy hides it, so a filter that walks to it must
    # find nobody there.
    {"id": 4, "name": "ACME", "region": "north", "vip": False, "archived": True},
]

ORDERS: list[dict[str, Any]] = [
    {
        "id": 1,
        "code": "A-1",
        "status": "draft",
        "total": Decimal("50.00"),
        "margin": Decimal("5.00"),
        "placed": date(2026, 12, 1),
        "customer": 1,
        "lines": [{"id": 1, "quantity": 2, "order": 1}],
    },
    {
        "id": 2,
        "code": "A-2",
        "status": "posted",
        "total": Decimal("1500.00"),
        "margin": Decimal("20.00"),
        "placed": date(2026, 11, 15),
        "customer": 1,
        "lines": [],
    },
    {
        "id": 3,
        "code": "A-3",
        "status": "draft",
        "total": Decimal("2000.00"),
        "margin": Decimal("8.00"),
        "placed": date(2026, 12, 20),
        "customer": 3,
        "lines": [
            {"id": 2, "quantity": 9, "order": 3},
            {"id": 3, "quantity": 1, "order": 3},
        ],
    },
    {
        "id": 4,
        "code": "A-4",
        "status": "posted",
        "total": Decimal("100.00"),
        "margin": Decimal("30.00"),
        "placed": date(2025, 12, 31),
        "customer": 2,
        "lines": [],
    },
    {
        "id": 5,
        "code": "A-5",
        "status": "void",
        "total": Decimal("700.00"),
        "margin": None,
        "placed": None,
        "customer": None,
        "lines": [{"id": 4, "quantity": 4, "order": 5}],
    },
    {
        # For the archived customer: admitted by no filter. Were the hidden
        # customer followed, "acme" and "northern" would both take it.
        "id": 6,
        "code": "A-6",
        "status": "posted",
        "total": Decimal("500.00"),
        "margin": Decimal("50.00"),
        "placed": date(2026, 10, 1),
        "customer": 4,
        "lines": [{"id": 5, "quantity": 1, "order": 6}],
    },
]

# What each declared filter admits, by identity.
ADMITTED: tuple[tuple[str, list[int]], ...] = (
    ("drafts", [1, 3]),
    ("attention", [1, 2, 3]),
    ("acme", [2]),
    ("december", [1, 3, 4]),
    ("unlined", [2, 4]),
    ("thin", [1, 3]),
    ("northern", [1, 2, 4]),
)


def _project(
    tmp_path: Path,
    *,
    order_browse: str = ORDER_BROWSE,
    order: str = ORDER,
    order_edit: str = ORDER_EDIT,
    line: str = LINE,
    extra: tuple[tuple[str, str], ...] = (),
) -> Path:
    project = tmp_path / "named-filters"
    for relative, text in (
        ("tide.yaml", MANIFEST),
        ("security/policies.yaml", POLICIES),
        ("models/customer.yaml", CUSTOMER),
        ("models/order.yaml", order),
        ("models/line.yaml", line),
        ("views/order-browse.yaml", order_browse),
        ("views/order-edit.yaml", order_edit),
        ("views/customer-browse.yaml", CUSTOMER_BROWSE),
        *extra,
    ):
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _context(role: str = "operator") -> RequestContext:
    return RequestContext(
        Principal(f"tests:{role}", roles=frozenset({role})),
        channel=Channel.REST,
        correlation_id="named-filters",
    )


def _seed(repository: InMemoryRepository | SQLAlchemyRepository) -> None:
    repository.seed("demo.Customer", CUSTOMERS)
    repository.seed("demo.Order", ORDERS)


@pytest.fixture(params=("memory", "sql"))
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


def _ids(records: RecordsService, query: QuerySpec, role: str = "operator") -> list[int]:
    return [
        record["id"]
        for record in records.query_page("demo.Order", query, _context(role)).records
    ]


def _named(name: str, **spec: Any) -> QuerySpec:
    spec.setdefault("sort", (SortField("id"),))
    return QuerySpec(named_filter=(VIEW, name), **spec)


# --- the declared expression decides the rows (both repositories) -------------


@pytest.mark.parametrize(("name", "expected"), ADMITTED, ids=[n for n, _ in ADMITTED])
def test_a_named_filter_admits_what_its_expression_says(
    records: RecordsService, name: str, expected: list[int]
) -> None:
    assert _ids(records, _named(name)) == expected


def test_no_named_filter_is_every_row(records: RecordsService) -> None:
    assert _ids(records, QuerySpec(sort=(SortField("id"),))) == [1, 2, 3, 4, 5, 6]


def test_a_named_filter_composes_with_the_callers_own_conditions(
    records: RecordsService,
) -> None:
    query = _named(
        "attention", filters=(FilterCondition("status", "eq", "draft"),)
    )

    assert _ids(records, query) == [1, 3]


def test_a_filtered_row_keeps_its_reference_as_an_identity(
    records: RecordsService,
) -> None:
    """Following ``customer.name`` must not leave the customer in the row."""

    page = records.query_page("demo.Order", _named("acme"), _context())

    assert [record["customer"] for record in page.records] == [1]


def test_a_cursor_continues_under_the_filter_that_issued_it(
    records: RecordsService,
) -> None:
    context = _context()
    first = records.query_page("demo.Order", _named("attention", limit=2), context)
    assert [record["id"] for record in first.records] == [1, 2]
    assert first.next_cursor is not None

    second = records.query_page(
        "demo.Order", _named("attention", limit=2, cursor=first.next_cursor), context
    )

    assert [record["id"] for record in second.records] == [3]
    assert second.next_cursor is None


def test_a_cursor_is_refused_under_any_other_filter(records: RecordsService) -> None:
    context = _context()
    first = records.query_page("demo.Order", _named("attention", limit=2), context)

    with pytest.raises(InvalidQueryCursor):
        records.query_page(
            "demo.Order", _named("drafts", limit=2, cursor=first.next_cursor), context
        )
    with pytest.raises(InvalidQueryCursor):
        records.query_page(
            "demo.Order",
            QuerySpec(sort=(SortField("id"),), limit=2, cursor=first.next_cursor),
            context,
        )


def test_summaries_answer_for_the_filtered_set(records: RecordsService) -> None:
    page = records.query_page(
        "demo.Order",
        _named(
            "attention",
            limit=1,
            summaries=(SummaryRequest("total", "sum"), SummaryRequest("code", "count")),
        ),
        _context(),
    )

    assert [value for _request, value in page.summaries] == [Decimal("3550.00"), 3]


def test_distinct_values_are_drawn_from_the_filtered_set(
    records: RecordsService,
) -> None:
    everything = records.distinct_values("demo.Order", "status", (), _context())
    narrowed = records.distinct_values(
        "demo.Order", "status", (), _context(), named_filter=(VIEW, "unlined")
    )

    assert [value for value, _display in everything.values] == [
        "draft",
        "posted",
        "void",
    ]
    assert [value for value, _display in narrowed.values] == ["posted"]


# --- a name is the only thing a caller may send -------------------------------


@pytest.mark.parametrize(
    "reference",
    (
        ("demo.Missing.browse", "drafts"),
        ("demo.Order.edit", "drafts"),
        ("demo.Customer.browse", "vips"),
        (VIEW, "missing"),
        (VIEW, "status == 'draft'"),
    ),
    ids=("unknown-view", "not-a-browse", "another-entity", "unknown-filter", "an-expression"),
)
def test_a_reference_that_names_no_declared_filter_is_a_bad_query(
    records: RecordsService, reference: tuple[str, str]
) -> None:
    with pytest.raises(QueryFieldError):
        records.query_page(
            "demo.Order", QuerySpec(named_filter=reference), _context()
        )
    with pytest.raises(QueryFieldError):
        records.distinct_values(
            "demo.Order", "status", (), _context(), named_filter=reference
        )


# --- asking is reading --------------------------------------------------------


@pytest.mark.parametrize("name", ("thin", "northern"))
def test_a_filter_over_a_value_the_principal_cannot_read_is_not_theirs_to_ask(
    records: RecordsService, name: str
) -> None:
    with pytest.raises(AuthorizationError):
        records.query_page("demo.Order", _named(name), _context("clerk"))
    with pytest.raises(AuthorizationError):
        records.distinct_values(
            "demo.Order", "status", (), _context("clerk"), named_filter=(VIEW, name)
        )


def test_a_filter_that_walks_into_an_unreadable_entity_is_not_theirs_to_ask(
    records: RecordsService,
) -> None:
    """The packer may list orders and may not read customers at all, so a
    filter through ``customer`` is refused whatever field it ends on -- and
    the filters that stay on the order are still theirs."""

    with pytest.raises(AuthorizationError):
        records.query_page("demo.Order", _named("acme"), _context("packer"))
    assert records.named_filter_usable(VIEW, "acme", _context("packer")) is False

    assert _ids(records, _named("attention"), "packer") == [1, 2, 3]
    assert _ids(records, _named("unlined"), "packer") == [2, 4]


def test_a_reference_to_a_row_the_principal_cannot_see_reads_as_nobody(
    records: RecordsService,
) -> None:
    """Order 6 belongs to an archived customer named ACME in the north. The
    row policy hides that customer, so the walk finds no one: the same answer
    from a stored row followed in memory and from a SQL join."""

    assert 6 in _ids(records, QuerySpec(sort=(SortField("id"),)))
    assert 6 not in _ids(records, _named("acme"))
    assert 6 not in _ids(records, _named("northern"))


def test_the_clerk_keeps_every_filter_they_can_read(records: RecordsService) -> None:
    assert _ids(records, _named("attention"), "clerk") == [1, 2, 3]
    assert _ids(records, _named("acme"), "clerk") == [2]
    assert _ids(records, _named("unlined"), "clerk") == [2, 4]


def test_usable_filters_are_the_ones_a_query_would_accept(
    records: RecordsService,
) -> None:
    usable = {
        role: [
            name
            for name, _expected in ADMITTED
            if records.named_filter_usable(VIEW, name, _context(role))
        ]
        for role in ("operator", "clerk")
    }

    assert usable == {
        "operator": [name for name, _expected in ADMITTED],
        "clerk": ["drafts", "attention", "acme", "december", "unlined"],
    }
    assert records.named_filter_usable(VIEW, "missing", _context()) is False


# --- the compiler and the SQL preflight ---------------------------------------


def test_a_filter_over_a_value_no_query_can_compute_is_refused_at_compile(
    tmp_path: Path,
) -> None:
    """A calculated field that reads a collection is worked out per record
    in Python; a filter has to run where the rows are read. The refusal
    says what to write instead, because the filter itself may count."""

    order = ORDER + (
        "  line_count:\n"
        "    type: integer\n"
        "    computed:\n"
        "      expression: count(lines)\n"
        "      materialization: virtual\n"
    )
    browse = ORDER_BROWSE + (
        "  lined:\n"
        "    label: With lines\n"
        "    criteria: 'line_count > 0'\n"
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, order_browse=browse, order=order))

    diagnostics = {
        diagnostic.code: diagnostic.message for diagnostic in caught.value.diagnostics
    }
    assert set(diagnostics) == {"TIDE296"}
    assert "'line_count'" in diagnostics["TIDE296"]
    assert "write 'count(lines)' in the filter itself" in diagnostics["TIDE296"]


@pytest.mark.parametrize("adapter", ("memory", "sql"))
def test_a_filter_may_read_a_calculated_field_a_query_can_compute(
    tmp_path: Path, adapter: str
) -> None:
    """One value worked out from one row is as good as a column to a
    filter -- a path through a reference, or text built from the row."""

    order = ORDER + (
        "  customer_name:\n"
        "    type: string\n"
        "    computed:\n"
        "      expression: customer.name\n"
        "  label:\n"
        "    type: string\n"
        "    computed:\n"
        "      expression: \"concat(code, ' / ', status)\"\n"
    )
    browse = ORDER_BROWSE + (
        "  named_acme:\n"
        "    label: Named ACME\n"
        "    criteria: \"customer_name == 'ACME'\"\n"
        "  labelled:\n"
        "    label: Labelled\n"
        "    criteria: \"label == 'A-1 / draft'\"\n"
    )
    model = compile_project(_project(tmp_path, order_browse=browse, order=order))
    if adapter == "memory":
        repository: InMemoryRepository | SQLAlchemyRepository = InMemoryRepository()
    else:
        repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        repository.create_schema()
    _seed(repository)
    try:
        records = RecordsService(model, repository)

        # Order 6 belongs to an archived customer who is also called ACME:
        # the row policy hides that customer from the walk.
        assert _ids(records, _named("named_acme")) == [1, 2]
        assert _ids(records, _named("labelled")) == [1]
    finally:
        if isinstance(repository, SQLAlchemyRepository):
            repository.dispose()


def test_readiness_refuses_a_filter_sql_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preflight reads every view's filters, so an expression the
    translator cannot carry stops the server starting instead of the first
    person who picks it."""

    import tide.data.sqlalchemy as adapter

    model = compile_project(_project(tmp_path))
    repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
    repository.create_schema()
    real = adapter.translate_expression
    seen: list[str] = []

    def refusing(expression: str, **arguments: Any) -> Any:
        seen.append(expression)
        if expression == "count(lines) == 0":
            raise QueryTranslationError("collections are out today")
        return real(expression, **arguments)

    monkeypatch.setattr(adapter, "translate_expression", refusing)
    try:
        with pytest.raises(QueryTranslationError) as caught:
            repository.validate_query_support()
    finally:
        repository.dispose()

    message = str(caught.value)
    assert "demo.Order.browse" in message and "'unlined'" in message
    assert "status == 'draft'" in seen


# --- an entity's filters -------------------------------------------------------

POSTED = (
    "filters:\n"
    "  posted:\n"
    "    label: Posted orders\n"
    "    criteria: \"status == 'posted'\"\n"
)

RECENT_BROWSE = (
    "view: demo.Order.recent\n"
    "entity: demo.Order\n"
    "kind: browse\n"
    "columns: [code, placed]\n"
)


def _entity_filters_project(tmp_path: Path, **arguments: Any) -> Path:
    arguments.setdefault("order", ORDER + POSTED)
    return _project(
        tmp_path, extra=(("views/order-recent.yaml", RECENT_BROWSE),), **arguments
    )


def _refusals(project: Path) -> dict[str, str]:
    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)
    return {
        diagnostic.code: diagnostic.message for diagnostic in caught.value.diagnostics
    }


@pytest.mark.parametrize("adapter", ("memory", "sql"))
def test_an_entitys_filter_is_offered_by_every_browse_of_it(
    tmp_path: Path, adapter: str
) -> None:
    """XAF's `[ListViewFilter]` sits on the class. Declared once on the
    entity, a filter is a question every list of that entity can ask --
    one with filters of its own, and one with none."""

    model = compile_project(_entity_filters_project(tmp_path))
    if adapter == "memory":
        repository: InMemoryRepository | SQLAlchemyRepository = InMemoryRepository()
    else:
        repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        repository.create_schema()
    _seed(repository)
    try:
        records = RecordsService(model, repository)
        recent = QuerySpec(
            named_filter=("demo.Order.recent", "posted"), sort=(SortField("id"),)
        )

        assert _ids(records, _named("posted")) == [2, 4, 6]
        assert _ids(records, recent) == [2, 4, 6]
    finally:
        if isinstance(repository, SQLAlchemyRepository):
            repository.dispose()


def test_a_browse_offers_its_entitys_filters_and_then_its_own(tmp_path: Path) -> None:
    from tide.presentation import browse_named_filters

    model = compile_project(_entity_filters_project(tmp_path))
    offered = browse_named_filters(model.views[VIEW])
    recent = browse_named_filters(model.views["demo.Order.recent"])

    assert list(offered) == ["posted", *(name for name, _expected in ADMITTED)]
    assert list(recent) == ["posted"]
    assert recent["posted"].label == "Posted orders"


def test_a_filter_on_a_view_that_is_not_a_browse_is_refused(tmp_path: Path) -> None:
    """Only a list offers a filter. On a form one used to compile and be
    read by nothing."""

    edit = ORDER_EDIT + (
        "filters:\n"
        "  form_drafts:\n"
        "    label: Drafts, declared on a form\n"
        "    criteria: \"status == 'draft'\"\n"
    )

    refusals = _refusals(_project(tmp_path, order_edit=edit))

    assert set(refusals) == {"TIDE258"}
    assert "only a browse view offers filters" in refusals["TIDE258"]


def test_an_entity_filter_no_browse_offers_is_refused(tmp_path: Path) -> None:
    """A form of the entity is not enough: a form offers no filters."""

    line = LINE + (
        "filters:\n"
        "  bulk:\n"
        "    label: Bulk lines\n"
        "    criteria: 'quantity > 5'\n"
    )
    line_edit = (
        "view: demo.Line.edit\n"
        "entity: demo.Line\n"
        "kind: form\n"
        "layout:\n"
        "- group: Line\n"
        "  rows:\n"
        "  - - quantity\n"
    )

    refusals = _refusals(
        _project(tmp_path, line=line, extra=(("views/line-edit.yaml", line_edit),))
    )

    assert set(refusals) == {"TIDE258"}
    assert "demo.Line has no browse view" in refusals["TIDE258"]


def test_a_browse_may_not_declare_a_filter_its_entity_declares(tmp_path: Path) -> None:
    """One name, one filter: a second declaration would be a second rule
    under a name a saved view or a link already points at."""

    browse = ORDER_BROWSE + (
        "  posted:\n"
        "    label: Posted, again\n"
        "    criteria: \"status == 'posted'\"\n"
    )

    refusals = _refusals(_entity_filters_project(tmp_path, order_browse=browse))

    assert set(refusals) == {"TIDE259"}
    assert "'posted'" in refusals["TIDE259"]
    assert "demo.Order" in refusals["TIDE259"]


def test_an_entity_filter_over_a_value_no_query_can_compute_is_refused(
    tmp_path: Path,
) -> None:
    order = (
        ORDER
        + (
            "  line_count:\n"
            "    type: integer\n"
            "    computed:\n"
            "      expression: count(lines)\n"
            "      materialization: virtual\n"
        )
        + (
            "filters:\n"
            "  lined:\n"
            "    label: With lines\n"
            "    criteria: 'line_count > 0'\n"
        )
    )

    refusals = _refusals(_project(tmp_path, order=order))

    assert set(refusals) == {"TIDE296"}
    assert "write 'count(lines)' in the filter itself" in refusals["TIDE296"]


# --- the doors: REST, the manifest and the export -----------------------------


TOKEN = "tide-development-token-that-is-long-enough"


def _api_app(tmp_path: Path, role: str = "operator") -> tuple[Any, Any]:
    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app

    model = compile_project(_project(tmp_path))
    repository = InMemoryRepository()
    _seed(repository)
    return model, build_fastapi_app(
        model,
        RecordsService(model, repository),
        DevelopmentTokenAuthenticator(
            TOKEN,
            Principal(f"api:{role}", roles=frozenset({role})),
        ),
    )


def _rest(app: Any, method: str, path: str, **arguments: Any) -> Any:
    import asyncio

    import httpx

    async def exercise() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            return await client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {TOKEN}"},
                **arguments,
            )

    return asyncio.run(exercise())


def test_rest_query_applies_the_named_filter(tmp_path: Path) -> None:
    _model, app = _api_app(tmp_path)

    response = _rest(
        app,
        "POST",
        "/api/v1/orders/_query",
        json={
            "named_filter": {"view": VIEW, "name": "attention"},
            "sort": [{"field": "id"}],
            "summaries": [{"field": "total", "function": "sum"}],
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert [record["id"] for record in payload["records"]] == [1, 2, 3]
    assert [item["value"] for item in payload["summaries"]] == ["3550.00"]


def test_rest_query_without_a_named_filter_is_what_it_always_was(
    tmp_path: Path,
) -> None:
    _model, app = _api_app(tmp_path)

    response = _rest(
        app, "POST", "/api/v1/orders/_query", json={"sort": [{"field": "id"}]}
    )

    assert response.status_code == 200
    assert len(response.json()["records"]) == 6


@pytest.mark.parametrize(
    "reference",
    (
        {"view": "demo.Missing.browse", "name": "drafts"},
        {"view": "demo.Customer.browse", "name": "vips"},
        {"view": VIEW, "name": "missing"},
        {"view": VIEW, "name": "total >= 0"},
    ),
)
def test_rest_refuses_a_reference_to_no_declared_filter(
    tmp_path: Path, reference: dict[str, str]
) -> None:
    _model, app = _api_app(tmp_path)

    query = _rest(
        app, "POST", "/api/v1/orders/_query", json={"named_filter": reference}
    )
    distinct = _rest(
        app,
        "POST",
        "/api/v1/orders/_distinct",
        json={"field": "status", "named_filter": reference},
    )

    assert (query.status_code, distinct.status_code) == (400, 400)


def test_rest_never_accepts_an_expression(tmp_path: Path) -> None:
    """The wire has a place for a name and no place for criteria."""

    _model, app = _api_app(tmp_path)

    response = _rest(
        app,
        "POST",
        "/api/v1/orders/_query",
        json={"criteria": "status == 'draft'"},
    )

    assert response.status_code == 422


def test_rest_forbids_a_filter_the_principal_cannot_read(tmp_path: Path) -> None:
    _model, app = _api_app(tmp_path, "clerk")

    refused = _rest(
        app,
        "POST",
        "/api/v1/orders/_query",
        json={"named_filter": {"view": VIEW, "name": "thin"}},
    )
    allowed = _rest(
        app,
        "POST",
        "/api/v1/orders/_query",
        json={"named_filter": {"view": VIEW, "name": "acme"}},
    )

    assert refused.status_code == 403
    assert [record["id"] for record in allowed.json()["records"]] == [2]


def test_rest_distinct_values_follow_the_named_filter(tmp_path: Path) -> None:
    _model, app = _api_app(tmp_path)

    response = _rest(
        app,
        "POST",
        "/api/v1/orders/_distinct",
        json={"field": "status", "named_filter": {"view": VIEW, "name": "unlined"}},
    )

    assert response.status_code == 200
    assert [item["value"] for item in response.json()["values"]] == ["posted"]


def _manifest_filters(app: Any) -> list[dict[str, Any]]:
    response = _rest(app, "GET", "/api/v1/_tide/presentation")
    assert response.status_code == 200
    return list(response.json()["views"][VIEW]["named_filters"])


def test_the_manifest_names_every_filter_and_says_nothing_of_its_expression(
    tmp_path: Path,
) -> None:
    _model, app = _api_app(tmp_path)

    filters = _manifest_filters(app)

    assert filters == [
        {"name": "drafts", "label": "Draft orders"},
        {"name": "attention", "label": "Needs attention"},
        {"name": "acme", "label": "ACME, a hundred and up"},
        {"name": "december", "label": "Placed in a December"},
        {"name": "unlined", "label": "Without lines"},
        {"name": "thin", "label": "Thin margin"},
        {"name": "northern", "label": "Northern customers"},
    ]


def test_the_manifest_offers_only_what_a_query_would_accept(tmp_path: Path) -> None:
    _model, app = _api_app(tmp_path, "clerk")

    assert [item["name"] for item in _manifest_filters(app)] == [
        "drafts",
        "attention",
        "acme",
        "december",
        "unlined",
    ]


def test_an_export_says_which_filter_made_it_in_the_words_on_screen(
    tmp_path: Path,
) -> None:
    from tide.reporting.browse import BrowseExportService

    model = compile_project(_project(tmp_path))
    repository = InMemoryRepository()
    _seed(repository)
    exporting = BrowseExportService(model, RecordsService(model, repository))

    export = exporting.build(
        VIEW, (), (SortField("id"),), _context(), named_filter="attention"
    )
    plain = exporting.build(VIEW, (), (SortField("id"),), _context())

    assert (export.rows, export.total) == (3, 3)
    assert "Filter: Needs attention" in export.document.header_text
    # The label a person picked -- never the expression behind it.
    assert not any("status ==" in line for line in export.document.header_text)
    assert (plain.rows, plain.total) == (6, 6)
    assert not any(line.startswith("Filter:") for line in plain.document.header_text)


def test_an_export_walks_every_page_under_the_same_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three admitted rows, two to a page: the second page's cursor was
    issued under the filter and is only good under it."""

    import tide.reporting.browse as browse

    monkeypatch.setattr(browse, "PAGE_SIZE", 2)
    model = compile_project(_project(tmp_path))
    repository = InMemoryRepository()
    _seed(repository)
    exporting = browse.BrowseExportService(model, RecordsService(model, repository))

    export = exporting.build(
        VIEW, (), (SortField("id"),), _context(), named_filter="attention"
    )

    assert [row[0].text for row in export.document.detail.rows] == [
        "A-1",
        "A-2",
        "A-3",
    ]


def test_a_rest_export_holds_the_filtered_rows(tmp_path: Path) -> None:
    _model, app = _api_app(tmp_path)

    response = _rest(
        app,
        "POST",
        "/api/v1/orders/_export/csv",
        json={"view": VIEW, "named_filter": "attention", "sort": [{"field": "id"}]},
    )

    assert response.status_code == 200
    text = response.text
    assert [code in text for code in ("A-1", "A-2", "A-3", "A-4", "A-5")] == [
        True,
        True,
        True,
        False,
        False,
    ]


def test_an_export_refuses_a_filter_its_view_does_not_declare(
    tmp_path: Path,
) -> None:
    _model, app = _api_app(tmp_path)

    response = _rest(
        app,
        "POST",
        "/api/v1/orders/_export/csv",
        json={"view": VIEW, "named_filter": "vips"},
    )

    assert response.status_code == 400


# --- the doors: the typed client and remote mode ------------------------------


def test_remote_forwards_the_name_and_omits_it_when_absent(tmp_path: Path) -> None:
    import asyncio
    import json
    from concurrent.futures import ThreadPoolExecutor

    import httpx

    from tide.api.client import TideApiClient
    from tide.api.remote import RemoteRecordsService

    model, app = _api_app(tmp_path)
    base_url = "http://127.0.0.1"
    bodies: dict[str, list[dict[str, Any]]] = {"_query": [], "_distinct": []}

    def dispatch(request: httpx.Request) -> httpx.Response:
        for suffix, seen in bodies.items():
            if request.url.path.endswith("/" + suffix):
                seen.append(json.loads(request.content.decode("utf-8")))

        async def send() -> httpx.Response:
            async with httpx.AsyncClient(
                base_url=base_url,
                transport=httpx.ASGITransport(app=app),
            ) as forwarded:
                response = await forwarded.request(
                    request.method,
                    str(request.url),
                    headers=request.headers,
                    content=request.content,
                )
                return httpx.Response(
                    response.status_code,
                    headers=response.headers,
                    content=await response.aread(),
                    request=request,
                )

        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(asyncio.run, send()).result()

    with httpx.Client(
        base_url=base_url, transport=httpx.MockTransport(dispatch)
    ) as transport:
        client = TideApiClient(model, base_url, TOKEN, http_client=transport)
        session = client.connect()
        context = RequestContext(
            Principal(session.principal, roles=frozenset(session.roles)),
            channel=Channel.TUI,
        )
        remote = RemoteRecordsService(model, client, session)

        named = remote.query_page("demo.Order", _named("unlined"), context)
        plain = remote.query_page(
            "demo.Order", QuerySpec(sort=(SortField("id"),)), context
        )
        narrowed = client.distinct_values(
            "demo.Order", "status", named_filter=(VIEW, "unlined")
        )
        client.distinct_values("demo.Order", "status")

    assert [record["id"] for record in named.records] == [2, 4]
    assert len(plain.records) == 6
    assert [value for value, _display in narrowed.values] == ["posted"]
    assert bodies["_query"][0]["named_filter"] == {"view": VIEW, "name": "unlined"}
    # Absent, not null: a server from before the key existed forbids it.
    assert "named_filter" not in bodies["_query"][1]
    assert bodies["_distinct"][0]["named_filter"] == {"view": VIEW, "name": "unlined"}
    assert "named_filter" not in bodies["_distinct"][1]


# --- the doors: the terminal ---------------------------------------------------


def test_the_terminal_browse_applies_an_expression_filter(tmp_path: Path) -> None:
    import asyncio

    from textual.widgets import DataTable, Select, Static

    from textual_support import wait_until

    from tide.tui import TideApp

    model = compile_project(_project(tmp_path))
    repository = InMemoryRepository()
    _seed(repository)
    app = TideApp(
        model,
        RecordsService(model, repository),
        RequestContext(
            Principal("tui:operator", roles=frozenset({"operator"})),
            channel=Channel.TUI,
        ),
        view_name=VIEW,
    )

    def codes(table: DataTable[Any]) -> list[str]:
        # Column 0 is the selection gutter.
        return [str(table.get_row_at(index)[1]) for index in range(table.row_count)]

    async def exercise() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await wait_until(
                pilot,
                lambda: bool(app.screen.query("#records"))
                and app.screen.query_one("#records", DataTable).row_count == 6,
                description="the unfiltered browse",
            )
            table = app.screen.query_one("#records", DataTable)
            select = app.screen.query_one("#named-filter", Select)
            assert [value for _label, value in select._options if value != Select.NULL] == [
                name for name, _expected in ADMITTED
            ]

            # ``or`` and a path through a reference: neither could be a
            # list of conditions, so neither used to be offered at all.
            select.value = "attention"
            await wait_until(
                pilot,
                lambda: codes(table) == ["A-1", "A-2", "A-3"],
                description="the 'attention' rows",
            )
            assert "Needs attention" in str(
                app.screen.query_one("#browse-status", Static).content
            )

            select.value = "acme"
            await wait_until(
                pilot,
                lambda: codes(table) == ["A-2"],
                description="the 'acme' rows",
            )

    asyncio.run(exercise())
