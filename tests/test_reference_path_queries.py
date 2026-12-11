"""A column that walks references can be sorted and filtered.

`course.course_type.name` declared as a virtual computed field is an ordinary
field to every surface -- a column, a label, a value on the record. What it
could not do was take part in a query: a field that is not stored was refused
for sorting and filtering alike. A bare reference path translates exactly, so
those fields now sort, filter, page and enumerate like stored ones, in both
repositories, under the same read rules as the rows they pass through.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest

from tide import compile_project
from tide.data import (
    FilterCondition,
    InMemoryRepository,
    QuerySpec,
    SQLAlchemyRepository,
    SortField,
)
from tide.runtime import AuthorizationError, Channel, Principal, RequestContext
from tide.services import RecordsService

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: Paths, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "views: {paths: [views]}\n"
    "security: {paths: [security]}\n"
)

# The operator may read everything. The clerk may read participants but
# not their surname (a field policy). The outsider may read attendances and
# holds no permission on the participant entity at all.
POLICIES = (
    "permissions:\n"
    "- demo.all\n"
    "- demo.names\n"
    "- demo.people\n"
    "roles:\n"
    "  operator:\n"
    "    grants:\n"
    "    - demo.all\n"
    "    - demo.names\n"
    "    - demo.people\n"
    "  clerk:\n"
    "    grants:\n"
    "    - demo.all\n"
    "    - demo.people\n"
    "  outsider:\n"
    "    grants:\n"
    "    - demo.all\n"
    "    - demo.names\n"
    "field_policies:\n"
    "- entity: demo.Participant\n"
    "  field: last_name\n"
    "  read: demo.names\n"
)

PERMISSIONS = (
    "permissions: {list: demo.all, read: demo.all, create: demo.all,"
    " update: demo.all, delete: demo.all}\n"
)

COURSE_TYPE = (
    "entity: demo.CourseType\n"
    "display: name\n"
    + PERMISSIONS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  name: {type: string, length: 40, required: true}\n"
)

COURSE = (
    "entity: demo.Course\n"
    "display: code\n"
    "soft_delete: {field: gc_record}\n"
    + PERMISSIONS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  code: {type: string, length: 20, required: true}\n"
    "  gc_record: {type: integer, readonly: true, write: system}\n"
    "  course_type:\n"
    "    type: reference\n"
    "    target: demo.CourseType\n"
    "    storage: course_type_id\n"
)

PARTICIPANT = (
    "entity: demo.Participant\n"
    "display: last_name\n"
    "permissions: {list: demo.people, read: demo.people}\n"
    "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  last_name: {type: string, length: 40, required: true}\n"
)

ATTENDANCE = (
    "entity: demo.Attendance\n"
    "display: note\n"
    "expose:\n"
    "  tui: true\n"
    "  rest:\n"
    "    path: attendances\n"
    "    operations: [list, get]\n"
    + PERMISSIONS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  note: {type: string, length: 40, required: true}\n"
    "  fee: {type: decimal, precision: 10, scale: 2}\n"
    "  participant:\n"
    "    type: reference\n"
    "    target: demo.Participant\n"
    "    storage: participant_id\n"
    "  course:\n"
    "    type: reference\n"
    "    target: demo.Course\n"
    "    storage: course_id\n"
    "  participant_name:\n"
    "    type: string\n"
    "    computed: {expression: participant.last_name, materialization: virtual}\n"
    "  course_type_name:\n"
    "    type: string\n"
    "    computed: {expression: course.course_type.name, materialization: virtual}\n"
    # Arithmetic over the row's own column: askable like a path is.
    "  double_fee:\n"
    "    type: decimal\n"
    "    precision: 10\n"
    "    scale: 2\n"
    "    computed: {expression: fee * 2, materialization: virtual}\n"
)

ATTENDANCE_BROWSE = (
    "view: demo.Attendance.browse\n"
    "entity: demo.Attendance\n"
    "kind: browse\n"
    "columns: [note, participant_name, course_type_name, double_fee]\n"
)

COURSE_TYPES = [
    {"id": 1, "name": "Basic"},
    {"id": 2, "name": "Advanced"},
]

COURSES = [
    {"id": 1, "code": "NAV", "course_type": 1, "gc_record": None},
    {"id": 2, "code": "ENG", "course_type": 2, "gc_record": None},
    {"id": 3, "code": "OLD", "course_type": 2, "gc_record": 4242},
    {"id": 4, "code": "FREE", "course_type": None, "gc_record": None},
]

PARTICIPANTS = [
    {"id": 1, "last_name": "Zoric"},
    {"id": 2, "last_name": "Antic"},
    {"id": 3, "last_name": "Markovic"},
]

ATTENDANCES = [
    {"id": 1, "note": "a1", "participant": 1, "course": 1},  # Zoric, Basic
    {"id": 2, "note": "a2", "participant": 2, "course": 2},  # Antic, Advanced
    {"id": 3, "note": "a3", "participant": 3, "course": 1},  # Markovic, Basic
    {"id": 4, "note": "a4", "participant": 2, "course": 4},  # Antic, no type
    {"id": 5, "note": "a5", "participant": None, "course": 3},  # nobody, deleted course
]


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "paths"
    for relative, text in (
        ("tide.yaml", MANIFEST),
        ("security/policies.yaml", POLICIES),
        ("models/course_type.yaml", COURSE_TYPE),
        ("models/course.yaml", COURSE),
        ("models/participant.yaml", PARTICIPANT),
        ("models/attendance.yaml", ATTENDANCE),
        ("views/attendance-browse.yaml", ATTENDANCE_BROWSE),
    ):
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _context(role: str = "operator") -> RequestContext:
    return RequestContext(
        Principal(f"tests:{role}", roles=frozenset({role})),
        channel=Channel.REST,
        correlation_id="paths",
    )


Runtime = tuple[RecordsService, RequestContext]


@pytest.fixture(params=("memory", "sql"))
def runtime(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Runtime]:
    model = compile_project(_project(tmp_path))
    if request.param == "memory":
        repository: InMemoryRepository | SQLAlchemyRepository = InMemoryRepository()
    else:
        repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        repository.create_schema()
    repository.seed("demo.CourseType", COURSE_TYPES)
    repository.seed("demo.Course", COURSES)
    repository.seed("demo.Participant", PARTICIPANTS)
    repository.seed("demo.Attendance", ATTENDANCES)
    yield RecordsService(model, repository), _context()
    if isinstance(repository, SQLAlchemyRepository):
        repository.dispose()


def _notes(records: list[dict]) -> list[str]:
    return [record["note"] for record in records]


# --- the value on the record --------------------------------------------------


def test_the_record_carries_what_the_path_reaches(runtime: Runtime) -> None:
    records, context = runtime

    rows = {
        row["note"]: (row["participant_name"], row["course_type_name"])
        for row in records.query(
            "demo.Attendance", QuerySpec(sort=(SortField("id"),)), context
        )
    }

    assert rows["a1"] == ("Zoric", "Basic")
    assert rows["a2"] == ("Antic", "Advanced")
    assert rows["a4"] == ("Antic", None)
    # A deleted course is gone, so a path through it reaches nothing.
    assert rows["a5"] == (None, None)


# --- sorting ------------------------------------------------------------------


def test_a_path_field_sorts(runtime: Runtime) -> None:
    records, context = runtime

    ascending = records.query(
        "demo.Attendance",
        QuerySpec(sort=(SortField("participant_name"), SortField("id"))),
        context,
    )
    assert _notes(ascending) == ["a2", "a4", "a3", "a1", "a5"]

    descending = records.query(
        "demo.Attendance",
        QuerySpec(
            sort=(SortField("course_type_name", descending=True), SortField("id"))
        ),
        context,
    )
    # Descending is the exact reverse, so the rows with nothing to show
    # lead -- the rule every stored column already follows.
    assert _notes(descending) == ["a4", "a5", "a1", "a3", "a2"]


def test_a_path_sort_pages_without_skipping_or_repeating(runtime: Runtime) -> None:
    records, context = runtime
    sort = (SortField("participant_name"),)

    seen: list[str] = []
    cursor = None
    for _ in range(5):
        page = records.query_page(
            "demo.Attendance",
            QuerySpec(sort=sort, limit=2, cursor=cursor),
            context,
        )
        seen.extend(_notes(list(page.records)))
        cursor = page.next_cursor
        if cursor is None:
            break

    assert sorted(seen) == ["a1", "a2", "a3", "a4", "a5"]
    assert len(seen) == 5
    names = [
        name
        for name in (
            {"a1": "Zoric", "a2": "Antic", "a3": "Markovic", "a4": "Antic"}.get(note)
            for note in seen
        )
        if name is not None
    ]
    assert names == sorted(names)


# --- filtering ----------------------------------------------------------------


def test_a_path_field_filters(runtime: Runtime) -> None:
    records, context = runtime

    def filtered(*conditions: FilterCondition) -> list[str]:
        return _notes(
            records.query(
                "demo.Attendance",
                QuerySpec(filters=conditions, sort=(SortField("id"),)),
                context,
            )
        )

    assert filtered(FilterCondition("course_type_name", "eq", "Basic")) == ["a1", "a3"]
    assert filtered(FilterCondition("participant_name", "icontains", "IC")) == [
        "a1",
        "a2",
        "a3",
        "a4",
    ]
    assert filtered(FilterCondition("participant_name", "icontains", "anti")) == [
        "a2",
        "a4",
    ]
    assert filtered(FilterCondition("course_type_name", "eq", None)) == ["a4", "a5"]
    assert filtered(
        FilterCondition("course_type_name", "in", ("Advanced", None))
    ) == ["a2", "a4", "a5"]
    assert filtered(
        FilterCondition("course_type_name", "eq", "Basic"),
        FilterCondition("participant_name", "gt", "N"),
    ) == ["a1"]


def test_a_path_field_enumerates_its_values(runtime: Runtime) -> None:
    records, context = runtime

    distinct = records.distinct_values(
        "demo.Attendance", "course_type_name", (), context
    )

    assert [value for value, _display in distinct.values] == [
        "Advanced",
        "Basic",
        None,
    ]


def test_summaries_follow_a_path_filter(runtime: Runtime) -> None:
    from tide.data import SummaryRequest

    records, context = runtime

    page = records.query_page(
        "demo.Attendance",
        QuerySpec(
            filters=(FilterCondition("course_type_name", "eq", "Basic"),),
            summaries=(SummaryRequest("id", "count"),),
        ),
        context,
    )

    assert page.summaries is not None
    assert page.summaries[0][1] == 2


# --- what stays refused -------------------------------------------------------


def test_an_expression_is_askable_and_a_path_is_counted(
    runtime: Runtime,
) -> None:
    """A path was the first calculated field a query could ask about; an
    expression over the row's own columns is one now too."""

    records, context = runtime

    assert len(
        records.query(
            "demo.Attendance", QuerySpec(sort=(SortField("double_fee"),)), context
        )
    ) == len(ATTENDANCES)
    # Nobody was charged a fee, so nothing is more than one.
    assert records.query(
        "demo.Attendance",
        QuerySpec(filters=(FilterCondition("double_fee", "gt", 1),)),
        context,
    ) == []
    # Sorted and filtered, a path is summarized too: the count is of the
    # names a person reads.
    from tide.data import SummaryRequest

    page = records.query_page(
        "demo.Attendance",
        QuerySpec(summaries=(SummaryRequest("course_type_name", "count"),)),
        context,
    )
    shown = records.query("demo.Attendance", QuerySpec(limit=500), context)
    # a4's course has no type and a5's course is deleted: three of five.
    assert sum(record["course_type_name"] is not None for record in shown) == 3
    assert dict(page.summaries or ()) == {
        SummaryRequest("course_type_name", "count"): 3
    }


def test_a_path_is_no_way_round_a_field_the_reader_may_not_see(
    runtime: Runtime,
) -> None:
    """Filtering on a value is reading it: a path must not answer questions
    about a field its terminal entity withholds from this principal."""

    records, _context_unused = runtime
    clerk = _context("clerk")

    with pytest.raises(AuthorizationError):
        records.query(
            "demo.Attendance",
            QuerySpec(filters=(FilterCondition("participant_name", "eq", "Antic"),)),
            clerk,
        )
    with pytest.raises(AuthorizationError):
        records.query(
            "demo.Attendance", QuerySpec(sort=(SortField("participant_name"),)), clerk
        )
    # Holding the field permission is not enough either: a principal with
    # no read permission on the participant entity may not ask through it.
    outsider = _context("outsider")
    with pytest.raises(AuthorizationError):
        records.query(
            "demo.Attendance",
            QuerySpec(filters=(FilterCondition("participant_name", "eq", "Antic"),)),
            outsider,
        )
    # The course type is not withheld, so that path still works for the clerk.
    assert _notes(
        records.query(
            "demo.Attendance",
            QuerySpec(
                filters=(FilterCondition("course_type_name", "eq", "Advanced"),)
            ),
            clerk,
        )
    ) == ["a2"]


# --- the declaration ----------------------------------------------------------


def test_the_compiler_records_what_a_path_walks(tmp_path: Path) -> None:
    attendance = compile_project(_project(tmp_path)).entity("demo.Attendance")

    marked = attendance.field("course_type_name").metadata["queryable"]
    assert [
        ([tuple(hop) for hop in hops], field) for hops, field in marked["reads"]
    ] == [
        ([("course", "demo.Course"), ("course_type", "demo.CourseType")], "name")
    ]
    assert marked["computes"] == ()
    # An expression over the row's own columns walks nowhere, and a stored
    # field needs no marker at all.
    assert attendance.field("double_fee").metadata["queryable"]["reads"] == ()
    assert "queryable" not in attendance.field("note").metadata


def test_a_single_record_walks_its_own_path(runtime: Runtime) -> None:
    records, context = runtime

    one = records.get("demo.Attendance", 2, context)

    assert one["participant_name"] == "Antic"
    assert one["course_type_name"] == "Advanced"


def test_a_withheld_path_reads_as_protected(runtime: Runtime) -> None:
    from tide.security import PROTECTED

    records, _context_unused = runtime

    row = records.get("demo.Attendance", 1, _context("clerk"))

    assert row["participant_name"] is PROTECTED
    assert row["course_type_name"] == "Basic"

    # No read permission on the entity the path ends in: the value must not
    # be loaded for this principal, whatever the field policies say.
    outside = records.get("demo.Attendance", 1, _context("outsider"))
    assert outside["participant_name"] is PROTECTED
    assert outside["course_type_name"] == "Basic"


def test_a_page_loads_each_hop_once(tmp_path: Path) -> None:
    """The walk is batched: a page of five rows over two paths asks for
    participants once, courses once and course types once -- not per row."""

    model = compile_project(_project(tmp_path))
    repository = InMemoryRepository()
    repository.seed("demo.CourseType", COURSE_TYPES)
    repository.seed("demo.Course", COURSES)
    repository.seed("demo.Participant", PARTICIPANTS)
    repository.seed("demo.Attendance", ATTENDANCES)
    loads: list[str] = []
    original = repository.get_many

    def counting(entity: str, identities, **kwargs):  # type: ignore[no-untyped-def]
        loads.append(entity)
        return original(entity, identities, **kwargs)

    repository.get_many = counting  # type: ignore[method-assign]
    records = RecordsService(model, repository)

    records.query_page("demo.Attendance", QuerySpec(limit=50), _context())

    from collections import Counter

    # One load per hop for the paths, plus the page's own reference-display
    # batch for its two reference columns -- five in all, whatever the row
    # count. A per-row walk would be fifteen.
    assert Counter(name for name in loads if name != "demo.Attendance") == {
        "demo.Participant": 2,
        "demo.Course": 2,
        "demo.CourseType": 1,
    }


# --- SQL Server ---------------------------------------------------------------


def test_path_queries_render_as_legal_sql_server(tmp_path: Path) -> None:
    from sqlalchemy.dialects import mssql

    model = compile_project(_project(tmp_path))
    repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
    try:
        records = RecordsService(model, repository)
        plan = records._relationship_plan(
            "demo.Attendance", _context(), operations=("list",)
        )
        page = str(
            repository._query_statement(
                "demo.Attendance",
                QuerySpec(
                    filters=(FilterCondition("course_type_name", "eq", "Basic"),),
                    sort=(SortField("participant_name"), SortField("id")),
                    after=("Antic", 2),
                    limit=10,
                ),
                relationships=plan,
            ).compile(dialect=mssql.dialect())
        ).upper()
        distinct = str(
            repository._distinct_statement(
                "demo.Attendance", "course_type_name", relationships=plan
            ).compile(dialect=mssql.dialect())
        ).upper()
    finally:
        repository.dispose()

    assert "SELECT TOP" in page
    # Two hops, each a correlated subquery through the referenced tables...
    assert "FROM DEMO_COURSE AS" in page and "DEMO_COURSE_TYPE AS" in page
    # ...and a deleted course is excluded inside the path, not after it.
    assert "GC_RECORD IS NULL" in page
    assert "ORDER BY" in page
    # SQL Server refuses a subquery in GROUP BY, so the values are grouped
    # through a derived table.
    assert "GROUP BY TIDE_VALUES.TIDE_VALUE" in distinct


# --- the doors ----------------------------------------------------------------

TOKEN = "tide-development-token-that-is-long-enough"


def _api_app(tmp_path: Path, role: str = "operator") -> object:
    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app

    model = compile_project(_project(tmp_path))
    repository = InMemoryRepository()
    repository.seed("demo.CourseType", COURSE_TYPES)
    repository.seed("demo.Course", COURSES)
    repository.seed("demo.Participant", PARTICIPANTS)
    repository.seed("demo.Attendance", ATTENDANCES)
    return build_fastapi_app(
        model,
        RecordsService(model, repository),
        DevelopmentTokenAuthenticator(
            TOKEN,
            Principal("api:test", roles=frozenset({role})),
        ),
    )


def _rest(app: object, method: str, path: str, **kwargs: object):  # type: ignore[no-untyped-def]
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
                **kwargs,  # type: ignore[arg-type]
            )

    return asyncio.run(exercise())


def _browse(app: object) -> dict:
    manifest = _rest(app, "GET", "/api/v1/_tide/presentation").json()
    found: dict = {}

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("view") == "demo.Attendance.browse" and "query_path" in node:
                found.update(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(manifest)
    return found


def test_rest_sorts_and_filters_by_a_path_field(tmp_path: Path) -> None:
    app = _api_app(tmp_path)

    response = _rest(
        app,
        "POST",
        "/api/v1/attendances/_query",
        json={
            "filters": [
                {"field": "participant_name", "operator": "icontains", "value": "ic"}
            ],
            "sort": [{"field": "course_type_name"}, {"field": "id"}],
        },
    )

    assert response.status_code == 200, response.text
    rows = response.json()["records"]
    assert [row["note"] for row in rows] == ["a2", "a1", "a3", "a4"]
    assert rows[0]["course_type_name"] == "Advanced"


def test_the_manifest_offers_a_path_only_to_a_reader_who_may_ask(
    tmp_path: Path,
) -> None:
    operator = _browse(_api_app(tmp_path))
    assert "participant_name" in operator["sortable_fields"]
    assert "course_type_name" in operator["sortable_fields"]
    assert "course_type_name" in operator["filterable_fields"]
    # Not a path, and askable all the same: one value from one row.
    assert "double_fee" in operator["sortable_fields"]
    assert "double_fee" in operator["filterable_fields"]

    outsider = _browse(_api_app(tmp_path, role="outsider"))
    assert "participant_name" not in outsider["sortable_fields"]
    assert "course_type_name" in outsider["sortable_fields"]

    clerk = _browse(_api_app(tmp_path, role="clerk"))
    assert "participant_name" not in clerk["sortable_fields"]
    assert "participant_name" not in clerk["filterable_fields"]
    assert "course_type_name" in clerk["sortable_fields"]
    refused = _rest(
        _api_app(tmp_path, role="clerk"),
        "POST",
        "/api/v1/attendances/_query",
        json={"sort": [{"field": "participant_name"}]},
    )
    assert refused.status_code == 403


def test_a_related_list_offers_a_path_only_to_a_reader_who_may_ask(
    tmp_path: Path,
) -> None:
    """A course's attendances, listed on its form, ask what the browse asks.

    The related list is drawn from the attendance browse, so it must offer
    a sort or a funnel on a path column exactly where the browse does --
    never to a reader the query would refuse.
    """
    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app

    project = _project(tmp_path)
    course = project / "models/course.yaml"
    course.write_text(
        course.read_text(encoding="utf-8").replace(
            "soft_delete: {field: gc_record}\n",
            "soft_delete: {field: gc_record}\n"
            "expose:\n"
            "  rest:\n"
            "    path: courses\n"
            "    operations: [list, get]\n",
        )
        + "  attendances:\n"
        "    type: collection\n"
        "    target: demo.Attendance\n"
        "    inverse: course\n",
        encoding="utf-8",
    )
    (project / "views/course-edit.yaml").write_text(
        "view: demo.Course.edit\n"
        "entity: demo.Course\n"
        "kind: form\n"
        "layout:\n"
        "  - group: Course\n"
        "    rows:\n"
        "      - [code]\n"
        "  - collection: attendances\n"
        "    view: demo.Attendance.browse\n",
        encoding="utf-8",
    )
    # A form reaches the manifest through a browse a person can navigate to.
    (project / "views/course-browse.yaml").write_text(
        "view: demo.Course.browse\n"
        "entity: demo.Course\n"
        "kind: browse\n"
        "columns: [code]\n",
        encoding="utf-8",
    )
    model = compile_project(project)

    def related(role: str) -> dict:
        app = build_fastapi_app(
            model,
            RecordsService(model, InMemoryRepository()),
            DevelopmentTokenAuthenticator(
                TOKEN, Principal("api:test", roles=frozenset({role}))
            ),
        )
        manifest = _rest(app, "GET", "/api/v1/_tide/presentation").json()
        sections = manifest["forms"]["demo.Course.edit"]["sections"]
        found: dict = next(
            section for section in sections if section.get("name") == "attendances"
        )
        return found

    def columns(section: dict) -> list[str]:
        return [column["name"] for column in section["columns"]]

    operator = related("operator")
    assert operator["source"] == "related"
    assert "participant_name" in operator["sortable_fields"]
    assert "participant_name" in operator["filterable_fields"]

    # The outsider holds no grant on participants: the column is an
    # attendance field and is shown, but the query would refuse a sort or
    # a filter that walks into a participant -- so neither is offered.
    outsider = related("outsider")
    assert "participant_name" in columns(outsider)
    assert "participant_name" not in outsider["sortable_fields"]
    assert "participant_name" not in outsider["filterable_fields"]
    assert "course_type_name" in outsider["sortable_fields"]
    assert "course_type_name" in outsider["filterable_fields"]

    # The clerk may not read the surname the path ends on, so the session
    # withholds the field itself: no column, and nothing to ask of it.
    clerk = related("clerk")
    assert "participant_name" not in columns(clerk)
    assert "participant_name" not in clerk["sortable_fields"]
    assert "course_type_name" in clerk["sortable_fields"]
