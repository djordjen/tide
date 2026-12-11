"""A picker narrowed by the record being edited (`$this` in a lookup filter).

XAF's ``DataSourceCriteria("Customer = '@This.Customer'")`` and
``DataSourceProperty("CourseType.HotelsApplicable")``, written once as a
``lookup_filter`` that reads the record through ``$this``: an invoice's
address among its customer's addresses, a course's hotel among the hotels a
link table names for its course type, and a seat's hotel among the hotels
of its course's type -- the course being edited, not the stored one.

The record is not on the server while it is being edited, so a picker sends
the values the filter reads (the edge travels by name, its values beside
it); the server walks what it was not handed, as the reader. The save asks
the same rule of a newly chosen row, and of a stored one whose record
changed under it (ruled 2026-12-11, "D2 A").
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterator

import pytest

from tide import compile_project
from tide.diagnostics import CompilationFailed
from tide.data import InMemoryRepository, QuerySpec, SQLAlchemyRepository, SortField
from tide.runtime import (
    Channel,
    InvalidQueryCursor,
    Principal,
    RequestContext,
)
from tide.runtime.errors import AuthorizationError, QueryFieldError, ValidationFailed
from tide.services import RecordsService

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: DependentLookups, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "views: {paths: [views]}\n"
    "security: {paths: [security]}\n"
)

POLICIES = (
    "permissions:\n"
    "- tp.all\n"
    "roles:\n"
    "  operator:\n"
    "    grants:\n"
    "    - tp.all\n"
)

ALL = (
    "permissions: {list: tp.all, read: tp.all, create: tp.all,"
    " update: tp.all, delete: tp.all}\n"
)

CUSTOMER = (
    "entity: tp.Customer\n"
    "display: name\n"
    "search_fields: [name]\n"
    "expose:\n"
    "  rest:\n"
    "    path: customers\n"
    "    operations: [list, get]\n"
    + ALL
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  name: {type: string, length: 60, required: true}\n"
)

ADDRESS = (
    "entity: tp.Address\n"
    "display: label\n"
    "search_fields: [label]\n"
    "expose:\n"
    "  rest:\n"
    "    path: addresses\n"
    "    operations: [list, get]\n"
    + ALL
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  label: {type: string, length: 60, required: true}\n"
    "  customer: {type: reference, target: tp.Customer, storage: customer_id}\n"
)

INVOICE = (
    "entity: tp.Invoice\n"
    "display: number\n"
    "expose:\n"
    "  tui: true\n"
    "  rest:\n"
    "    path: invoices\n"
    "    operations: [list, get, create, update]\n"
    + ALL
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  number: {type: string, length: 20, required: true}\n"
    "  customer:\n"
    "    type: reference\n"
    "    target: tp.Customer\n"
    "    storage: customer_id\n"
    "    lookup_view: tp.Customer.lookup\n"
    "  address:\n"
    "    type: reference\n"
    "    target: tp.Address\n"
    "    storage: address_id\n"
    "    lookup_view: tp.Address.lookup\n"
    "    lookup_filter: customer == $this.customer\n"
)

COURSE_TYPE = (
    "entity: tp.CourseType\n"
    "display: name\n"
    + ALL
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  name: {type: string, length: 60, required: true}\n"
)

HOTEL = (
    "entity: tp.Hotel\n"
    "display: name\n"
    "search_fields: [name]\n"
    "expose:\n"
    "  rest:\n"
    "    path: hotels\n"
    "    operations: [list, get]\n"
    + ALL
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  name: {type: string, length: 60, required: true}\n"
    "  active: {type: boolean, default: true}\n"
    "  links: {type: collection, target: tp.HotelCourseType, inverse: hotel}\n"
)

# XPO's many-to-many intermediate table, mapped as the entity it is.
LINK = (
    "entity: tp.HotelCourseType\n"
    + ALL
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  hotel: {type: reference, target: tp.Hotel, storage: hotel_id}\n"
    "  course_type: {type: reference, target: tp.CourseType, storage: course_type_id}\n"
)

COURSE = (
    "entity: tp.Course\n"
    "display: code\n"
    "expose:\n"
    "  tui: true\n"
    "  rest:\n"
    "    path: courses\n"
    "    operations: [list, get, create, update]\n"
    + ALL
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  code: {type: string, length: 20, required: true}\n"
    "  course_type: {type: reference, target: tp.CourseType, storage: course_type_id}\n"
    "  hotel:\n"
    "    type: reference\n"
    "    target: tp.Hotel\n"
    "    storage: hotel_id\n"
    "    lookup_filter: active == true and any(links, course_type == $this.course_type)\n"
    "  seats:\n"
    "    type: collection\n"
    "    target: tp.Seat\n"
    "    inverse: course\n"
    "    cascade: [create, update]\n"
    "    orphan_delete: true\n"
)

SEAT = (
    "entity: tp.Seat\n"
    + ALL
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  name: {type: string, length: 60, required: true}\n"
    "  course:\n"
    "    type: reference\n"
    "    target: tp.Course\n"
    "    storage: course_id\n"
    "    inverse: seats\n"
    "    required: true\n"
    "    on_delete: cascade\n"
    "  hotel:\n"
    "    type: reference\n"
    "    target: tp.Hotel\n"
    "    storage: hotel_id\n"
    "    lookup_filter: any(links, course_type == $this.course.course_type)\n"
)

VIEWS = {
    "views/customer-lookup.yaml": (
        "view: tp.Customer.lookup\n"
        "entity: tp.Customer\n"
        "kind: lookup\n"
        "columns: [name]\n"
        "search: [name]\n"
    ),
    "views/address-lookup.yaml": (
        "view: tp.Address.lookup\n"
        "entity: tp.Address\n"
        "kind: lookup\n"
        "columns: [label]\n"
        "search: [label]\n"
    ),
    "views/invoice-edit.yaml": (
        "view: tp.Invoice.edit\n"
        "entity: tp.Invoice\n"
        "kind: form\n"
        "layout:\n"
        "- group: Invoice\n"
        "  rows:\n"
        "  - - number\n"
        "  - - customer\n"
        "    - address\n"
        "fields:\n"
        "  customer: {editor: lookup}\n"
        "  address: {editor: lookup}\n"
    ),
    "views/invoice-browse.yaml": (
        "view: tp.Invoice.browse\n"
        "entity: tp.Invoice\n"
        "kind: browse\n"
        "columns: [number]\n"
    ),
    "views/course-edit.yaml": (
        "view: tp.Course.edit\n"
        "entity: tp.Course\n"
        "kind: form\n"
        "layout:\n"
        "- group: Course\n"
        "  rows:\n"
        "  - - code\n"
        "  - - course_type\n"
        "    - hotel\n"
        "- collection: seats\n"
        "  view: tp.Seat.inline_edit\n"
        "  actions: [add, apply, remove]\n"
    ),
    "views/seat-inline.yaml": (
        "view: tp.Seat.inline_edit\n"
        "entity: tp.Seat\n"
        "kind: inline_edit\n"
        "columns: [name, hotel]\n"
        "layout:\n"
        "- group: Seat\n"
        "  rows:\n"
        "  - - name\n"
        "    - hotel\n"
    ),
}

CUSTOMERS = [{"id": 1, "name": "Ana"}, {"id": 2, "name": "Bora"}]
ADDRESSES = [
    {"id": 1, "label": "Ana HQ", "customer": 1},
    {"id": 2, "label": "Ana depot", "customer": 1},
    {"id": 3, "label": "Bora HQ", "customer": 2},
    {"id": 4, "label": "Nobody's", "customer": None},
]
COURSE_TYPES = [{"id": 1, "name": "BRM"}, {"id": 2, "name": "ERM"}]
HOTELS = [
    {"id": 1, "name": "Alfa", "active": True},
    {"id": 2, "name": "Bravo", "active": True},
    {"id": 3, "name": "Coral", "active": False},
]
LINKS = [
    {"id": 1, "hotel": 1, "course_type": 1},
    {"id": 2, "hotel": 2, "course_type": 1},
    {"id": 3, "hotel": 2, "course_type": 2},
    {"id": 4, "hotel": 3, "course_type": 1},
]


def _project(tmp_path: Path, **replacements: str) -> Path:
    project = tmp_path / "dependent-lookups"
    files = {
        "tide.yaml": MANIFEST,
        "security/policies.yaml": POLICIES,
        "models/customer.yaml": CUSTOMER,
        "models/address.yaml": ADDRESS,
        "models/invoice.yaml": INVOICE,
        "models/course_type.yaml": COURSE_TYPE,
        "models/hotel.yaml": HOTEL,
        "models/link.yaml": LINK,
        "models/course.yaml": COURSE,
        "models/seat.yaml": SEAT,
    }
    files.update(VIEWS)
    files.update(replacements)
    for relative, text in files.items():
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _context() -> RequestContext:
    return RequestContext(
        Principal("tests:operator", roles=frozenset({"operator"})),
        channel=Channel.REST,
        correlation_id="dependent-lookups",
    )


def _seed(repository: InMemoryRepository | SQLAlchemyRepository) -> None:
    repository.seed("tp.Customer", CUSTOMERS)
    repository.seed("tp.Address", ADDRESSES)
    repository.seed("tp.CourseType", COURSE_TYPES)
    repository.seed("tp.Hotel", HOTELS)
    repository.seed("tp.HotelCourseType", LINKS)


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


def _offered(
    records: RecordsService,
    target: str,
    edge: tuple[str, str],
    this: dict[str, Any],
    **query: Any,
) -> list[Any]:
    page = records.query_page(
        target,
        QuerySpec(
            lookup_source=edge,
            lookup_this=tuple(this.items()),
            sort=(SortField("id"),),
            **query,
        ),
        _context(),
    )
    return [record["id"] for record in page.records]


def _codes(error: CompilationFailed) -> list[tuple[str, str]]:
    return [(item.code, item.message) for item in error.diagnostics]


# --- the declaration ---------------------------------------------------------


def test_the_compiler_names_what_each_filter_reads_of_the_record(
    tmp_path: Path,
) -> None:
    model = compile_project(_project(tmp_path))

    def reads(entity: str, field: str) -> Any:
        return model.entity(entity).field(field).metadata.get("lookup_this")

    assert reads("tp.Invoice", "address") == ("customer",)
    assert reads("tp.Course", "hotel") == ("course_type",)
    assert reads("tp.Seat", "hotel") == ("course.course_type",)


@pytest.mark.parametrize(
    ("lookup_filter", "expected"),
    (
        ("customer == $this.missing", "unknown field path 'missing'"),
        ("customer == $this", "$this names the record"),
        ("customer == $this.number.size", "is not a relationship"),
        ("label == $this.customer.name and customer == $this.customer", None),
    ),
)
def test_this_paths_are_checked_against_the_record(
    tmp_path: Path, lookup_filter: str, expected: str | None
) -> None:
    invoice = INVOICE.replace(
        "lookup_filter: customer == $this.customer",
        f"lookup_filter: {lookup_filter}",
    )
    project = _project(tmp_path, **{"models/invoice.yaml": invoice})
    if expected is None:
        model = compile_project(project)
        assert model.entity("tp.Invoice").field("address").metadata[
            "lookup_this"
        ] == ("customer", "customer.name")
        return
    with pytest.raises(CompilationFailed) as raised:
        compile_project(project)
    assert any(expected in message for _code, message in _codes(raised.value))


def test_this_reads_a_collection_or_a_calculation_nowhere(tmp_path: Path) -> None:
    course = COURSE.replace(
        "lookup_filter: active == true and any(links, course_type == $this.course_type)",
        "lookup_filter: active == true and $this.seats == null",
    )
    with pytest.raises(CompilationFailed) as raised:
        compile_project(_project(tmp_path / "collection", **{"models/course.yaml": course}))
    assert any(
        "$this reads one value" in message for _code, message in _codes(raised.value)
    )

    # A picker hands over what the record holds; a calculated value is
    # worked out from it, and never travels.
    invoice = INVOICE.replace(
        "lookup_filter: customer == $this.customer",
        "lookup_filter: label == $this.tag",
    ) + (
        "  tag:\n"
        "    type: string\n"
        "    computed:\n"
        "      expression: number\n"
        "      materialization: virtual\n"
    )
    with pytest.raises(CompilationFailed) as raised:
        compile_project(
            _project(tmp_path / "calculation", **{"models/invoice.yaml": invoice})
        )
    assert ("TIDE306", "$this reads stored values: 'tag' is calculated") in _codes(
        raised.value
    )


def test_this_means_nothing_outside_a_lookup_filter(tmp_path: Path) -> None:
    invoice = INVOICE + (
        "validations:\n"
        "- id: same_customer\n"
        "  assert: customer == $this.customer\n"
        "  message: no\n"
    )
    with pytest.raises(CompilationFailed) as raised:
        compile_project(_project(tmp_path, **{"models/invoice.yaml": invoice}))
    assert ("TIDE304", "unknown parameter $this") in _codes(raised.value)


@pytest.mark.parametrize(
    ("fold", "expected"),
    (
        # The condition reads the folded rows' own values.
        ("any(links, course_type.name == 'BRM')", "reads the folded rows' own fields"),
        ("any(name, course_type == $this.course_type)", "folds a collection of"),
        ("count(links, course_type == $this.course_type) > 0", "count takes one"),
        ("any(links, course_type)", "condition must be boolean"),
    ),
)
def test_a_filtered_any_folds_the_target_s_own_rows(
    tmp_path: Path, fold: str, expected: str
) -> None:
    course = COURSE.replace(
        "lookup_filter: active == true and any(links, course_type == $this.course_type)",
        f'lookup_filter: "{fold}"',
    )
    with pytest.raises(CompilationFailed) as raised:
        compile_project(_project(tmp_path, **{"models/course.yaml": course}))
    assert any(expected in message for _code, message in _codes(raised.value)), _codes(
        raised.value
    )


def test_a_filtered_any_is_a_lookup_filter_s_alone(tmp_path: Path) -> None:
    hotel = HOTEL + (
        "validations:\n"
        "- id: linked\n"
        "  assert: any(links, course_type != null)\n"
        "  message: link it\n"
    )
    with pytest.raises(CompilationFailed) as raised:
        compile_project(_project(tmp_path, **{"models/hotel.yaml": hotel}))
    assert any(
        "any(collection, condition) is read in a lookup_filter only" in message
        for _code, message in _codes(raised.value)
    )


# --- pickers narrow, on both repositories -------------------------------------


@pytest.mark.parametrize(
    ("customer", "expected"),
    ((1, [1, 2]), (2, [3]), (None, [4])),
)
def test_an_address_is_offered_among_the_invoice_customer_s(
    records: RecordsService, customer: Any, expected: list[int]
) -> None:
    # A customer not chosen yet asks `customer == null`, as XAF's '@This'
    # does: the addresses that name no customer.
    assert (
        _offered(records, "tp.Address", ("tp.Invoice", "address"), {"customer": customer})
        == expected
    )


@pytest.mark.parametrize(
    ("course_type", "expected"),
    ((1, [1, 2]), (2, [2]), (None, [])),
)
def test_a_hotel_is_offered_through_the_link_table(
    records: RecordsService, course_type: Any, expected: list[int]
) -> None:
    assert (
        _offered(
            records, "tp.Hotel", ("tp.Course", "hotel"), {"course_type": course_type}
        )
        == expected
    )


def test_the_server_walks_what_it_was_not_handed(records: RecordsService) -> None:
    course = _create(records, "tp.Course", code="C-1", course_type=2, hotel=2)
    edge = ("tp.Seat", "hotel")

    # A line in its course's form hands over the course type it holds...
    assert _offered(records, "tp.Hotel", edge, {"course.course_type": 1}) == [1, 2, 3]
    # ...a seat edited on its own hands over the stored course, walked here.
    assert _offered(records, "tp.Hotel", edge, {"course": course["id"]}) == [2]


@pytest.mark.parametrize(
    ("this", "expected"),
    (
        ({}, "needs $this.customer"),
        ({"customer": 1, "number": "x"}, "does not read $this.number"),
        ({"customer": "2"}, "$this.customer does not hold a value of type integer"),
    ),
)
def test_a_picker_hands_over_exactly_what_the_filter_reads(
    records: RecordsService, this: dict[str, Any], expected: str
) -> None:
    with pytest.raises(QueryFieldError, match=expected.replace("$", r"\$")):
        _offered(records, "tp.Address", ("tp.Invoice", "address"), this)


def test_an_edge_reading_nothing_of_the_record_takes_nothing(
    records: RecordsService,
) -> None:
    with pytest.raises(QueryFieldError, match="reads nothing of the record"):
        _offered(records, "tp.Customer", ("tp.Invoice", "customer"), {"id": 1})


def test_a_cursor_keeps_the_values_it_was_asked_with(records: RecordsService) -> None:
    context = _context()
    edge = ("tp.Address", ("tp.Invoice", "address"))
    first = records.query_page(
        "tp.Address",
        QuerySpec(
            lookup_source=edge[1],
            lookup_this=(("customer", 1),),
            sort=(SortField("id"),),
            limit=1,
        ),
        context,
    )
    assert [record["id"] for record in first.records] == [1]
    assert first.next_cursor is not None
    second = records.query_page(
        "tp.Address",
        QuerySpec(
            lookup_source=edge[1],
            lookup_this=(("customer", 1),),
            sort=(SortField("id"),),
            limit=1,
            cursor=first.next_cursor,
        ),
        context,
    )
    assert [record["id"] for record in second.records] == [2]
    with pytest.raises(InvalidQueryCursor):
        records.query_page(
            "tp.Address",
            QuerySpec(
                lookup_source=edge[1],
                lookup_this=(("customer", 2),),
                sort=(SortField("id"),),
                limit=1,
                cursor=first.next_cursor,
            ),
            context,
        )


def test_lookup_records_threads_the_values(records: RecordsService) -> None:
    found = records.lookup_records(
        "tp.Address",
        ("label",),
        "HQ",
        _context(),
        source=("tp.Invoice", "address"),
        this=(("customer", 2),),
    )
    assert [record["id"] for record in found] == [3]


# --- the save asks the same question (D2 A) ----------------------------------


def _create(records: RecordsService, entity: str, **values: Any) -> dict[str, Any]:
    context = _context()
    return records.commit(records.create(entity, context, values), context)


def _edit(
    records: RecordsService, entity: str, identity: Any, **changes: Any
) -> dict[str, Any]:
    context = _context()
    edit = records.begin_edit(entity, identity, context)
    for name, value in changes.items():
        edit.set(name, value)
    return records.commit(edit, context)


def _refused(error: ValidationFailed) -> list[tuple[str, str, tuple[str, ...]]]:
    return [(issue.rule, issue.message, issue.fields) for issue in error.issues]


def test_a_newly_chosen_row_outside_the_record_s_choices_is_refused(
    records: RecordsService,
) -> None:
    with pytest.raises(ValidationFailed) as raised:
        _create(records, "tp.Invoice", number="I-1", customer=1, address=3)
    assert [rule for rule, _, _ in _refused(raised.value)] == ["lookup_filter"]
    created = _create(records, "tp.Invoice", number="I-1", customer=1, address=2)
    assert created["address"] == 2


def test_a_stored_choice_is_judged_again_when_its_record_changes_under_it(
    records: RecordsService,
) -> None:
    invoice = _create(records, "tp.Invoice", number="I-1", customer=1, address=1)

    with pytest.raises(ValidationFailed) as raised:
        _edit(records, "tp.Invoice", invoice["id"], customer=2)
    assert _refused(raised.value) == [
        (
            "lookup_filter",
            "address no longer fits its lookup filter now that customer changed",
            ("address",),
        )
    ]
    moved = _edit(records, "tp.Invoice", invoice["id"], customer=2, address=3)
    assert (moved["customer"], moved["address"]) == (2, 3)


def test_a_stored_mismatch_nobody_touches_is_left_alone(
    records: RecordsService,
) -> None:
    # A row XAF wrote: Bora's invoice to Ana's address. Editing its number
    # changes neither the address nor what its filter reads.
    records.repository.seed(
        "tp.Invoice", [{"id": 9, "number": "I-9", "customer": 2, "address": 1}]
    )
    edited = _edit(records, "tp.Invoice", 9, number="I-9b")
    assert (edited["customer"], edited["address"]) == (2, 1)


def test_a_course_s_hotel_follows_the_link_table_at_the_save(
    records: RecordsService,
) -> None:
    with pytest.raises(ValidationFailed):
        # Alfa is linked to BRM only.
        _create(records, "tp.Course", code="C-1", course_type=2, hotel=1)
    course = _create(records, "tp.Course", code="C-1", course_type=1, hotel=1)
    with pytest.raises(ValidationFailed) as raised:
        _edit(records, "tp.Course", course["id"], course_type=2)
    assert [rule for rule, _, _ in _refused(raised.value)] == ["lookup_filter"]
    # Bravo carries both types: changing the type keeps it eligible.
    _edit(records, "tp.Course", course["id"], hotel=2)
    _edit(records, "tp.Course", course["id"], course_type=2)


def test_a_line_reads_its_course_as_edited(records: RecordsService) -> None:
    course = _create(
        records,
        "tp.Course",
        code="C-1",
        course_type=1,
        hotel=2,
        seats=[{"name": "Seat 1", "hotel": 1}],
    )
    seat = course["seats"][0]

    with pytest.raises(ValidationFailed) as raised:
        # The seat is untouched; its course's type is what changed.
        _edit(records, "tp.Course", course["id"], course_type=2)
    assert [(rule, fields) for rule, _, fields in _refused(raised.value)] == [
        ("lookup_filter", ("hotel",))
    ]

    _edit(
        records,
        "tp.Course",
        course["id"],
        course_type=2,
        seats=[{**seat, "hotel": 2}],
    )



def test_a_reader_is_not_walked_through_what_it_may_not_read(
    tmp_path: Path,
) -> None:
    # The server walks the rest of a path as the reader. A clerk who may
    # not read a course's type is not offered hotels by it: answering
    # would tell them which type the course has.
    policies = (
        "permissions:\n"
        "- tp.all\n"
        "- tp.types\n"
        "roles:\n"
        "  operator:\n"
        "    grants:\n"
        "    - tp.all\n"
        "    - tp.types\n"
        "  clerk:\n"
        "    grants:\n"
        "    - tp.all\n"
        "field_policies:\n"
        "- entity: tp.Course\n"
        "  field: course_type\n"
        "  read: tp.types\n"
    )
    model = compile_project(
        _project(tmp_path, **{"security/policies.yaml": policies})
    )
    repository = InMemoryRepository()
    _seed(repository)
    repository.seed(
        "tp.Course",
        [{"id": 1, "code": "C-1", "course_type": 2, "hotel": None, "seats": []}],
    )
    records = RecordsService(model, repository)

    def offered(role: str) -> list[int]:
        context = RequestContext(Principal(f"{role}:1", roles=frozenset({role})))
        page = records.query_page(
            "tp.Hotel",
            QuerySpec(
                lookup_source=("tp.Seat", "hotel"),
                lookup_this=(("course", 1),),
                sort=(SortField("id"),),
            ),
            context,
        )
        return [row["id"] for row in page.records]

    assert offered("operator") == [2]
    with pytest.raises(AuthorizationError, match=r"\$this\.course\.course_type"):
        offered("clerk")

# --- the doors: REST, the manifest, the remote terminal ----------------------

TOKEN = "tide-development-token-that-is-long-enough"


def _api_app(tmp_path: Path, **replacements: str) -> tuple[Any, Any]:
    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app

    model = compile_project(_project(tmp_path, **replacements))
    repository = InMemoryRepository()
    _seed(repository)
    return model, build_fastapi_app(
        model,
        RecordsService(model, repository),
        DevelopmentTokenAuthenticator(
            TOKEN, Principal("api:test", roles=frozenset({"operator"}))
        ),
    )


def _rest(app: Any, method: str, path: str, **kwargs: Any) -> Any:
    import asyncio

    import httpx

    async def exercise() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            return await client.request(
                method, path, headers={"Authorization": f"Bearer {TOKEN}"}, **kwargs
            )

    return asyncio.run(exercise())


def _rest_offered(app: Any, path: str, source: dict[str, Any]) -> Any:
    return _rest(
        app,
        "POST",
        f"/api/v1/{path}/_query",
        json={"lookup_source": source, "sort": [{"field": "id"}]},
    )


def test_rest_narrows_by_the_values_beside_the_edge(tmp_path: Path) -> None:
    _model, app = _api_app(tmp_path)
    edge = {"entity": "tp.Invoice", "field": "address"}

    for this, expected in (({"customer": 2}, [3]), ({"customer": 1}, [1, 2])):
        response = _rest_offered(app, "addresses", {**edge, "this": this})
        assert response.status_code == 200, response.text
        assert [row["id"] for row in response.json()["records"]] == expected

    hotels = _rest_offered(
        app,
        "hotels",
        {"entity": "tp.Course", "field": "hotel", "this": {"course_type": 2}},
    )
    assert [row["id"] for row in hotels.json()["records"]] == [2]


@pytest.mark.parametrize(
    ("this", "expected"),
    (
        (None, "needs $this.customer"),
        ({"customer": "Ana"}, "$this.customer does not hold"),
        ({"number": "x", "customer": 1}, "does not read $this.number"),
    ),
)
def test_rest_refuses_a_picker_that_hands_over_the_wrong_values(
    tmp_path: Path, this: dict[str, Any] | None, expected: str
) -> None:
    _model, app = _api_app(tmp_path)
    source: dict[str, Any] = {"entity": "tp.Invoice", "field": "address"}
    if this is not None:
        source["this"] = this
    response = _rest_offered(app, "addresses", source)
    assert response.status_code == 400
    assert expected in response.text


def test_the_manifest_lists_what_a_filter_reads_of_the_record(
    tmp_path: Path,
) -> None:
    _model, app = _api_app(
        tmp_path, **{"views/course-browse.yaml": COURSE_BROWSE}
    )
    response = _rest(app, "GET", "/api/v1/_tide/presentation")
    assert response.status_code == 200

    lookups: dict[tuple[str, str], dict[str, Any]] = {}

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if "owner_entity" in node and "query_path" in node:
                lookups[(node["owner_entity"], node["field"])] = node
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(response.json())
    seats = [
        section
        for form in response.json()["forms"].values()
        for section in form["sections"]
        if section.get("kind") == "collection" and section.get("name") == "seats"
    ]
    # A line whose picker reads through its owner says which field that is.
    assert [section["owner_field"] for section in seats] == ["course"]
    address = lookups[("tp.Invoice", "address")]
    # The source is still the bare edge a client echoes; what to hand
    # over beside it is listed apart.
    assert address["source"] == {"entity": "tp.Invoice", "field": "address"}
    assert address["this"] == ["customer"]
    assert lookups[("tp.Invoice", "customer")].get("this") is None


def test_the_remote_terminal_forwards_the_values_beside_the_edge(
    tmp_path: Path,
) -> None:
    import asyncio
    import json
    from concurrent.futures import ThreadPoolExecutor

    import httpx

    from tide.api.client import TideApiClient
    from tide.api.remote import RemoteRecordsService

    model, app = _api_app(tmp_path)
    base_url = "http://127.0.0.1"
    bodies: list[dict[str, Any]] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/_query"):
            bodies.append(json.loads(request.content.decode("utf-8")))

        async def send() -> httpx.Response:
            async with httpx.AsyncClient(
                base_url=base_url, transport=httpx.ASGITransport(app=app)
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
        found = remote.lookup_records(
            "tp.Address",
            ("label",),
            "",
            context,
            source=("tp.Invoice", "address"),
            this=(("customer", 1),),
        )
        assert [record["id"] for record in found] == [1, 2]
        remote.lookup_records("tp.Address", ("label",), "", context)

    assert bodies[0]["lookup_source"] == {
        "entity": "tp.Invoice",
        "field": "address",
        "this": {"customer": 1},
    }
    # A query that names no edge is what the client always sent.
    assert "lookup_source" not in bodies[1]


# --- the doors: the terminal --------------------------------------------------

COURSE_BROWSE = (
    "view: tp.Course.browse\n"
    "entity: tp.Course\n"
    "kind: browse\n"
    "columns: [code]\n"
)


def _tui_app(tmp_path: Path, *, courses: bool) -> Any:
    from tide.tui import TideApp

    replacements = {"views/invoice-browse.yaml": COURSE_BROWSE} if courses else {}
    model = compile_project(_project(tmp_path, **replacements))
    repository = InMemoryRepository()
    _seed(repository)
    # Bravo (2) is linked to both course types: it stays the value while
    # the choices around it change.
    repository.seed(
        "tp.Course",
        [
            {
                "id": 1,
                "code": "C-1",
                "course_type": 1,
                "hotel": 2,
                "seats": [{"id": 1, "name": "Window", "course": 1, "hotel": 1}],
            }
        ],
    )
    repository.seed(
        "tp.Invoice", [{"id": 1, "number": "I-1", "customer": 2, "address": 3}]
    )
    records = RecordsService(model, repository)
    context = RequestContext(
        Principal("tui:test", roles=frozenset({"operator"})),
        channel=Channel.TUI,
        correlation_id="dependent-lookups-tui",
    )
    return TideApp(model, records, context)


async def _open_first(app: Any, pilot: Any, ready: str) -> None:
    from textual_support import wait_until

    from tide.tui.form import RecordEditScreen

    await pilot.pause()
    await wait_until(
        pilot, lambda: bool(app.screen.query("#records")), description="the browse"
    )
    app.open_record(1)
    await wait_until(
        pilot,
        lambda: isinstance(app.screen, RecordEditScreen)
        and bool(app.screen.query(ready)),
        description="the form",
    )


def test_the_terminal_offers_the_hotels_of_the_course_type_as_edited(
    tmp_path: Path,
) -> None:
    import asyncio

    from textual.widgets import Select

    from textual_support import wait_until

    app = _tui_app(tmp_path, courses=True)

    async def exercise() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            await _open_first(app, pilot, "#field-hotel")
            hotel = app.screen.query_one("#field-hotel", Select)

            seat_hotel = app.screen.query_one("#line-seats--hotel", Select)

            def offered(select: Select[Any]) -> set[Any]:
                return {
                    value
                    for _label, value in select._options
                    if value is not Select.NULL
                }

            # BRM: Alfa and Bravo; Coral is retired, but a seat's filter
            # does not ask whether a hotel is active.
            assert offered(hotel) == {1, 2}
            assert offered(seat_hotel) == {1, 2, 3}
            app.screen.query_one("#field-course_type", Select).value = 2
            # The seat reads the course as this form holds it, unsaved:
            # Coral leaves, and Alfa -- the seat's own choice, no longer
            # an ERM hotel -- stays only because it is the value.
            await wait_until(
                pilot,
                lambda: offered(hotel) == {2} and offered(seat_hotel) == {1, 2},
                description="the ERM hotels",
            )
            # The choices stand; the save is what asks again.
            assert hotel.value == 2
            assert seat_hotel.value == 1

    asyncio.run(exercise())


def test_the_terminal_lookup_dialog_offers_the_customer_s_addresses(
    tmp_path: Path,
) -> None:
    import asyncio

    from textual.widgets import DataTable

    from textual_support import wait_until

    from tide.tui.lookup import LookupField, LookupScreen

    app = _tui_app(tmp_path, courses=False)

    async def exercise() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            await _open_first(app, pilot, "#field-address")
            editor = app.screen.query_one("#field-address", LookupField)
            editor.focus()
            await pilot.press("space")

            def listed() -> bool:
                screen = app.screen
                if not isinstance(screen, LookupScreen):
                    return False
                tables = screen.query("#lookup-results")
                return bool(tables) and tables.first(DataTable).row_count > 0

            await wait_until(pilot, listed, description="the customer's addresses")
            results = app.screen.query_one("#lookup-results", DataTable)
            labels = {
                str(results.get_row_at(index)[0]) for index in range(results.row_count)
            }
            assert labels == {"Bora HQ"}

    asyncio.run(exercise())
