"""The scalar functions an expression may call.

A calculated name, a period column, a "last seven days" filter: an
application that already exists says these with a conditional, a little
text building and some calendar arithmetic. Each function here has one
meaning in three places -- the compiler's type check, the Python evaluator
that serves a record in hand, and the SQL a query is translated to -- and
the parity tests hold the last two to the same answer, row for row.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.dialects import mssql

from tide import compile_project
from tide.compiler.expressions import evaluate_expression, validate_expression
from tide.data import InMemoryRepository, QuerySpec, SQLAlchemyRepository, SortField
from tide.model.source import EntitySource
from tide.runtime import Channel, Principal, RequestContext
from tide.services import RecordsService

ENTITY = EntitySource.model_validate(
    {
        "entity": "demo.Person",
        "fields": {
            "id": {"type": "integer", "primary_key": True},
            "first_name": {"type": "string"},
            "last_name": {"type": "string"},
            "code": {"type": "integer"},
            "fee": {"type": "decimal"},
            "active": {"type": "boolean"},
            "born": {"type": "date"},
            "seen": {"type": "datetime"},
            "visits": {"type": "collection", "target": "demo.Visit", "inverse": "person"},
        },
    }
)
VISIT = EntitySource.model_validate(
    {
        "entity": "demo.Visit",
        "fields": {
            "id": {"type": "integer", "primary_key": True},
            "person": {"type": "reference", "target": "demo.Person"},
        },
    }
)


def _validate(expression: str) -> Any:
    return validate_expression(
        expression,
        entity=ENTITY,
        entities={"demo.Person": ENTITY, "demo.Visit": VISIT},
    )


# --- what the compiler accepts, and the type it gives back --------------------


@pytest.mark.parametrize(
    ("expression", "value_type"),
    (
        ("iif(active, 1, 2)", "integer"),
        ("iif(active, 1, 2.5)", "decimal"),
        ("iif(code == null, 'none', first_name)", "string"),
        ("iif(active, born, null)", "date"),
        ("concat(last_name, ', ', first_name)", "string"),
        ("concat(first_name, '-', code)", "string"),
        ("pad_left(code, 3, '0')", "string"),
        ("pad_left(first_name, 10)", "string"),
        ("year(born)", "integer"),
        ("month(seen)", "integer"),
        ("day(born)", "integer"),
        ("add_days(born, 30)", "date"),
        ("add_days(today(), -7)", "date"),
        ("to_date(seen)", "date"),
        ("to_date(born)", "date"),
        ("start_of_week(today())", "date"),
        ("is_empty(last_name)", "boolean"),
        ("is_empty(born)", "boolean"),
        ("concat(year(born), '-', pad_left(month(born), 2, '0'))", "string"),
    ),
)
def test_a_function_call_has_a_type(expression: str, value_type: str) -> None:
    result = _validate(expression)

    assert not result.issues, result.issues
    assert result.value_type == value_type


@pytest.mark.parametrize(
    "expression",
    (
        "iif(code, 1, 2)",  # the condition is not a boolean
        "iif(active, 1)",  # no otherwise
        "iif(active, 'a', 1)",  # the two answers disagree
        "concat()",
        "concat(fee, 'x')",  # a decimal has no one spelling as text
        "concat(born, 'x')",  # nor has a date
        "pad_left(first_name, code, '0')",  # the width is not a literal
        "pad_left(first_name, 3, 'ab')",  # the fill is not one character
        "pad_left(first_name, 0, '0')",
        "pad_left(fee, 3, '0')",
        "year(first_name)",
        "month(code)",
        "add_days(seen, 1)",  # a datetime: say to_date(seen) first
        "add_days(born, 'x')",
        "add_days(born)",
        "to_date(first_name)",
        "start_of_week(seen)",
        "start_of_week()",
        "is_empty(visits)",  # a collection is counted, not tested for emptiness
        "is_empty()",
    ),
)
def test_a_call_the_function_cannot_answer_is_refused(expression: str) -> None:
    codes = {issue.code for issue in _validate(expression).issues}

    assert codes == {"TIDE306"}, _validate(expression).issues


@pytest.mark.parametrize("expression", ("add_days(seen, 1)", "start_of_week(seen)"))
def test_a_datetime_where_a_date_belongs_is_told_what_to_write(expression: str) -> None:
    (issue,) = _validate(expression).issues

    assert "to_date(" in issue.message


def test_an_unknown_function_is_still_refused_by_name() -> None:
    codes = {issue.code for issue in _validate("ToStr(code)").issues}

    assert "TIDE302" in codes


def test_dependencies_are_read_through_a_call() -> None:
    result = _validate("iif(is_empty(last_name), first_name, concat(last_name, ' ', first_name))")

    assert set(result.dependencies) == {"first_name", "last_name"}


# --- the record in hand -------------------------------------------------------

ANN = {
    "first_name": "Ann",
    "last_name": "Doe",
    "code": 7,
    "fee": Decimal("10.00"),
    "active": True,
    "born": date(1990, 3, 5),  # a Monday
    "seen": datetime(2026, 12, 1, 10, 30),
}
NOBODY: dict[str, Any] = {
    "first_name": None,
    "last_name": None,
    "code": None,
    "fee": None,
    "active": None,
    "born": None,
    "seen": None,
}


@pytest.mark.parametrize(
    ("expression", "expected"),
    (
        ("iif(active, 'yes', 'no')", "yes"),
        ("iif(code > 10, 'big', 'small')", "small"),
        ("concat(last_name, ', ', first_name)", "Doe, Ann"),
        ("concat(first_name, '-', code)", "Ann-7"),
        ("pad_left(code, 3, '0')", "007"),
        ("pad_left(first_name, 2, '*')", "Ann"),  # never shortened
        ("pad_left(first_name, 5)", "  Ann"),
        ("year(born)", 1990),
        ("month(born)", 3),
        ("day(born)", 5),
        ("year(seen)", 2026),
        ("add_days(born, 30)", date(1990, 4, 4)),
        ("add_days(born, -5)", date(1990, 2, 28)),
        ("to_date(seen)", date(2026, 12, 1)),
        ("to_date(born)", date(1990, 3, 5)),
        ("start_of_week(born)", date(1990, 3, 5)),
        ("start_of_week(add_days(born, 6))", date(1990, 3, 5)),  # a Sunday
        ("start_of_week(add_days(born, 7))", date(1990, 3, 12)),
        ("is_empty(last_name)", False),
        ("concat(year(born), '-', pad_left(month(born), 2, '0'))", "1990-03"),
    ),
)
def test_a_function_answers_for_a_record(expression: str, expected: Any) -> None:
    assert evaluate_expression(expression, ANN) == expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    (
        ("iif(active, 'yes', 'no')", "no"),  # an unknown condition is not a yes
        ("concat(last_name, first_name)", ""),
        ("concat(last_name, 'x', code)", "x"),
        ("pad_left(code, 3, '0')", None),
        ("year(born)", None),
        ("add_days(born, 1)", None),
        ("to_date(seen)", None),
        ("start_of_week(born)", None),
        ("is_empty(last_name)", True),
        ("is_empty(born)", True),
    ),
)
def test_a_function_meets_a_value_that_is_not_there(expression: str, expected: Any) -> None:
    assert evaluate_expression(expression, NOBODY) == expected


def test_an_empty_text_is_empty() -> None:
    assert evaluate_expression("is_empty(last_name)", {"last_name": ""}) is True


def test_iif_only_computes_the_answer_it_gives() -> None:
    """The reason to write a conditional at all: the other branch may not be
    computable for this record."""

    values = {"code": 0, "fee": Decimal("10")}

    assert evaluate_expression("iif(code == 0, 0, fee / code)", values) == 0


# --- the same answer from a query ---------------------------------------------

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: Functions, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "security: {paths: [security]}\n"
)

PERSON = (
    "entity: demo.Person\n"
    "display: first_name\n"
    "permissions: {list: demo.all, read: demo.all, create: demo.all, update: demo.all}\n"
    "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  first_name: {type: string, length: 40, required: true}\n"
    "  last_name: {type: string, length: 40}\n"
    "  nickname: {type: string, length: 40}\n"
    "  code: {type: integer}\n"
    "  born: {type: date}\n"
    "  seen: {type: datetime}\n"
    "  full_name:\n"
    "    type: string\n"
    "    computed:\n"
    "      expression: \"concat(last_name, iif(is_empty(last_name), '', ' '), first_name)\"\n"
    "      materialization: virtual\n"
    "  period:\n"
    "    type: string\n"
    "    computed:\n"
    "      expression: \"concat(year(born), '-', pad_left(month(born), 2, '0'))\"\n"
    "      materialization: virtual\n"
)

PEOPLE = [
    {
        "id": 1,
        "first_name": "Ann",
        "last_name": "Doe",
        "nickname": "",
        "code": 7,
        "born": date(1990, 3, 5),  # Monday
        "seen": datetime(2026, 12, 1, 10, 30),
    },
    {
        "id": 2,
        "first_name": "Bob",
        "last_name": None,
        "nickname": None,
        "code": 123,
        "born": date(1985, 12, 31),  # Tuesday
        "seen": None,
    },
    {
        "id": 3,
        "first_name": "Cy",
        "last_name": "Roe",
        "nickname": "cy",
        "code": None,
        "born": None,
        "seen": datetime(2026, 12, 5, 23, 59),
    },
    {
        "id": 4,
        "first_name": "Di",
        "last_name": "Poe",
        "nickname": "dee",
        "code": 40,
        "born": date(2026, 12, 6),  # Sunday
        "seen": datetime(2026, 12, 6, 0, 0),
    },
]

CASES: tuple[tuple[str, list[int]], ...] = (
    ("iif(code == null, 0, code) > 10", [2, 4]),
    ("iif(born == null, 'unknown', 'known') == 'unknown'", [3]),
    ("concat(last_name, ', ', first_name) == 'Doe, Ann'", [1]),
    ("concat(last_name, first_name) == 'Bob'", [2]),
    ("concat(first_name, '-', code) == 'Ann-7'", [1]),
    ("concat(first_name, '-', code) == 'Cy-'", [3]),
    ("pad_left(code, 3, '0') == '007'", [1]),
    ("pad_left(code, 2, '0') == '123'", [2]),
    ("pad_left(first_name, 5, '*') == '**Ann'", [1]),
    ("pad_left(first_name, 4) == ' Ann'", [1]),
    ("year(born) == 1990", [1]),
    ("month(born) == 12", [2, 4]),
    ("day(born) == 5", [1]),
    ("year(seen) == 2026 and day(seen) == 1", [1]),
    ("concat(year(born), '-', pad_left(month(born), 2, '0')) == '1990-03'", [1]),
    ("born != null and add_days(born, 1) > born", [1, 2, 4]),
    ("day(add_days(born, -5)) == 28", [1]),
    ("month(add_days(born, 1)) == 1", [2]),
    ("seen != null and born != null and to_date(seen) > born", [1]),
    ("to_date(seen) == born", [4]),
    ("day(to_date(seen)) == 5", [3]),
    ("born != null and start_of_week(born) == born", [1]),
    ("day(start_of_week(born)) == 30", [2, 4]),
    ("month(start_of_week(born)) == 11", [4]),
    ("is_empty(nickname)", [1, 2]),
    ("not is_empty(last_name)", [1, 3, 4]),
    ("is_empty(born)", [3]),
    ("add_days(today(), -7) < today() and start_of_week(today()) <= today()", [1, 2, 3, 4]),
)


def _project(tmp_path: Path, criteria: str | None = None) -> Path:
    policies = "permissions:\n- demo.all\nroles:\n  operator:\n    grants:\n    - demo.all\n"
    if criteria is not None:
        policies += (
            "row_policies:\n"
            "- id: the_case\n"
            "  entity: demo.Person\n"
            "  operations: [list, read]\n"
            f"  criteria: {json.dumps(criteria)}\n"
        )
    project = tmp_path / "functions"
    for relative, text in (
        ("tide.yaml", MANIFEST),
        ("security/policies.yaml", policies),
        ("models/person.yaml", PERSON),
    ):
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _context() -> RequestContext:
    return RequestContext(
        Principal("tests:operator", roles=frozenset({"operator"})),
        channel=Channel.REST,
        correlation_id="functions",
    )


def _listed(tmp_path: Path, criteria: str | None, adapter: str) -> list[dict[str, Any]]:
    model = compile_project(_project(tmp_path, criteria))
    if adapter == "memory":
        repository: InMemoryRepository | SQLAlchemyRepository = InMemoryRepository()
    else:
        repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        repository.create_schema()
    try:
        repository.seed("demo.Person", PEOPLE)
        return list(
            RecordsService(model, repository).query(
                "demo.Person", QuerySpec(sort=(SortField("id"),)), _context()
            )
        )
    finally:
        if isinstance(repository, SQLAlchemyRepository):
            repository.dispose()


@pytest.mark.parametrize("adapter", ("memory", "sql"))
@pytest.mark.parametrize(("criteria", "expected"), CASES, ids=[case[0] for case in CASES])
def test_a_rule_reads_the_same_rows_in_memory_and_in_sql(
    tmp_path: Path, criteria: str, expected: list[int], adapter: str
) -> None:
    assert [row["id"] for row in _listed(tmp_path, criteria, adapter)] == expected


@pytest.mark.parametrize("adapter", ("memory", "sql"))
def test_a_calculated_field_is_built_from_functions(tmp_path: Path, adapter: str) -> None:
    rows = {row["id"]: row for row in _listed(tmp_path, None, adapter)}

    assert rows[1]["full_name"] == "Doe Ann"
    assert rows[2]["full_name"] == "Bob"  # no surname, and no stray space
    assert rows[1]["period"] == "1990-03"
    assert rows[2]["period"] == "1985-12"


def test_every_function_translates_for_sql_server(tmp_path: Path) -> None:
    """Compiled, not run: the parity cases above run on SQLite. What SQL
    Server is asked is pinned here so a dialect regression is visible."""

    model = compile_project(_project(tmp_path))
    repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
    try:
        statement = repository._query_statement(
            "demo.Person",
            QuerySpec(),
            row_criteria=tuple(criteria for criteria, _expected in CASES),
        )
        sql = " ".join(str(statement.compile(dialect=mssql.dialect())).upper().split())
    finally:
        repository.dispose()

    assert "CASE WHEN" in sql
    assert "DATEPART(YEAR" in sql and "DATEPART(MONTH" in sql and "DATEPART(DAY" in sql
    assert "DATEADD(DAY" in sql
    assert "CAST(DEMO_PERSON.SEEN AS DATE)" in sql
    assert "DATEDIFF(DAY" in sql  # start_of_week, independent of DATEFIRST
    assert "RIGHT(" in sql and "LEN(" in sql
    assert "NVARCHAR" in sql  # a number joins text as national characters
    # SQLite's spellings must not leak into the other dialect.
    assert "SUBSTR(" not in sql and "||" not in sql and "STRFTIME" not in sql
