"""A declared marker column: deleted rows are gone on every path.

XPO's deferred deletion never removes a row -- it writes a random integer
into ``GCRecord`` and filters on it everywhere. An entity declares the marker
once (``soft_delete: {field: ...}``); the compiler derives a row policy every
existing reader already consults, and a delete writes the marker instead of
removing the row. The suite sits in one file because the feature is one
declaration reaching every layer, and the way it breaks is one path quietly
reading a deleted row.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterator

import pytest

from tide import CompilationFailed, compile_project
from tide.data import (
    InMemoryRepository,
    QuerySpec,
    SQLAlchemyRepository,
    SortField,
    SummaryRequest,
)
from tide.runtime import (
    Channel,
    DeleteRestricted,
    NotFoundError,
    Principal,
    RequestContext,
)
from tide.runtime.errors import ValidationFailed
from tide.services import RecordsService

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: SoftDelete, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "views: {paths: [views]}\n"
    "security: {paths: [security]}\n"
)

POLICIES = (
    "permissions:\n"
    "- demo.all\n"
    "roles:\n"
    "  operator:\n"
    "    grants:\n"
    "    - demo.all\n"
)

PERMISSIONS = (
    "permissions: {list: demo.all, read: demo.all, create: demo.all,"
    " update: demo.all, delete: demo.all}\n"
)

COURSE = (
    "entity: demo.Course\n"
    "display: code\n"
    "soft_delete: {field: gc_record}\n"
    "expose:\n"
    "  tui: true\n"
    "  rest:\n"
    "    path: courses\n"
    "    operations: [list, get, create, update, delete]\n"
    + PERMISSIONS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  code: {type: string, length: 20, required: true, unique: true}\n"
    "  title: {type: string, length: 60}\n"
    "  gc_record: {type: integer, readonly: true, write: system}\n"
    "  version:\n"
    "    type: integer\n"
    "    required: true\n"
    "    default: 1\n"
    "    readonly: true\n"
    "    write: system\n"
    "    concurrency_token: true\n"
    "  sessions:\n"
    "    type: collection\n"
    "    target: demo.Session\n"
    "    inverse: course\n"
    "    cascade: [create, update]\n"
    "    orphan_delete: true\n"
)

SESSION = (
    "entity: demo.Session\n"
    "display: label\n"
    "soft_delete: {field: gc_record}\n"
    + PERMISSIONS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  label: {type: string, length: 40, required: true}\n"
    "  gc_record: {type: integer, readonly: true, write: system}\n"
    "  course:\n"
    "    type: reference\n"
    "    target: demo.Course\n"
    "    storage: course_id\n"
    "    inverse: sessions\n"
    "    required: true\n"
    "    on_delete: cascade\n"
)

# The boolean marker, and the reference that restricts.
BOOKING = (
    "entity: demo.Booking\n"
    "display: note\n"
    "soft_delete: {field: removed}\n"
    "expose:\n"
    "  rest:\n"
    "    path: bookings\n"
    "    operations: [list, get, create, update, delete]\n"
    + PERMISSIONS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  note: {type: string, length: 40, required: true}\n"
    "  removed: {type: boolean, readonly: true, write: system}\n"
    "  course:\n"
    "    type: reference\n"
    "    target: demo.Course\n"
    "    storage: course_id\n"
    "    on_delete: restrict\n"
)

# No marker at all: an ordinary entity beside the soft-deleting ones.
MEMO = (
    "entity: demo.Memo\n"
    "display: text\n"
    + PERMISSIONS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  text: {type: string, length: 40, required: true}\n"
    "  course:\n"
    "    type: reference\n"
    "    target: demo.Course\n"
    "    storage: course_id\n"
    "    on_delete: set_null\n"
)

COURSE_BROWSE = (
    "view: demo.Course.browse\n"
    "entity: demo.Course\n"
    "kind: browse\n"
    "columns: [code, title]\n"
)

COURSES = [
    {
        "id": 1,
        "code": "NAV",
        "title": "Navigation",
        "gc_record": None,
        "version": 1,
        "sessions": [
            {"id": 1, "label": "Day 1", "gc_record": None},
            {"id": 2, "label": "Day 2", "gc_record": 777},
        ],
    },
    {
        "id": 2,
        "code": "OLD",
        "title": "Retired",
        "gc_record": 12345,
        "version": 1,
        "sessions": [],
    },
    {
        "id": 3,
        "code": "ENG",
        "title": "Engine room",
        "gc_record": None,
        "version": 1,
        "sessions": [],
    },
    {
        "id": 4,
        "code": "FIRE",
        "title": "Fire fighting",
        "gc_record": None,
        "version": 1,
        "sessions": [],
    },
]

BOOKINGS = [
    {"id": 1, "note": "live on ENG", "course": 3, "removed": False},
    {"id": 2, "note": "gone on NAV", "course": 1, "removed": True},
]

MEMOS = [
    {"id": 1, "text": "about FIRE", "course": 4},
    {"id": 2, "text": "about OLD", "course": 2},
]


def _project(tmp_path: Path, course: str = COURSE) -> Path:
    project = tmp_path / "soft-delete"
    for relative, text in (
        ("tide.yaml", MANIFEST),
        ("security/policies.yaml", POLICIES),
        ("models/course.yaml", course),
        ("models/session.yaml", SESSION),
        ("models/booking.yaml", BOOKING),
        ("models/memo.yaml", MEMO),
        ("views/course-browse.yaml", COURSE_BROWSE),
    ):
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _context() -> RequestContext:
    return RequestContext(
        Principal("tests:operator", roles=frozenset({"operator"})),
        channel=Channel.REST,
        correlation_id="soft-delete",
    )


Runtime = tuple[RecordsService, InMemoryRepository | SQLAlchemyRepository, RequestContext]


@pytest.fixture(params=("memory", "sql"))
def runtime(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Runtime]:
    model = compile_project(_project(tmp_path))
    if request.param == "memory":
        repository: InMemoryRepository | SQLAlchemyRepository = InMemoryRepository()
    else:
        repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        repository.create_schema()
    repository.seed("demo.Course", COURSES)
    repository.seed("demo.Booking", BOOKINGS)
    repository.seed("demo.Memo", MEMOS)
    yield RecordsService(model, repository), repository, _context()
    if isinstance(repository, SQLAlchemyRepository):
        repository.dispose()


def _stored(repository: Any, entity: str, identity: int) -> dict[str, Any]:
    """The row as the database holds it, deleted or not."""

    return repository.get(entity, identity)


# --- the declaration ----------------------------------------------------------


def test_the_declaration_compiles_into_a_derived_policy(tmp_path: Path) -> None:
    model = compile_project(_project(tmp_path))

    assert model.entity("demo.Course").metadata["soft_delete"] == {
        "field": "gc_record"
    }
    derived = {
        policy["entity"]: policy
        for policy in model.row_policies
        if policy.get("derived") == "soft_delete"
    }
    assert set(derived) == {"demo.Course", "demo.Session", "demo.Booking"}
    assert derived["demo.Course"]["criteria"] == "gc_record == null"
    assert derived["demo.Booking"]["criteria"] == (
        "removed == null or removed == false"
    )
    assert set(derived["demo.Course"]["operations"]) == {
        "list",
        "read",
        "update",
        "delete",
    }


@pytest.mark.parametrize(
    "broken",
    (
        COURSE.replace("{field: gc_record}", "{field: missing}"),
        COURSE.replace("{field: gc_record}", "{field: title}"),
        COURSE.replace(
            "  gc_record: {type: integer, readonly: true, write: system}\n",
            "  gc_record: {type: integer}\n",
        ),
    ),
    ids=("unknown-field", "wrong-type", "writable-marker"),
)
def test_a_marker_that_cannot_mark_is_refused(tmp_path: Path, broken: str) -> None:
    assert broken != COURSE

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, course=broken))

    assert "TIDE294" in {diagnostic.code for diagnostic in caught.value.diagnostics}


# --- reads --------------------------------------------------------------------


def test_deleted_rows_are_absent_from_queries_and_summaries(runtime: Runtime) -> None:
    records, _repository, context = runtime

    page = records.query_page(
        "demo.Course",
        QuerySpec(
            sort=(SortField("code"),),
            summaries=(SummaryRequest("id", "count"),),
        ),
        context,
    )

    assert [record["code"] for record in page.records] == ["ENG", "FIRE", "NAV"]
    assert page.summaries is not None
    assert page.summaries[0][1] == 3


def test_deleted_rows_are_absent_from_lookups(runtime: Runtime) -> None:
    records, _repository, context = runtime

    found = records.lookup_records("demo.Course", ("code",), "", context)

    assert sorted(record["code"] for record in found) == ["ENG", "FIRE", "NAV"]


def test_a_deleted_row_is_gone_rather_than_forbidden(runtime: Runtime) -> None:
    """Nothing may learn a deleted row exists by being refused it."""

    records, _repository, context = runtime

    with pytest.raises(NotFoundError):
        records.get("demo.Course", 2, context)
    with pytest.raises(NotFoundError):
        records.begin_edit("demo.Course", 2, context)
    with pytest.raises(NotFoundError):
        records.delete("demo.Course", 2, context, expected_version=1)


def test_a_collection_leaves_out_its_deleted_children(runtime: Runtime) -> None:
    records, _repository, context = runtime

    course = records.get("demo.Course", 1, context)

    assert [session["label"] for session in course["sessions"]] == ["Day 1"]


def test_a_reference_to_a_deleted_row_still_names_it(runtime: Runtime) -> None:
    """XPO retrieves a deleted object only when it is referenced directly:
    history must still say what it pointed at."""

    records, _repository, context = runtime

    memos = records.query("demo.Memo", QuerySpec(sort=(SortField("id"),)), context)
    displays = records.reference_displays("demo.Memo", memos, context)

    assert displays.display("demo.Course", 4) == "FIRE"
    assert displays.display("demo.Course", 2) == "OLD"


# --- the choosing moment ------------------------------------------------------


def test_a_deleted_row_cannot_be_newly_chosen(runtime: Runtime) -> None:
    records, _repository, context = runtime

    session = records.create("demo.Memo", context, {"text": "new", "course": 2})
    with pytest.raises(ValidationFailed) as caught:
        records.commit(session, context)

    assert any(issue.rule == "deleted_reference" for issue in caught.value.issues)


def test_a_stored_reference_to_a_deleted_row_is_tolerated(runtime: Runtime) -> None:
    records, _repository, context = runtime

    session = records.begin_edit("demo.Memo", 2, context)
    session.set("text", "still about OLD")
    stored = records.commit(session, context)

    assert stored["course"] == 2
    assert stored["text"] == "still about OLD"


def test_uniqueness_ignores_deleted_rows(runtime: Runtime) -> None:
    records, _repository, context = runtime

    reused = records.create("demo.Course", context, {"code": "OLD", "title": "Again"})
    assert records.commit(reused, context)["code"] == "OLD"

    clash = records.create("demo.Course", context, {"code": "NAV", "title": "Twice"})
    with pytest.raises(ValidationFailed) as caught:
        records.commit(clash, context)
    assert any(issue.rule == "unique" for issue in caught.value.issues)


# --- delete -------------------------------------------------------------------


def test_delete_writes_the_marker_and_keeps_the_row(runtime: Runtime) -> None:
    records, repository, context = runtime

    records.delete("demo.Course", 4, context, expected_version=1)

    with pytest.raises(NotFoundError):
        records.get("demo.Course", 4, context)
    stored = _stored(repository, "demo.Course", 4)
    assert isinstance(stored["gc_record"], int) and stored["gc_record"] > 0
    assert stored["title"] == "Fire fighting"
    # A soft delete is a save: the token moves, as XPO's does.
    assert stored["version"] == 2
    # set_null is the declared contract for memos, and it is still honored.
    assert _stored(repository, "demo.Memo", 1)["course"] is None

    events = records.audit_store.record_audit_events(entity="demo.Course")
    assert [str(event.operation) for event in events] == ["delete"]


def test_two_deletes_write_different_markers(runtime: Runtime) -> None:
    """XPO-built unique indexes include the marker, so two deleted rows that
    share a code must not share one."""

    records, repository, context = runtime

    records.delete("demo.Course", 4, context, expected_version=1)
    records.delete("demo.Booking", 1, context)
    records.delete("demo.Course", 3, context, expected_version=1)

    first = _stored(repository, "demo.Course", 4)["gc_record"]
    second = _stored(repository, "demo.Course", 3)["gc_record"]
    assert first != second


def test_a_cascade_marks_the_children_that_declare_a_marker(runtime: Runtime) -> None:
    records, repository, context = runtime

    records.delete("demo.Course", 1, context, expected_version=1)

    remaining = records.query("demo.Session", QuerySpec(), context)
    assert remaining == []


def test_a_live_referencer_restricts_and_a_deleted_one_does_not(
    runtime: Runtime,
) -> None:
    records, _repository, context = runtime

    # Booking 1 is live on ENG: the declared restrict still holds.
    with pytest.raises(DeleteRestricted):
        records.delete("demo.Course", 3, context, expected_version=1)
    assert records.get("demo.Course", 3, context)["code"] == "ENG"

    # Booking 2 points at NAV but is itself deleted: it restricts nothing.
    records.delete("demo.Course", 1, context, expected_version=1)
    with pytest.raises(NotFoundError):
        records.get("demo.Course", 1, context)


def test_the_boolean_marker_reads_and_writes(runtime: Runtime) -> None:
    records, repository, context = runtime

    live = records.query("demo.Booking", QuerySpec(), context)
    assert [booking["id"] for booking in live] == [1]

    records.delete("demo.Booking", 1, context)

    assert records.query("demo.Booking", QuerySpec(), context) == []
    assert _stored(repository, "demo.Booking", 1)["removed"] is True


# --- the managed schema -------------------------------------------------------


def test_a_managed_unique_index_covers_live_rows_only(tmp_path: Path) -> None:
    """What an owning application gets by putting the marker in its unique
    indexes, TIDE's own schema gets from a filtered one -- on both dialects."""

    from sqlalchemy import MetaData
    from sqlalchemy.dialects import mssql, sqlite
    from sqlalchemy.schema import CreateIndex, CreateTable

    from tide.data import sqlalchemy as adapter

    model = compile_project(_project(tmp_path))
    for dialect_name, dialect in (("mssql", mssql.dialect()), ("sqlite", sqlite.dialect())):
        tables = adapter._build_tables(model, MetaData(), dialect_name=dialect_name)
        course = tables["demo.Course"]
        index = next(
            index
            for index in course.indexes
            if tuple(column.key for column in index.columns) == ("code",)
        )
        ddl = str(CreateIndex(index).compile(dialect=dialect)).upper()
        assert "CREATE UNIQUE INDEX" in ddl, dialect_name
        assert "GC_RECORD IS NULL" in ddl, dialect_name
        assert "UNIQUE (CODE)" not in str(
            CreateTable(course).compile(dialect=dialect)
        ).upper()


# --- the REST door ------------------------------------------------------------

TOKEN = "tide-development-token-that-is-long-enough"


def _api_app(tmp_path: Path) -> tuple[object, InMemoryRepository]:
    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app

    model = compile_project(_project(tmp_path))
    repository = InMemoryRepository()
    repository.seed("demo.Course", COURSES)
    repository.seed("demo.Booking", BOOKINGS)
    repository.seed("demo.Memo", MEMOS)
    app = build_fastapi_app(
        model,
        RecordsService(model, repository),
        DevelopmentTokenAuthenticator(
            TOKEN,
            Principal("api:test", roles=frozenset({"operator"})),
        ),
    )
    return app, repository


def _rest(app: object, method: str, path: str, **kwargs: object) -> Any:
    import asyncio

    import httpx

    async def exercise() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://testserver",
        ) as client:
            headers = {"Authorization": f"Bearer {TOKEN}"}
            headers.update(kwargs.pop("headers", {}))  # type: ignore[arg-type]
            return await client.request(method, path, headers=headers, **kwargs)  # type: ignore[arg-type]

    return asyncio.run(exercise())


def test_rest_answers_a_deleted_row_as_not_found(tmp_path: Path) -> None:
    app, _repository = _api_app(tmp_path)

    listed = _rest(app, "GET", "/api/v1/courses")
    assert listed.status_code == 200
    assert sorted(record["code"] for record in listed.json()["records"]) == [
        "ENG",
        "FIRE",
        "NAV",
    ]

    assert _rest(app, "GET", "/api/v1/courses/2").status_code == 404
    assert (
        _rest(
            app, "DELETE", "/api/v1/courses/2", headers={"If-Match": '"1"'}
        ).status_code
        == 404
    )


def test_rest_delete_marks_the_row(tmp_path: Path) -> None:
    app, repository = _api_app(tmp_path)

    response = _rest(
        app, "DELETE", "/api/v1/courses/4", headers={"If-Match": '"1"'}
    )

    assert response.status_code == 204
    assert _rest(app, "GET", "/api/v1/courses/4").status_code == 404
    assert repository.get("demo.Course", 4)["gc_record"] is not None


def test_the_derived_criteria_compile_to_legal_sql_server(tmp_path: Path) -> None:
    """Training Planner runs on SQL Server: the live predicate, the boolean
    variant, and a count over a soft-deleting collection must all render as
    T-SQL, with deleted children left out of the count."""

    from sqlalchemy.dialects import mssql

    model = compile_project(_project(tmp_path))
    repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
    try:
        records = RecordsService(model, repository)
        security = records.security
        courses = str(
            repository._query_statement(
                "demo.Course",
                QuerySpec(limit=10),
                row_criteria=(
                    *security.row_criteria("demo.Course", "list"),
                    "count(sessions) > 0",
                ),
                # The plan the service builds for every query: it is what
                # carries each related entity's read criteria.
                relationships=records._relationship_plan(
                    "demo.Course", _context(), operations=("list",)
                ),
            ).compile(dialect=mssql.dialect())
        ).upper()
        bookings = str(
            repository._query_statement(
                "demo.Booking",
                QuerySpec(limit=10),
                row_criteria=security.row_criteria("demo.Booking", "list"),
            ).compile(dialect=mssql.dialect())
        ).upper()
    finally:
        repository.dispose()

    assert "DEMO_COURSE.GC_RECORD IS NULL" in courses
    # The collection's own marker rides into the aggregate subquery.
    assert "TIDE_REL_1.GC_RECORD IS NULL" in courses
    assert "REMOVED IS NULL" in bookings
    assert "REMOVED = 0" in bookings
    assert "IS 0" not in bookings
