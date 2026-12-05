"""A missing value, read the way SQL reads it, everywhere an expression runs.

An expression has two evaluators: the SQL a query is translated to, and the
Python evaluator that serves a record in hand -- a row policy checked again
before a write, a validation rule, a calculated value, the in-memory
repository. A comparison with a missing value is neither true nor false to
SQL: it is *unknown*, `not` keeps it unknown, `and`/`or` decide it only when
the other side does, and a WHERE clause leaves an unknown row out. The
Python evaluator used to answer false, or true, or fail outright, so a row
policy could list a row differently from how it re-checked it.

These tests hold the two to one answer, row for row. ``== null`` and
``!= null`` are the exception SQL makes too: written out, they ask whether
the value is missing, and answer yes or no.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from tide import compile_project
from tide.compiler.expressions import evaluate_expression
from tide.data import (
    FilterCondition,
    InMemoryRepository,
    QuerySpec,
    SortField,
    SQLAlchemyRepository,
)
from tide.presentation import field_is_immutable
from tide.runtime import Channel, Principal, RequestContext
from tide.runtime.errors import AuthorizationError, ValidationFailed
from tide.services import RecordsService

# --- the record in hand -------------------------------------------------------

NOTHING: dict[str, Any] = {"code": None, "name": None, "active": None, "born": None}
ANN: dict[str, Any] = {"code": 7, "name": "Ann", "active": True, "born": date(1990, 3, 5)}


@pytest.mark.parametrize(
    ("expression", "values", "expected"),
    (
        # A comparison with nothing is unknown -- not false, and not an error.
        ("code > 5", NOTHING, None),
        ("code <= 5", NOTHING, None),
        ("code == 7", NOTHING, None),
        ("code != 7", NOTHING, None),
        ("name == name", NOTHING, None),
        ("born < today()", NOTHING, None),
        # Asking whether it is missing is a plain yes or no.
        ("code == null", NOTHING, True),
        ("code != null", NOTHING, False),
        ("null == code", NOTHING, True),
        ("null == code", ANN, False),
        ("null != code", ANN, True),
        ("code == null", ANN, False),
        ("code != null", ANN, True),
        ("null == null", NOTHING, True),
        # `not` of unknown is unknown.
        ("not (code > 5)", NOTHING, None),
        ("not active", NOTHING, None),
        # `and`/`or` are decided by a side that decides them, else unknown.
        ("code > 5 and false", NOTHING, False),
        ("false and code > 5", NOTHING, False),
        ("code > 5 and true", NOTHING, None),
        ("code > 5 or true", NOTHING, True),
        ("code > 5 or false", NOTHING, None),
        ("not (code > 5 and false)", NOTHING, True),
        ("not (code > 5 or false)", NOTHING, None),
        # A chain is each of its links, and-ed.
        ("0 < code < 10", NOTHING, None),
        ("0 < code < 10", ANN, True),
        ("10 < code < 20", ANN, False),
        # Arithmetic with nothing is nothing.
        ("code + 1", NOTHING, None),
        ("code * 2 > 3", NOTHING, None),
        ("-code", NOTHING, None),
        ("name + '!'", NOTHING, None),
        ("round(code)", NOTHING, None),
        ("length(name)", NOTHING, None),
        # A conditional takes its `otherwise` when the condition is unknown.
        ("iif(code >= 100, 'big', 'small')", NOTHING, "small"),
        ("iif(not (code >= 100), 'small', 'big')", NOTHING, "big"),
    ),
)
def test_a_missing_value_reads_as_sql_reads_it(
    expression: str, values: dict[str, Any], expected: Any
) -> None:
    result = evaluate_expression(expression, values)

    if expected is None or isinstance(expected, bool):
        assert result is expected  # unknown is None, never False
    else:
        assert result == expected


def test_a_parameter_that_is_null_asks_whether_the_value_is_missing() -> None:
    """SQL is handed the parameter's value before the row is read, and a
    null there makes `==` an IS NULL test -- so it does here too."""

    assert evaluate_expression("code == $wanted", NOTHING, parameters={"wanted": None}) is True
    assert evaluate_expression("code == $wanted", ANN, parameters={"wanted": None}) is False
    assert evaluate_expression("code != $wanted", ANN, parameters={"wanted": None}) is True


def test_a_side_that_decides_spares_the_rest() -> None:
    """The guard an author writes still guards: once the first part of an
    `and` is false, nothing after it is computed."""

    assert evaluate_expression("code != 0 and 10 / code > 1", {"code": 0}) is False
    assert evaluate_expression("code == 0 or 10 / code > 1", {"code": 0}) is True


# --- the same rows from a query -----------------------------------------------

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: Nulls, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "security: {paths: [security]}\n"
)

ITEM = (
    "entity: demo.Item\n"
    "display: label\n"
    "permissions: {list: demo.all, read: demo.all, create: demo.all, update: demo.all}\n"
    "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  label: {type: string, length: 40}\n"
    "  name: {type: string, length: 40}\n"
    "  code: {type: integer}\n"
    "  active: {type: boolean}\n"
    "  born: {type: date}\n"
    "  note: {type: string, length: 40, immutable_when: 'code > 100'}\n"
    "  band:\n"
    "    type: string\n"
    "    computed: {expression: \"iif(code >= 100, 'big', 'small')\", materialization: virtual}\n"
    "  large:\n"
    "    type: boolean\n"
    "    computed: {expression: 'code >= 100', materialization: virtual}\n"
)

ITEMS = [
    {"id": 1, "label": "one", "name": "Ann", "code": 7, "active": True, "born": date(1990, 3, 5)},
    {"id": 2, "label": "two", "name": None, "code": 150, "active": False, "born": None},
    {"id": 3, "label": "three", "name": "Cy", "code": None, "active": None, "born": date(2026, 12, 6)},
    {"id": 4, "label": "four", "name": None, "code": None, "active": None, "born": None},
]

CASES: tuple[tuple[str, list[int]], ...] = (
    ("code != 7", [2]),
    ("not (code == 7)", [2]),
    ("code < 100", [1]),
    ("not (code >= 100)", [1]),
    ("code == null", [3, 4]),
    ("code != null", [1, 2]),
    # Not the documented spelling, but the compiler accepts it, and a literal
    # is handed to SQL as a value: the two must still agree.
    ("code == None", [3, 4]),
    ("code == null or code < 100", [1, 3, 4]),
    ("code > 5 or name == 'Cy'", [1, 2, 3]),
    ("not active", [2]),
    ("not (active and code > 5)", [2]),
    ("0 < code < 100", [1]),
    ("code * 2 > 100", [2]),
    ("code + 0 == code", [1, 2]),
    ("name == name", [1, 3]),
    ("year(born) < 2000", [1]),
    ("iif(code >= 100, 'big', 'small') == 'small'", [1, 3, 4]),
)


def _project(
    tmp_path: Path,
    *,
    criteria: str | None = None,
    operations: tuple[str, ...] = ("list", "read"),
    validations: str = "",
) -> Path:
    policies = "permissions:\n- demo.all\nroles:\n  operator:\n    grants:\n    - demo.all\n"
    if criteria is not None:
        policies += (
            "row_policies:\n"
            "- id: the_case\n"
            "  entity: demo.Item\n"
            f"  operations: [{', '.join(operations)}]\n"
            f"  criteria: {json.dumps(criteria)}\n"
        )
    project = tmp_path / "nulls"
    for relative, text in (
        ("tide.yaml", MANIFEST),
        ("security/policies.yaml", policies),
        ("models/item.yaml", ITEM + validations),
    ):
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _context() -> RequestContext:
    return RequestContext(
        Principal("tests:operator", roles=frozenset({"operator"})),
        channel=Channel.REST,
        correlation_id="nulls",
    )


def _records(project: Path, adapter: str) -> tuple[RecordsService, Any]:
    model = compile_project(project)
    if adapter == "memory":
        repository: InMemoryRepository | SQLAlchemyRepository = InMemoryRepository()
    else:
        repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        repository.create_schema()
    repository.seed("demo.Item", ITEMS)
    return RecordsService(model, repository), repository


def _close(repository: Any) -> None:
    if isinstance(repository, SQLAlchemyRepository):
        repository.dispose()


def _listed(project: Path, adapter: str, query: QuerySpec | None = None) -> list[dict[str, Any]]:
    records, repository = _records(project, adapter)
    try:
        return list(
            records.query(
                "demo.Item", query or QuerySpec(sort=(SortField("id"),)), _context()
            )
        )
    finally:
        _close(repository)


@pytest.mark.parametrize("adapter", ("memory", "sql"))
@pytest.mark.parametrize(("criteria", "expected"), CASES, ids=[case[0] for case in CASES])
def test_a_rule_over_missing_values_reads_the_same_rows_in_memory_and_in_sql(
    tmp_path: Path, criteria: str, expected: list[int], adapter: str
) -> None:
    listed = _listed(_project(tmp_path, criteria=criteria), adapter)

    assert [row["id"] for row in listed] == expected


@pytest.mark.parametrize("adapter", ("memory", "sql"))
def test_a_calculated_value_is_what_a_filter_on_it_matches(
    tmp_path: Path, adapter: str
) -> None:
    """The gap this closes: `iif` over a missing value read empty on the
    record and took its `otherwise` in the database."""

    project = _project(tmp_path)
    rows = {row["id"]: row for row in _listed(project, adapter)}
    matched = _listed(
        project,
        adapter,
        QuerySpec(filters=(FilterCondition("band", "eq", "small"),), sort=(SortField("id"),)),
    )

    assert [rows[identity]["band"] for identity in (1, 2, 3, 4)] == [
        "small",
        "big",
        "small",
        "small",
    ]
    assert [row["id"] for row in matched] == [1, 3, 4]
    assert [rows[identity]["large"] for identity in (1, 2, 3, 4)] == [False, True, None, None]


# --- rules a record in hand is held to ------------------------------------------


@pytest.mark.parametrize("adapter", ("memory", "sql"))
def test_a_row_a_policy_cannot_vouch_for_is_not_opened_for_update(
    tmp_path: Path, adapter: str
) -> None:
    """`code != 13` cannot say yes about a row with no code. The database
    would not list it as updatable, and the re-check agrees."""

    project = _project(tmp_path, criteria="code != 13", operations=("update",))
    records, repository = _records(project, adapter)
    try:
        records.begin_edit("demo.Item", 1, _context())
        with pytest.raises(AuthorizationError):
            records.begin_edit("demo.Item", 3, _context())
    finally:
        _close(repository)


def test_a_create_a_policy_cannot_vouch_for_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path, criteria="code != 13", operations=("create",))
    records, _repository = _records(project, "memory")
    context = _context()

    with pytest.raises(AuthorizationError):
        records.commit(records.create("demo.Item", context, {"label": "nine"}), context)
    records.commit(records.create("demo.Item", context, {"label": "ten", "code": 1}), context)


def test_an_assertion_about_a_missing_value_is_not_met(tmp_path: Path) -> None:
    """It used to fail the request outright: `code <= 100` over no code was
    an error in the evaluator."""

    project = _project(
        tmp_path,
        validations=(
            "validations:\n"
            "  - id: small_code\n"
            "    assert: 'code <= 100'\n"
            "    message: The code is at most 100\n"
            "    fields: [code]\n"
        ),
    )
    records, _repository = _records(project, "memory")
    context = _context()

    with pytest.raises(ValidationFailed) as failure:
        records.commit(records.create("demo.Item", context, {"label": "nine"}), context)

    assert [issue.rule for issue in failure.value.issues] == ["small_code"]


def test_a_rule_whose_condition_is_unknown_does_not_apply(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        validations=(
            "validations:\n"
            "  - id: large_codes_are_named\n"
            "    when: 'code > 100'\n"
            "    assert: 'name != null'\n"
            "    message: A large code needs a name\n"
        ),
    )
    records, _repository = _records(project, "memory")
    context = _context()

    stored = records.commit(records.create("demo.Item", context, {"label": "nine"}), context)

    assert stored["label"] == "nine"


def test_a_lock_whose_condition_is_unknown_does_not_lock(tmp_path: Path) -> None:
    """`immutable_when: code > 100` locks a field when the condition holds.
    With no code it does not hold -- the renderer and the commit agree."""

    project = _project(tmp_path)
    records, _repository = _records(project, "memory")
    context = _context()
    note = records.model.entity("demo.Item").field("note")

    assert field_is_immutable(note, {"code": None}) is False
    assert field_is_immutable(note, {"code": 150}) is True
    session = records.begin_edit("demo.Item", 3, context)
    session.values["note"] = "changed"
    assert records.commit(session, context)["note"] == "changed"
