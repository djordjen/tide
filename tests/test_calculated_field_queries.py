"""A calculated field can be asked about, not only read.

A virtual computed field used to be a value that appeared once a record was
in hand: it could be shown, and it could not be sorted, filtered, enumerated
or read by a filter -- unless it was nothing but a path through references.
The rule is now about what the expression *is*: one that reads no collection
is something a database can compute, so the field sorts, filters, pages and
enumerates like a stored one, a view's named filter may read it, and another
entity may reach it through a reference.

Three things are pinned here because each was a way to be subtly wrong:

- the value a person reads and the value a query compares are the same one,
  rounded to the scale the field declares, in both repositories;
- a page boundary is the database's own answer for the sort expression, so
  paging never rests on Python and SQL agreeing to the last digit;
- asking is reading: a field that walks to a row or a field the principal
  may not read is neither shown nor askable.
"""

from __future__ import annotations

from collections import Counter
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
from tide.runtime import AuthorizationError, Channel, Principal, RequestContext
from tide.security import PROTECTED
from tide.services import RecordsService

VIEW = "demo.Order.browse"

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: Calculated, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "views: {paths: [views]}\n"
    "security: {paths: [security]}\n"
)

# The operator reads everything. The clerk reads customers but not their
# surname, and not an order's profit. The packer reads orders and holds no
# permission on the customer entity at all.
POLICIES = (
    "permissions:\n"
    "- demo.all\n"
    "- demo.customers\n"
    "- demo.names\n"
    "- demo.detail\n"
    "- demo.links\n"
    "roles:\n"
    "  operator:\n"
    "    grants: [demo.all, demo.customers, demo.names, demo.detail, demo.links]\n"
    "  clerk:\n"
    "    grants: [demo.all, demo.customers, demo.links]\n"
    "  packer:\n"
    "    grants: [demo.all, demo.links]\n"
    # Everything about a customer, and not which customer an order is for.
    "  walker:\n"
    "    grants: [demo.all, demo.customers, demo.names, demo.detail]\n"
    "field_policies:\n"
    "- entity: demo.Order\n"
    "  field: customer\n"
    "  read: demo.links\n"
    "- entity: demo.Customer\n"
    "  field: last_name\n"
    "  read: demo.names\n"
    "- entity: demo.Order\n"
    "  field: profit\n"
    "  read: demo.detail\n"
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

REGION = (
    "entity: demo.Region\n"
    "display: title\n"
    + PERMISSIONS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  title: {type: string, length: 40, required: true}\n"
)

CUSTOMER = (
    "entity: demo.Customer\n"
    "display: first_name\n"
    "expose:\n"
    "  rest:\n"
    "    path: customers\n"
    "    operations: [list, get]\n"
    "permissions: {list: demo.customers, read: demo.customers,"
    " create: demo.customers, update: demo.customers}\n"
    "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  first_name: {type: string, length: 40, required: true}\n"
    "  last_name: {type: string, length: 40, required: true}\n"
    "  archived: {type: boolean, default: false}\n"
    "  region:\n"
    "    type: reference\n"
    "    target: demo.Region\n"
    "    storage: region_id\n"
    "  full_name:\n"
    "    type: string\n"
    "    computed: {expression: \"concat(first_name, ' ', last_name)\"}\n"
    "  home:\n"
    "    type: string\n"
    "    computed: {expression: region.title}\n"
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
    "  quantity: {type: integer}\n"
    "  unit_price: {type: decimal, precision: 12, scale: 2}\n"
    "  cost: {type: decimal, precision: 12, scale: 2}\n"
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
    # Arithmetic over the row's own columns.
    "  amount:\n"
    "    type: decimal\n"
    "    precision: 12\n"
    "    scale: 2\n"
    "    computed: {expression: quantity * unit_price}\n"
    # A division: the one place Python and a database disagree past the
    # declared scale, which is why the scale is what both answer at.
    "  unit_share:\n"
    "    type: decimal\n"
    "    precision: 12\n"
    "    scale: 4\n"
    "    computed: {expression: unit_price / quantity}\n"
    # Reads another calculated field, declared later in the alphabet than
    # nothing in particular: order of declaration must not matter.
    "  band:\n"
    "    type: string\n"
    "    computed:\n"
    "      expression: \"iif(amount != null and amount >= 1000, 'large', 'small')\"\n"
    "  big:\n"
    "    type: boolean\n"
    "    computed: {expression: amount != null and amount >= 1000}\n"
    "  due:\n"
    "    type: date\n"
    "    computed: {expression: 'add_days(placed, 30)'}\n"
    # Walks to a stored field of another row, inside a larger expression.
    "  label:\n"
    "    type: string\n"
    "    computed: {expression: \"concat(code, ' / ', customer.last_name)\"}\n"
    # A path that ends in the other entity's calculated field...
    "  buyer:\n"
    "    type: string\n"
    "    computed: {expression: customer.full_name}\n"
    # ...and one that ends in the other entity's own path.
    "  buyer_home:\n"
    "    type: string\n"
    "    computed: {expression: customer.home}\n"
    "  profit:\n"
    "    type: decimal\n"
    "    precision: 12\n"
    "    scale: 2\n"
    "    computed: {expression: amount - cost}\n"
    # Reads a collection: a value on the record, not a question for a query.
    "  line_count:\n"
    "    type: integer\n"
    "    computed: {expression: count(lines)}\n"
    "  line_units:\n"
    "    type: integer\n"
    "    computed: {expression: sum(lines.quantity)}\n"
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
    "columns: [code, amount, unit_share, band, big, due, label, buyer,"
    " buyer_home, profit, line_count]\n"
    "filters:\n"
    "  large:\n"
    "    label: Large orders\n"
    "    criteria: \"band == 'large'\"\n"
    "  northern:\n"
    "    label: Bought from the north\n"
    "    criteria: \"buyer_home == 'North'\"\n"
)

REGIONS = [{"id": 1, "title": "North"}, {"id": 2, "title": "South"}]

CUSTOMERS = [
    {"id": 1, "first_name": "Ana", "last_name": "Zoric", "archived": False, "region": 1},
    {"id": 2, "first_name": "Boris", "last_name": "Antic", "archived": False, "region": 2},
    {"id": 3, "first_name": "Ceca", "last_name": "Markovic", "archived": False, "region": None},
    # Archived: the row policy hides it from a person, so a calculated field
    # that walks to it finds nobody there.
    {"id": 4, "first_name": "Dana", "last_name": "Antic", "archived": True, "region": 1},
]


def _order(
    identity: int,
    quantity: int | None,
    unit_price: str,
    cost: str | None,
    placed: date | None,
    customer: int | None,
    lines: int = 0,
) -> dict[str, Any]:
    return {
        "id": identity,
        "code": f"A-{identity}",
        "quantity": quantity,
        "unit_price": Decimal(unit_price),
        "cost": Decimal(cost) if cost is not None else None,
        "placed": placed,
        "customer": customer,
        "lines": [
            {"id": identity * 10 + index, "quantity": 1, "order": identity}
            for index in range(lines)
        ],
    }


ORDERS = [
    _order(1, 2, "19.99", "10.00", date(2026, 12, 1), 1, lines=1),
    _order(2, 3, "500.00", "900.00", date(2026, 11, 15), 2),
    _order(3, 1, "1000.00", "1200.00", None, 3, lines=2),
    _order(4, None, "5.00", None, date(2026, 1, 10), None),
    _order(5, 10, "100.00", "100.00", date(2026, 12, 20), 4),
    _order(6, 3, "0.10", "0.05", date(2026, 12, 5), 1),
]

# What every calculated field reads for every order, to the operator.
EXPECTED: dict[int, dict[str, Any]] = {
    1: {
        "amount": Decimal("39.98"),
        "unit_share": Decimal("9.9950"),
        "band": "small",
        "big": False,
        "due": date(2026, 12, 31),
        "label": "A-1 / Zoric",
        "buyer": "Ana Zoric",
        "buyer_home": "North",
        "profit": Decimal("29.98"),
        "line_count": 1,
    },
    2: {
        "amount": Decimal("1500.00"),
        "unit_share": Decimal("166.6667"),
        "band": "large",
        "big": True,
        "due": date(2026, 12, 15),
        "label": "A-2 / Antic",
        "buyer": "Boris Antic",
        "buyer_home": "South",
        "profit": Decimal("600.00"),
        "line_count": 0,
    },
    3: {
        "amount": Decimal("1000.00"),
        "unit_share": Decimal("1000.0000"),
        "band": "large",
        "big": True,
        "due": None,
        "label": "A-3 / Markovic",
        "buyer": "Ceca Markovic",
        "buyer_home": None,
        "profit": Decimal("-200.00"),
        "line_count": 2,
    },
    4: {
        "amount": None,
        "unit_share": None,
        "band": "small",
        "big": False,
        "due": date(2026, 2, 9),
        "label": "A-4 / ",
        "buyer": None,
        "buyer_home": None,
        "profit": None,
        "line_count": 0,
    },
    5: {
        "amount": Decimal("1000.00"),
        "unit_share": Decimal("10.0000"),
        "band": "large",
        "big": True,
        "due": date(2027, 1, 19),
        # The customer is archived, so the walk reaches nothing.
        "label": "A-5 / ",
        "buyer": None,
        "buyer_home": None,
        "profit": Decimal("900.00"),
        "line_count": 0,
    },
    6: {
        "amount": Decimal("0.30"),
        "unit_share": Decimal("0.0333"),
        "band": "small",
        "big": False,
        "due": date(2027, 1, 4),
        "label": "A-6 / Zoric",
        "buyer": "Ana Zoric",
        "buyer_home": "North",
        "profit": Decimal("0.25"),
        "line_count": 0,
    },
}

ASKABLE = (
    "amount",
    "unit_share",
    "band",
    "big",
    "due",
    "label",
    "buyer",
    "buyer_home",
    "profit",
)


def _project(
    tmp_path: Path,
    *,
    order: str = ORDER,
    order_browse: str = ORDER_BROWSE,
    customer: str = CUSTOMER,
) -> Path:
    project = tmp_path / "calculated"
    for relative, text in (
        ("tide.yaml", MANIFEST),
        ("security/policies.yaml", POLICIES),
        ("models/region.yaml", REGION),
        ("models/customer.yaml", customer),
        ("models/order.yaml", order),
        ("models/line.yaml", LINE),
        ("views/order-browse.yaml", order_browse),
    ):
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _context(role: str = "operator") -> RequestContext:
    return RequestContext(
        Principal(f"tests:{role}", roles=frozenset({role})),
        channel=Channel.REST,
        correlation_id="calculated",
    )


def _seed(repository: InMemoryRepository | SQLAlchemyRepository) -> None:
    repository.seed("demo.Region", REGIONS)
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


def _ids(
    records: RecordsService, query: QuerySpec, role: str = "operator"
) -> list[int]:
    return [
        record["id"]
        for record in records.query_page("demo.Order", query, _context(role)).records
    ]


def _where(field: str, operator: str, value: Any) -> QuerySpec:
    return QuerySpec(
        filters=(FilterCondition(field, operator, value),), sort=(SortField("id"),)
    )


# --- the value on the record --------------------------------------------------


def test_a_page_carries_every_calculated_value(records: RecordsService) -> None:
    page = records.query_page(
        "demo.Order", QuerySpec(sort=(SortField("id"),)), _context()
    )

    assert {
        record["id"]: {name: record[name] for name in EXPECTED[record["id"]]}
        for record in page.records
    } == EXPECTED


def test_a_single_record_carries_them_too(records: RecordsService) -> None:
    one = records.get("demo.Order", 2, _context())

    assert {name: one[name] for name in EXPECTED[2]} == EXPECTED[2]


def test_a_decimal_answers_at_the_scale_it_declares(records: RecordsService) -> None:
    """500.00 / 3 is 166.666..., and the field says four places."""

    one = records.get("demo.Order", 2, _context())

    assert one["unit_share"] == Decimal("166.6667")
    assert one["unit_share"].as_tuple().exponent == -4


# --- sorting ------------------------------------------------------------------

SORTED: tuple[tuple[str, bool, list[int]], ...] = (
    # Empty sorts last going up and first going down, as a stored column's
    # does; ties fall back to the identity.
    ("amount", False, [6, 1, 3, 5, 2, 4]),
    ("amount", True, [4, 2, 3, 5, 1, 6]),
    ("unit_share", False, [6, 1, 5, 2, 3, 4]),
    ("band", False, [2, 3, 5, 1, 4, 6]),
    ("big", True, [2, 3, 5, 1, 4, 6]),
    ("due", False, [4, 2, 1, 6, 5, 3]),
    ("label", False, [1, 2, 3, 4, 5, 6]),
    ("buyer", False, [1, 6, 2, 3, 4, 5]),
    ("buyer_home", True, [3, 4, 5, 2, 1, 6]),
    ("profit", False, [3, 6, 1, 2, 5, 4]),
)


@pytest.mark.parametrize(
    ("field", "descending", "expected"),
    SORTED,
    ids=[f"{field}-{'down' if down else 'up'}" for field, down, _ in SORTED],
)
def test_a_calculated_field_sorts(
    records: RecordsService, field: str, descending: bool, expected: list[int]
) -> None:
    assert _ids(records, QuerySpec(sort=(SortField(field, descending),))) == expected


@pytest.mark.parametrize("field", ASKABLE)
def test_a_calculated_sort_pages_without_skipping_or_repeating(
    records: RecordsService, field: str
) -> None:
    context = _context()
    whole = _ids(records, QuerySpec(sort=(SortField(field),)))

    seen: list[int] = []
    cursor = None
    for _ in range(10):
        page = records.query_page(
            "demo.Order",
            QuerySpec(sort=(SortField(field),), limit=2, cursor=cursor),
            context,
        )
        seen.extend(record["id"] for record in page.records)
        cursor = page.next_cursor
        if cursor is None:
            break

    assert seen == whole
    assert sorted(seen) == [1, 2, 3, 4, 5, 6]


def test_a_stored_yes_or_no_sort_pages_past_its_first_page(
    records: RecordsService,
) -> None:
    """The boundary of such a page is a bare ``True`` or ``False``."""

    context = _context()
    sort = (SortField("archived"),)
    whole = [
        record["id"]
        for record in records.query_page(
            "demo.Customer", QuerySpec(sort=sort), context
        ).records
    ]

    seen: list[int] = []
    cursor = None
    for _ in range(10):
        page = records.query_page(
            "demo.Customer", QuerySpec(sort=sort, limit=1, cursor=cursor), context
        )
        seen.extend(record["id"] for record in page.records)
        cursor = page.next_cursor
        if cursor is None:
            break

    assert len(whole) > 1
    assert seen == whole


# --- filtering ----------------------------------------------------------------

FILTERED: tuple[tuple[str, str, Any, list[int]], ...] = (
    ("amount", "gte", Decimal("1000"), [2, 3, 5]),
    ("amount", "eq", Decimal("39.98"), [1]),
    ("amount", "eq", None, [4]),
    ("unit_share", "eq", Decimal("166.6667"), [2]),
    ("unit_share", "lt", Decimal("10"), [1, 6]),
    ("band", "eq", "large", [2, 3, 5]),
    ("band", "in", ("small",), [1, 4, 6]),
    ("big", "eq", True, [2, 3, 5]),
    ("big", "eq", False, [1, 4, 6]),
    ("due", "lt", date(2027, 1, 1), [1, 2, 4]),
    ("label", "icontains", "zoric", [1, 6]),
    ("buyer", "eq", "Ana Zoric", [1, 6]),
    ("buyer", "eq", None, [4, 5]),
    ("buyer_home", "eq", "North", [1, 6]),
    ("profit", "lt", Decimal("0"), [3]),
)


@pytest.mark.parametrize(
    ("field", "operator", "value", "expected"),
    FILTERED,
    ids=[f"{field}-{operator}-{value}" for field, operator, value, _ in FILTERED],
)
def test_a_calculated_field_filters(
    records: RecordsService,
    field: str,
    operator: str,
    value: Any,
    expected: list[int],
) -> None:
    assert _ids(records, _where(field, operator, value)) == expected


def test_a_calculated_field_enumerates_its_values(records: RecordsService) -> None:
    context = _context()

    bands = records.distinct_values("demo.Order", "band", (), context)
    assert [value for value, _display in bands.values] == ["large", "small"]
    buyers = records.distinct_values("demo.Order", "buyer", (), context)
    assert {value for value, _display in buyers.values} == {
        "Ana Zoric",
        "Boris Antic",
        "Ceca Markovic",
        None,
    }
    assert buyers.truncated is False


def test_summaries_follow_a_calculated_filter(records: RecordsService) -> None:
    page = records.query_page(
        "demo.Order",
        QuerySpec(
            filters=(FilterCondition("band", "eq", "large"),),
            sort=(SortField("id"),),
            limit=1,
            summaries=(SummaryRequest("code", "count"),),
        ),
        _context(),
    )

    assert page.summaries is not None
    assert page.summaries[0][1] == 3


# --- a filter that reads one --------------------------------------------------


def test_a_named_filter_may_read_a_calculated_field(records: RecordsService) -> None:
    assert _ids(
        records, QuerySpec(named_filter=(VIEW, "large"), sort=(SortField("id"),))
    ) == [2, 3, 5]
    assert _ids(
        records, QuerySpec(named_filter=(VIEW, "northern"), sort=(SortField("id"),))
    ) == [1, 6]


def test_a_named_filter_over_a_walking_field_is_the_readers_to_ask_or_not(
    records: RecordsService,
) -> None:
    """``buyer_home`` passes through the customer: no customers, no filter."""

    assert records.named_filter_usable(VIEW, "northern", _context("clerk")) is True
    assert records.named_filter_usable(VIEW, "northern", _context("packer")) is False
    assert records.named_filter_usable(VIEW, "large", _context("packer")) is True
    with pytest.raises(AuthorizationError):
        _ids(
            records,
            QuerySpec(named_filter=(VIEW, "northern"), sort=(SortField("id"),)),
            "packer",
        )


# --- what stays a value only --------------------------------------------------


def test_a_field_that_reads_a_collection_stays_out_of_queries(
    records: RecordsService,
) -> None:
    context = _context()

    with pytest.raises(ValueError):
        records.query_page(
            "demo.Order", QuerySpec(sort=(SortField("line_count"),)), context
        )
    with pytest.raises(ValueError):
        records.query_page("demo.Order", _where("line_count", "gt", 0), context)
    with pytest.raises(ValueError):
        records.distinct_values("demo.Order", "line_count", (), context)


def test_a_calculated_field_is_not_something_to_add_up(
    records: RecordsService,
) -> None:
    with pytest.raises(ValueError):
        records.query_page(
            "demo.Order",
            QuerySpec(summaries=(SummaryRequest("amount", "sum"),)),
            _context(),
        )


@pytest.mark.parametrize(
    ("field", "written"),
    (("line_count", "count(lines)"), ("line_units", "sum(lines.quantity)")),
)
def test_a_filter_over_a_collection_reading_field_is_refused_at_compile_time(
    tmp_path: Path, field: str, written: str
) -> None:
    """The refusal says why, and what to write: the filter itself may count."""

    browse = ORDER_BROWSE + (
        "  lined:\n"
        "    label: With lines\n"
        f"    criteria: '{field} > 0'\n"
    )

    with pytest.raises(CompilationFailed) as failure:
        compile_project(_project(tmp_path, order_browse=browse))

    messages = [
        diagnostic.message
        for diagnostic in failure.value.diagnostics
        if diagnostic.code == "TIDE296"
    ]
    assert len(messages) == 1
    assert f"'{field}'" in messages[0]
    assert "it reads a collection" in messages[0]
    assert f"write '{written}' in the filter itself" in messages[0]


# --- asking is reading --------------------------------------------------------


def test_a_field_walking_to_a_withheld_field_is_neither_shown_nor_askable(
    records: RecordsService,
) -> None:
    """The clerk may not read a surname, so not a label built from one."""

    clerk = _context("clerk")

    assert records.get("demo.Order", 1, clerk)["label"] is PROTECTED
    page = records.query_page("demo.Order", QuerySpec(sort=(SortField("id"),)), clerk)
    assert all(record["label"] is PROTECTED for record in page.records)
    with pytest.raises(AuthorizationError):
        records.query_page("demo.Order", QuerySpec(sort=(SortField("label"),)), clerk)
    with pytest.raises(AuthorizationError):
        records.query_page("demo.Order", _where("label", "icontains", "zoric"), clerk)
    with pytest.raises(AuthorizationError):
        records.distinct_values("demo.Order", "label", (), clerk)


def test_a_field_reaching_a_withheld_calculation_is_withheld_with_it(
    records: RecordsService,
) -> None:
    """A calculated field is no more readable than what it is made of.

    The clerk may not read a surname, so not the customer's ``full_name``
    either -- and reaching that same value from an order changes nothing.
    """

    clerk = _context("clerk")

    assert records.get("demo.Customer", 1, clerk)["full_name"] is PROTECTED
    assert records.get("demo.Order", 1, clerk)["buyer"] is PROTECTED
    with pytest.raises(AuthorizationError):
        _ids(records, _where("buyer", "eq", "Ana Zoric"), "clerk")
    # The region is nobody's secret: the walk through the customer to it
    # is still the clerk's to read and to ask about.
    assert records.get("demo.Order", 1, clerk)["buyer_home"] == "North"
    assert _ids(records, _where("buyer_home", "eq", "North"), "clerk") == [1, 6]


def test_a_field_walking_into_an_unreadable_entity_is_withheld(
    records: RecordsService,
) -> None:
    packer = _context("packer")

    row = records.get("demo.Order", 1, packer)
    assert row["label"] is PROTECTED
    assert row["buyer"] is PROTECTED
    assert row["buyer_home"] is PROTECTED
    # Its own columns are still its own.
    assert row["amount"] == Decimal("39.98")
    for field in ("label", "buyer", "buyer_home"):
        with pytest.raises(AuthorizationError):
            records.query_page(
                "demo.Order", QuerySpec(sort=(SortField(field),)), packer
            )
    assert _ids(records, _where("band", "eq", "large"), "packer") == [2, 3, 5]


def test_a_field_walking_through_a_withheld_reference_is_withheld(
    records: RecordsService,
) -> None:
    """The walker may read every customer and not which one an order is
    for -- so nothing an order calculates through that reference."""

    walker = _context("walker")

    row = records.get("demo.Order", 1, walker)
    assert row["customer"] is PROTECTED
    for field in ("label", "buyer", "buyer_home"):
        assert row[field] is PROTECTED, field
        with pytest.raises(AuthorizationError):
            records.query_page("demo.Order", _where(field, "eq", "x"), walker)
    assert row["band"] == "small"


def test_a_calculated_fields_own_permission_still_gates_it(
    records: RecordsService,
) -> None:
    clerk = _context("clerk")

    assert records.get("demo.Order", 1, clerk)["profit"] is PROTECTED
    with pytest.raises(AuthorizationError):
        records.query_page("demo.Order", QuerySpec(sort=(SortField("profit"),)), clerk)


# --- the declaration ----------------------------------------------------------


def test_the_compiler_says_which_calculated_fields_can_be_asked_about(
    tmp_path: Path,
) -> None:
    order = compile_project(_project(tmp_path)).entity("demo.Order")

    for name in ASKABLE:
        assert "queryable" in order.field(name).metadata, name
    assert "queryable" not in order.field("line_count").metadata
    assert "queryable" not in order.field("line_units").metadata
    # A stored field needs no marker: it is a column.
    assert "queryable" not in order.field("code").metadata

    def reads(name: str) -> set[tuple[tuple[tuple[str, str], ...], str]]:
        return {
            (tuple(tuple(hop) for hop in hops), field)
            for hops, field in order.field(name).metadata["queryable"]["reads"]
        }

    assert reads("amount") == set()
    assert reads("label") == {((("customer", "demo.Customer"),), "last_name")}
    assert reads("buyer") == {((("customer", "demo.Customer"),), "full_name")}
    # The other entity's path is followed to where it ends.
    assert reads("buyer_home") == {
        ((("customer", "demo.Customer"),), "home"),
        ((("customer", "demo.Customer"), ("region", "demo.Region")), "title"),
    }


def test_text_joined_with_plus_is_not_askable(tmp_path: Path) -> None:
    """``code + '!'`` reads fine and means two things to two databases."""

    order = ORDER + (
        "  shout:\n"
        "    type: string\n"
        "    computed: {expression: \"code + '!'\"}\n"
    )

    compiled = compile_project(_project(tmp_path, order=order)).entity("demo.Order")

    assert "queryable" not in compiled.field("shout").metadata


def test_two_entities_calculating_from_each_other_do_not_hang_the_compiler(
    tmp_path: Path,
) -> None:
    """Neither end is stored anywhere, so neither can be asked about."""

    customer = CUSTOMER + (
        "  favourite:\n"
        "    type: reference\n"
        "    target: demo.Order\n"
        "    storage: favourite_id\n"
        "  echo:\n"
        "    type: string\n"
        "    computed: {expression: favourite.mirror}\n"
    )
    order = ORDER + (
        "  mirror:\n"
        "    type: string\n"
        "    computed: {expression: customer.echo}\n"
    )

    model = compile_project(_project(tmp_path, order=order, customer=customer))

    assert "queryable" not in model.entity("demo.Order").field("mirror").metadata
    assert "queryable" not in model.entity("demo.Customer").field("echo").metadata


# --- the cost -----------------------------------------------------------------


def test_a_page_loads_each_walked_entity_in_batches(tmp_path: Path) -> None:
    """Six orders, three fields walking to the customer and one beyond it:
    the customers are loaded for the page, not per row or per field."""

    model = compile_project(_project(tmp_path))
    repository = InMemoryRepository()
    _seed(repository)
    loads: list[str] = []
    original = repository.get_many

    def counting(entity: str, identities: Any, **kwargs: Any) -> Any:
        loads.append(entity)
        return original(entity, identities, **kwargs)

    repository.get_many = counting  # type: ignore[method-assign]

    RecordsService(model, repository).query_page(
        "demo.Order", QuerySpec(limit=50), _context()
    )

    counted = Counter(name for name in loads if name != "demo.Order")
    # One load of customers for the calculated fields and one for the
    # reference column's display names; regions once.
    assert counted == {"demo.Customer": 2, "demo.Region": 1}


# --- SQL Server ---------------------------------------------------------------


def test_calculated_queries_render_as_legal_sql_server(tmp_path: Path) -> None:
    from sqlalchemy.dialects import mssql

    model = compile_project(_project(tmp_path))
    repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
    try:
        records = RecordsService(model, repository)
        plan = records._relationship_plan(
            "demo.Order", _context(), operations=("list",)
        )

        def page(query: QuerySpec) -> str:
            return str(
                repository._query_statement(
                    "demo.Order", query, relationships=plan
                ).compile(dialect=mssql.dialect())
            ).upper()

        shares = page(
            QuerySpec(
                filters=(FilterCondition("band", "eq", "large"),),
                sort=(SortField("unit_share"), SortField("id")),
                after=(Decimal("10.0000"), 5),
                limit=10,
            )
        )
        flags = page(
            QuerySpec(
                filters=(FilterCondition("big", "eq", True),),
                sort=(SortField("big", True), SortField("id")),
                limit=10,
            )
        )
        buyers = str(
            repository._distinct_statement(
                "demo.Order", "buyer", relationships=plan
            ).compile(dialect=mssql.dialect())
        ).upper()
    finally:
        repository.dispose()

        from tide.data.sql_expressions import translate_expression

        def criteria(expression: str) -> str:
            order = model.entity("demo.Order")
            return str(
                translate_expression(
                    expression,
                    model=model,
                    entity=order,
                    columns=repository.table("demo.Order").c,
                    tables=repository._tables,
                ).compile(dialect=mssql.dialect())
            ).upper()

        conditions = [
            criteria("big"),
            criteria("not big"),
            criteria("big and band == 'large'"),
            criteria("iif(big, 1, 0) == 1"),
        ]

    assert "SELECT TOP" in shares
    # Where a condition is wanted, the yes/no value is compared, because a
    # value is not a condition to SQL Server.
    for condition in conditions:
        # `not` folds into the comparison: `!= 1`.
        assert "END = 1" in condition or "END != 1" in condition, condition
    # The database answers at the declared scale...
    assert "ROUND(" in shares and "NUMERIC(12, 4)" in shares
    # ...and a yes/no is a value SQL Server can order by, not a predicate.
    assert "CASE WHEN" in flags
    assert "GROUP BY TIDE_VALUES.TIDE_VALUE" in buyers
    assert "DEMO_CUSTOMER AS" in buyers


# --- the doors ----------------------------------------------------------------

TOKEN = "tide-development-token-that-is-long-enough"


def _api_app(tmp_path: Path, role: str = "operator") -> object:
    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app

    model = compile_project(_project(tmp_path))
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


def _rest(app: object, method: str, path: str, **kwargs: Any) -> Any:
    import asyncio

    import httpx

    async def exercise() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://testserver",
        ) as client:
            return await client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {TOKEN}"},
                **kwargs,
            )

    return asyncio.run(exercise())


def _browse(app: object) -> dict[str, Any]:
    manifest = _rest(app, "GET", "/api/v1/_tide/presentation").json()
    return dict(manifest["views"][VIEW])


def test_rest_sorts_and_filters_by_a_calculated_field(tmp_path: Path) -> None:
    app = _api_app(tmp_path)

    response = _rest(
        app,
        "POST",
        "/api/v1/orders/_query",
        json={
            "filters": [{"field": "band", "operator": "eq", "value": "large"}],
            "sort": [{"field": "amount", "descending": True}],
        },
    )

    assert response.status_code == 200, response.text
    assert [record["id"] for record in response.json()["records"]] == [2, 3, 5]


def test_the_manifest_offers_a_calculated_column_to_sort_and_filter(
    tmp_path: Path,
) -> None:
    browse = _browse(_api_app(tmp_path))

    for name in ASKABLE:
        assert name in browse["sortable_fields"], name
        assert name in browse["filterable_fields"], name
    assert "line_count" not in browse["sortable_fields"]
    assert "line_count" not in browse["filterable_fields"]


def test_the_manifest_offers_one_only_to_a_reader_who_may_ask(
    tmp_path: Path,
) -> None:
    clerk = _browse(_api_app(tmp_path, role="clerk"))
    packer = _browse(_api_app(tmp_path, role="packer"))

    for name in ("label", "buyer", "profit"):
        assert name not in clerk["sortable_fields"], name
    assert "buyer_home" in clerk["sortable_fields"]
    for name in ("label", "buyer", "buyer_home"):
        assert name not in packer["sortable_fields"], name
        assert name not in packer["filterable_fields"], name
    assert "amount" in packer["sortable_fields"]


def test_mcp_describes_a_calculated_field_as_queryable(tmp_path: Path) -> None:
    from tide.mcp.runtime import _field_schema

    order = compile_project(_project(tmp_path)).entity("demo.Order")

    assert _field_schema(order.field("amount")).query_operators
    assert _field_schema(order.field("band")).query_operators
    assert _field_schema(order.field("line_count")).query_operators == ()


def test_a_rule_checked_again_on_the_stored_row_may_not_read_one(
    tmp_path: Path,
) -> None:
    """A row policy and a lookup filter run in the query and then again on
    the row in hand, where nothing is calculated."""

    policies = POLICIES + (
        "- id: large_only\n"
        "  entity: demo.Order\n"
        "  operations: [list]\n"
        "  criteria: \"band == 'large'\"\n"
    )
    project = _project(tmp_path)
    (project / "security" / "policies.yaml").write_text(policies, encoding="utf-8")

    with pytest.raises(CompilationFailed) as failure:
        compile_project(project)

    messages = [
        diagnostic.message
        for diagnostic in failure.value.diagnostics
        if diagnostic.code == "TIDE297"
    ]
    assert len(messages) == 1
    assert "a row policy reads 'band'" in messages[0]


def test_a_lookup_filter_may_not_read_one_either(tmp_path: Path) -> None:
    order = ORDER.replace(
        "    storage: customer_id\n",
        "    storage: customer_id\n"
        "    lookup_filter: \"full_name != 'Nobody'\"\n",
    )

    with pytest.raises(CompilationFailed) as failure:
        compile_project(_project(tmp_path, order=order))

    codes = [diagnostic.code for diagnostic in failure.value.diagnostics]
    assert codes == ["TIDE297"]


# --- readiness ----------------------------------------------------------------


def test_readiness_translates_every_calculated_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A calculated field is an expression any grid may sort by, so one the
    translator cannot carry stops the server starting -- not the first
    person who clicks its column header."""

    import tide.data.sqlalchemy as adapter
    from tide.data.sql_expressions import QueryTranslationError

    model = compile_project(_project(tmp_path))
    repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
    repository.create_schema()
    real = adapter.translate_value
    seen: list[str] = []

    def refusing(expression: str, **arguments: Any) -> Any:
        seen.append(f"{arguments['entity'].name}.{expression}")
        if expression == "due":
            raise QueryTranslationError("calendars are out today")
        return real(expression, **arguments)

    monkeypatch.setattr(adapter, "translate_value", refusing)
    try:
        with pytest.raises(QueryTranslationError) as caught:
            repository.validate_query_support()
    finally:
        repository.dispose()

    assert "calculated field demo.Order.due" in str(caught.value)
    assert "demo.Customer.full_name" in seen
    assert "demo.Order.line_count" not in seen


def test_readiness_passes_for_the_fields_declared_here(tmp_path: Path) -> None:
    model = compile_project(_project(tmp_path))
    repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
    repository.create_schema()
    try:
        repository.validate_query_support()
    finally:
        repository.dispose()
