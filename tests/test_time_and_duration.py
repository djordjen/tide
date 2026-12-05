"""`time` and `duration`: two field types, stored as seconds where XPO put them.

`tests/test_field_type_coverage.py` drives both types through every layer
that dispatches on a field type. This suite holds what that one cannot see:
a real float column adopted in legacy mode, the REST contract, ordering and
range filtering, and how the values read on a screen.
"""

from __future__ import annotations

from datetime import time, timedelta
from pathlib import Path
from typing import Any, Iterator

import pytest
from sqlalchemy import create_engine, text

from tide import CompilationFailed, compile_project
from tide.data import (
    FilterCondition,
    InMemoryRepository,
    QuerySpec,
    SQLAlchemyRepository,
    SortField,
)
from tide.runtime import Channel, Principal, RequestContext
from tide.runtime.errors import ValidationFailed
from tide.services import RecordsService
from tide.temporal import (
    display_duration,
    display_time,
    format_duration,
    parse_duration,
    parse_time,
    seconds_from_time,
    time_from_seconds,
)

POLICIES = (
    "permissions:\n"
    "- demo.all\n"
    "roles:\n"
    "  operator:\n"
    "    grants:\n"
    "    - demo.all\n"
)

PERIOD = (
    "entity: demo.Period\n"
    "display: label\n"
    "{storage}"
    "expose:\n"
    "  rest:\n"
    "    path: periods\n"
    "    operations: [list, get, create, update]\n"
    "permissions: {{list: demo.all, read: demo.all, create: demo.all,"
    " update: demo.all}}\n"
    "fields:\n"
    "  id: {{type: integer, primary_key: true{id_column}}}\n"
    "  label: {{type: string, length: 40, required: true{label_column}}}\n"
    "  starts: {{type: time{starts}}}\n"
    "  remind_in: {{type: duration{remind}}}\n"
)

MANAGED_PERIOD = PERIOD.format(
    storage="", id_column="", label_column="", starts="", remind=""
)

LEGACY_PERIOD = PERIOD.format(
    storage="storage: {table: Period}\n",
    id_column=", column: OID",
    label_column=", column: Label",
    starts=", stored_as: seconds, column: StartTime",
    remind=", column: RemindIn",
)


def _project(tmp_path: Path, period: str, mode: str = "managed") -> Path:
    project = tmp_path / f"temporal-{mode}"
    for relative, body in (
        (
            "tide.yaml",
            'schema_version: "0.1"\n'
            "application: {name: Temporal, version: 0.1.0}\n"
            f"database: {{mode: {mode}}}\n"
            "model: {paths: [models]}\n"
            "security: {paths: [security]}\n",
        ),
        ("security/policies.yaml", POLICIES),
        ("models/period.yaml", period),
    ):
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    return project


def _context() -> RequestContext:
    return RequestContext(
        Principal("tests:operator", roles=frozenset({"operator"})),
        channel=Channel.REST,
        correlation_id="temporal",
    )


PERIODS = [
    {"id": 1, "label": "Morning", "starts": time(9, 0), "remind_in": timedelta(minutes=30)},
    {"id": 2, "label": "Afternoon", "starts": time(13, 30), "remind_in": timedelta(hours=2)},
    {"id": 3, "label": "Open", "starts": None, "remind_in": None},
]

Runtime = tuple[RecordsService, RequestContext]


@pytest.fixture(params=("memory", "sql"))
def runtime(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Runtime]:
    model = compile_project(_project(tmp_path, MANAGED_PERIOD))
    if request.param == "memory":
        repository: InMemoryRepository | SQLAlchemyRepository = InMemoryRepository()
    else:
        repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        repository.create_schema()
    repository.seed("demo.Period", PERIODS)
    yield RecordsService(model, repository), _context()
    if isinstance(repository, SQLAlchemyRepository):
        repository.dispose()


# --- the codec ----------------------------------------------------------------


def test_a_time_reads_without_seconds_it_does_not_have() -> None:
    assert display_time(time(9, 0)) == "09:00"
    assert display_time(time(9, 0, 5)) == "09:00:05"
    assert parse_time("09:30") == time(9, 30)
    assert parse_time(" 09:30:05 ") == time(9, 30, 5)
    with pytest.raises(ValueError):
        parse_time("half past nine")


def test_a_duration_reads_as_hours_and_minutes_and_travels_as_iso() -> None:
    assert display_duration(timedelta(hours=1, minutes=30)) == "1:30"
    assert display_duration(timedelta(hours=26, seconds=5)) == "26:00:05"
    assert display_duration(timedelta(minutes=-15)) == "-0:15"
    assert format_duration(timedelta(hours=1, minutes=30)) == "PT1H30M"

    for written in ("PT1H30M", "1:30", "01:30:00", 5400, 5400.0):
        assert parse_duration(written) == timedelta(hours=1, minutes=30), written
    assert parse_duration("-0:15") == timedelta(minutes=-15)
    with pytest.raises(ValueError):
        parse_duration("a while")
    with pytest.raises(ValueError):
        parse_duration(True)


def test_seconds_since_midnight_round_trip_and_wrap() -> None:
    assert seconds_from_time(time(9, 0)) == 32400
    assert time_from_seconds(32400.0) == time(9, 0)
    assert time_from_seconds(48600.5) == time(13, 30, 0, 500000)
    # Another application's odd row is still readable.
    assert time_from_seconds(86400 + 60) == time(0, 1)


# --- the declaration ----------------------------------------------------------


def test_stored_as_belongs_to_time_fields_only(tmp_path: Path) -> None:
    broken = MANAGED_PERIOD.replace(
        "remind_in: {type: duration}", "remind_in: {type: duration, stored_as: seconds}"
    )
    assert broken != MANAGED_PERIOD

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, broken))

    assert "TIDE295" in {diagnostic.code for diagnostic in caught.value.diagnostics}


# --- through the service, both repositories -----------------------------------


def test_values_round_trip_typed(runtime: Runtime) -> None:
    records, context = runtime

    session = records.create(
        "demo.Period",
        context,
        {"label": "Evening", "starts": time(18, 15), "remind_in": timedelta(minutes=45)},
    )
    stored = records.commit(session, context)
    read = records.get("demo.Period", stored["id"], context)

    assert read["starts"] == time(18, 15)
    assert read["remind_in"] == timedelta(minutes=45)


def test_the_service_refuses_a_string_where_a_typed_value_belongs(
    runtime: Runtime,
) -> None:
    records, context = runtime

    session = records.create(
        "demo.Period", context, {"label": "Bad", "starts": "09:00"}
    )
    with pytest.raises(ValidationFailed):
        records.commit(session, context)


def test_both_types_sort_and_range_filter(runtime: Runtime) -> None:
    records, context = runtime

    by_start = records.query(
        "demo.Period",
        QuerySpec(
            filters=(FilterCondition("starts", "gte", time(9, 0)),),
            sort=(SortField("starts", descending=True),),
        ),
        context,
    )
    assert [record["label"] for record in by_start] == ["Afternoon", "Morning"]

    long_reminders = records.query(
        "demo.Period",
        QuerySpec(filters=(FilterCondition("remind_in", "gt", timedelta(hours=1)),)),
        context,
    )
    assert [record["label"] for record in long_reminders] == ["Afternoon"]


# --- a float column another application wrote ---------------------------------


def test_a_legacy_float_of_seconds_reads_as_time_and_duration(tmp_path: Path) -> None:
    """The whole point: XPO wrote 32400.0 and 1800.0, and a person reads
    nine o'clock and half an hour -- checked against the real column, and
    written back as the numbers the owning application expects."""

    url = f"sqlite+pysqlite:///{tmp_path / 'xpo.db'}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE Period (OID INTEGER PRIMARY KEY, "
                "Label VARCHAR(40) NOT NULL, StartTime FLOAT, RemindIn FLOAT)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO Period (OID, Label, StartTime, RemindIn) VALUES "
                "(1, 'Morning', 32400.0, 1800.0), (2, 'Open', NULL, NULL)"
            )
        )

    model = compile_project(_project(tmp_path, LEGACY_PERIOD, mode="legacy"))
    repository = SQLAlchemyRepository(model, url)
    try:
        repository.validate_schema()
        records = RecordsService(model, repository)
        context = _context()

        morning = records.get("demo.Period", 1, context)
        assert morning["starts"] == time(9, 0)
        assert morning["remind_in"] == timedelta(minutes=30)
        assert records.get("demo.Period", 2, context)["starts"] is None

        session = records.begin_edit("demo.Period", 1, context)
        session.set("starts", time(13, 30))
        session.set("remind_in", timedelta(hours=1, minutes=30))
        records.commit(session, context)
    finally:
        repository.dispose()

    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT StartTime, RemindIn FROM Period WHERE OID = 1")
        ).one()
    engine.dispose()
    assert tuple(row) == (48600.0, 5400.0)


def test_the_managed_columns_render_for_sql_server(tmp_path: Path) -> None:
    from sqlalchemy import MetaData
    from sqlalchemy.dialects import mssql
    from sqlalchemy.schema import CreateTable

    from tide.data import sqlalchemy as adapter

    tables = adapter._build_tables(
        compile_project(_project(tmp_path, MANAGED_PERIOD)),
        MetaData(),
        dialect_name="mssql",
    )
    ddl = str(CreateTable(tables["demo.Period"]).compile(dialect=mssql.dialect())).upper()

    assert "STARTS TIME" in ddl
    assert "REMIND_IN FLOAT" in ddl


# --- the REST door ------------------------------------------------------------

TOKEN = "tide-development-token-that-is-long-enough"


def _api_app(tmp_path: Path) -> object:
    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app

    model = compile_project(_project(tmp_path, MANAGED_PERIOD))
    repository = InMemoryRepository()
    repository.seed("demo.Period", PERIODS)
    return build_fastapi_app(
        model,
        RecordsService(model, repository),
        DevelopmentTokenAuthenticator(
            TOKEN,
            Principal("api:test", roles=frozenset({"operator"})),
        ),
    )


def _rest(app: object, method: str, path: str, **kwargs: object) -> Any:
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


def test_rest_carries_iso_and_accepts_what_a_person_types(tmp_path: Path) -> None:
    app = _api_app(tmp_path)

    read = _rest(app, "GET", "/api/v1/periods/1")
    assert read.status_code == 200
    assert read.json()["starts"] == "09:00:00"
    assert read.json()["remind_in"] == "PT30M"

    created = _rest(
        app,
        "POST",
        "/api/v1/periods",
        json={"label": "Evening", "starts": "18:15", "remind_in": "0:45"},
    )
    assert created.status_code == 201, created.text
    assert created.json()["starts"] == "18:15:00"
    assert created.json()["remind_in"] == "PT45M"

    refused = _rest(
        app, "POST", "/api/v1/periods", json={"label": "Bad", "starts": "soon"}
    )
    assert refused.status_code == 422


def test_rest_filters_a_range_of_times(tmp_path: Path) -> None:
    app = _api_app(tmp_path)

    response = _rest(
        app,
        "POST",
        "/api/v1/periods/_query",
        json={
            "filters": [
                {"field": "starts", "operator": "gte", "value": "12:00"},
                {"field": "remind_in", "operator": "lte", "value": "PT2H"},
            ],
        },
    )

    assert response.status_code == 200, response.text
    assert [record["label"] for record in response.json()["records"]] == [
        "Afternoon"
    ]


# --- how the values read and are typed ----------------------------------------


def test_the_terminal_parses_what_a_person_types(tmp_path: Path) -> None:
    from tide.tui.form import parse_editor_text

    entity = compile_project(_project(tmp_path, MANAGED_PERIOD)).entity("demo.Period")

    assert parse_editor_text(entity.field("starts"), "9:30") == time(9, 30)
    assert parse_editor_text(entity.field("remind_in"), "1:30") == timedelta(
        hours=1, minutes=30
    )
    assert parse_editor_text(entity.field("starts"), "") is None
    # What does not parse stays a string, so the service names the field.
    assert parse_editor_text(entity.field("starts"), "noon") == "noon"
    assert parse_editor_text(entity.field("remind_in"), "a while") == "a while"


def test_every_renderer_shows_the_short_forms(tmp_path: Path) -> None:
    """Five chains format a value for a person -- two terminal screens, the
    form's input, the lookup, and reports. None may print `1:30:00` or a
    number of seconds."""

    from tide.reporting.fields import FieldFormatter
    from tide.tui import form as tui_form
    from tide.tui import lookup as tui_lookup

    model = compile_project(_project(tmp_path, MANAGED_PERIOD))
    entity = model.entity("demo.Period")
    starts, remind = entity.field("starts"), entity.field("remind_in")
    nine, ninety = time(9, 0), timedelta(hours=1, minutes=30)

    assert tui_form._input_text(starts, nine) == "09:00"
    assert tui_form._input_text(remind, ninety) == "1:30"
    assert tui_lookup._format_value(starts, nine) == "09:00"
    assert tui_lookup._format_value(remind, ninety) == "1:30"

    formatter = FieldFormatter(model, RecordsService(model, InMemoryRepository()))
    assert formatter.scalar(nine) == "09:00"
    assert formatter.scalar(ninety) == "1:30"


def test_the_browse_table_shows_the_short_forms(tmp_path: Path) -> None:
    import asyncio

    from textual.widgets import DataTable

    from textual_support import wait_until

    from tide.tui import TideApp

    project = _project(
        tmp_path,
        MANAGED_PERIOD.replace("expose:\n", "expose:\n  tui: true\n"),
    )
    (project / "views").mkdir()
    (project / "views" / "period-browse.yaml").write_text(
        "view: demo.Period.browse\nentity: demo.Period\nkind: browse\n"
        "columns: [label, starts, remind_in]\n",
        encoding="utf-8",
    )
    (project / "tide.yaml").write_text(
        (project / "tide.yaml").read_text(encoding="utf-8")
        + "views: {paths: [views]}\n",
        encoding="utf-8",
    )
    model = compile_project(project)
    repository = InMemoryRepository()
    repository.seed("demo.Period", PERIODS)
    app = TideApp(
        model,
        RecordsService(model, repository),
        RequestContext(
            Principal("tui:test", roles=frozenset({"operator"})),
            channel=Channel.TUI,
        ),
    )

    async def exercise() -> list[str]:
        async with app.run_test(size=(120, 40)) as pilot:
            table = app.query_one("#records", DataTable)
            await wait_until(
                pilot,
                lambda: table.row_count >= 3,
                description="the period rows",
            )
            return [str(cell) for cell in table.get_row_at(0)]

    cells = asyncio.run(exercise())
    assert cells[2:] == ["09:00", "0:30"]
