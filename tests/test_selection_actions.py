"""An action offered over a selection (XAF's RequireMultipleObjects).

Ruled 2026-12-11, "S1 A, S2 A": an action declaring `selection: multiple`
is the ordinary one-record action, run once per selected row -- the same
handler, the same `enabled_when`, the same locks and validations, its
parameters asked once for the whole set -- and answered per row, as a mass
update is. A row the action does not apply to is refused by name, never
skipped; a stale row refuses alone; only what is wrong with the request
itself -- an action not offered over a selection, no rows, too many rows,
a parameter that does not type, a person who may not run it -- refuses the
whole call before any row runs.

An idempotent action keeps its promise over a selection: each row's key is
derived from the request's, so a retried request answers the rows that
already ran from the record of them, and runs the rest.

`confirm:` is the question a form asks before it runs an action; the doors
that are calls (REST, MCP) are their own confirmation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tide import compile_project
from tide.data import InMemoryRepository
from tide.diagnostics import CompilationFailed
from tide.runtime import Channel, Principal, RequestContext
from tide.runtime.errors import (
    ActionSelectionError,
    AuthorizationError,
    ValidationFailed,
)
from tide.services import ActionService, RecordsService
from tide.services.records import MassUpdateTarget

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: Selection, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "security: {paths: [security]}\n"
)
POLICIES = (
    "permissions:\n"
    "- tp.edit\n"
    "- tp.view\n"
    "- tp.close\n"
    "roles:\n"
    "  operator: {grants: [tp.edit, tp.view, tp.close]}\n"
    "  clerk: {grants: [tp.edit, tp.view]}\n"
)
COURSE = (
    "entity: tp.Course\n"
    "display: title\n"
    "expose:\n"
    "  rest:\n"
    "    path: courses\n"
    "    operations: [list, get, create, update]\n"
    "permissions: {list: tp.view, read: tp.view, create: tp.edit,"
    " update: tp.edit, delete: tp.edit}\n"
    "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  title: {type: string, length: 60, required: true}\n"
    "  status: {type: string, length: 10, default: open}\n"
    "  note: {type: string, length: 60}\n"
    "  version:\n"
    "    type: integer\n"
    "    required: true\n"
    "    default: 1\n"
    "    readonly: true\n"
    "    write: system\n"
    "    concurrency_token: true\n"
    "validations:\n"
    "- id: risky_title\n"
    "  when: \"status == 'closed'\"\n"
    "  assert: \"title != 'Risky'\"\n"
    "  severity: warning\n"
    "  message: Closing a risky course.\n"
    "actions:\n"
    "  close:\n"
    "    label: Close\n"
    "    permission: tp.close\n"
    "    execute: hooks.close\n"
    "    selection: multiple\n"
    "    confirm: Close the selected courses?\n"
    "    enabled_when: \"status == 'open'\"\n"
    "    expose: {rest: true}\n"
    "    idempotent: true\n"
    "    parameters:\n"
    "      note: {type: string}\n"
    "      seats: {type: integer}\n"
    "  rename:\n"
    "    label: Rename\n"
    "    permission: tp.edit\n"
    "    execute: hooks.rename\n"
)
HOOKS = (
    "def close(record, context, payload):\n"
    "    record['status'] = 'closed'\n"
    "    record['note'] = payload.get('note')\n"
    "\n\ndef rename(record, context, payload):\n"
    "    record['title'] = record['title'] + '!'\n"
)

CALLS: list[tuple[Any, dict[str, Any]]] = []


def _project(tmp_path: Path, course: str = COURSE) -> Path:
    project = tmp_path / "selection"
    for relative, text in {
        "tide.yaml": MANIFEST,
        "security/policies.yaml": POLICIES,
        "models/course.yaml": course,
        "hooks.py": HOOKS,
    }.items():
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _context(role: str = "operator") -> RequestContext:
    return RequestContext(
        Principal(f"tests:{role}", roles=frozenset({role})),
        channel=Channel.REST,
        correlation_id="selection",
    )


def _services(tmp_path: Path) -> tuple[RecordsService, ActionService]:
    model = compile_project(_project(tmp_path))
    records = RecordsService(model, InMemoryRepository())
    actions = ActionService(model, records)

    def close(record: dict[str, Any], context: RequestContext, payload: Any) -> None:
        CALLS.append((record["id"], dict(payload)))
        record["status"] = "closed"
        record["note"] = payload.get("note")

    actions.register("hooks.close", close)
    actions.register("hooks.rename", lambda record, context, payload: None)
    for title in ("Radar", "Safety", "Risky"):
        records.commit(records.create("tp.Course", _context(), {"title": title}), _context())
    CALLS.clear()
    return records, actions


def _targets(*rows: tuple[int, Any]) -> list[MassUpdateTarget]:
    return [MassUpdateTarget(identity, version) for identity, version in rows]


# --- the declaration ----------------------------------------------------------


def test_the_selection_and_the_question_are_the_actions_metadata(tmp_path: Path) -> None:
    model = compile_project(_project(tmp_path))

    actions = model.entity("tp.Course").actions
    assert actions["close"]["selection"] == "multiple"
    assert actions["close"]["confirm"] == "Close the selected courses?"
    # One record, and no question, unless the action says otherwise.
    assert actions["rename"].get("selection", "single") == "single"
    assert actions["rename"].get("confirm") is None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("    selection: multiple\n", "    selection: many\n"),
        ("    confirm: Close the selected courses?\n", "    confirm: ''\n"),
    ],
    ids=["unknown-selection", "empty-question"],
)
def test_a_selection_or_question_that_says_nothing_is_refused(
    tmp_path: Path, old: str, new: str
) -> None:
    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, COURSE.replace(old, new)))

    assert {d.code for d in caught.value.diagnostics} == {"TIDE103"}


# --- running it ---------------------------------------------------------------


def test_each_selected_row_runs_the_action_and_answers_in_order(tmp_path: Path) -> None:
    records, actions = _services(tmp_path)

    result = actions.execute_selection(
        "tp.Course",
        "close",
        _targets((2, 1), (1, 1)),
        {"note": "Season over"},
        _context(),
    )

    assert [(o.identity, o.status, o.version) for o in result.outcomes] == [
        (2, "executed", 2),
        (1, "executed", 2),
    ]
    assert (result.executed, result.refused) == (2, 0)
    assert [identity for identity, _ in CALLS] == [2, 1]
    stored = records.get("tp.Course", 1, _context())
    assert (stored["status"], stored["note"]) == ("closed", "Season over")
    assert records.get("tp.Course", 3, _context())["status"] == "open"


def test_a_row_the_action_does_not_apply_to_is_refused_by_name(tmp_path: Path) -> None:
    records, actions = _services(tmp_path)
    actions.execute("tp.Course", "close", 1, {}, _context(), expected_version=1)

    result = actions.execute_selection(
        "tp.Course", "close", _targets((1, 2), (2, 1)), {}, _context()
    )

    refused, executed = result.outcomes
    assert (refused.identity, refused.status, refused.code) == (1, "refused", "action_disabled")
    assert refused.message
    assert (executed.identity, executed.status) == (2, "executed")
    assert (result.executed, result.refused) == (1, 1)


def test_a_stale_row_refuses_alone(tmp_path: Path) -> None:
    _records, actions = _services(tmp_path)

    result = actions.execute_selection(
        "tp.Course", "close", _targets((1, 7), (2, None), (3, 1)), {}, _context()
    )

    assert [(o.identity, o.status, o.code) for o in result.outcomes] == [
        (1, "refused", "stale_version"),
        (2, "refused", "version_precondition_required"),
        # Risky's own warning: the one row the action ran on, and refused.
        (3, "refused", "validation_failed"),
    ]


def test_a_warning_waits_for_its_acknowledgement_row_by_row(tmp_path: Path) -> None:
    records, actions = _services(tmp_path)

    first = actions.execute_selection(
        "tp.Course", "close", _targets((2, 1), (3, 1)), {}, _context()
    )
    safe, risky = first.outcomes
    assert safe.status == "executed"
    assert (risky.status, risky.code) == ("refused", "validation_failed")
    assert [(i.rule, i.severity) for i in risky.issues] == [("risky_title", "warning")]
    assert records.get("tp.Course", 3, _context())["status"] == "open"

    second = actions.execute_selection(
        "tp.Course",
        "close",
        _targets((3, 1)),
        {},
        _context(),
        acknowledged_warnings=frozenset({"risky_title"}),
    )
    (acknowledged,) = second.outcomes
    assert acknowledged.status == "executed"
    assert [issue.rule for issue in acknowledged.notices] == ["risky_title"]


def test_the_parameters_are_typed_once_for_the_whole_set(tmp_path: Path) -> None:
    _records, actions = _services(tmp_path)

    actions.execute_selection(
        "tp.Course", "close", _targets((1, 1), (2, 1)), {"seats": "12"}, _context()
    )

    assert [payload["seats"] for _, payload in CALLS] == [12, 12]


# --- what refuses the whole call ----------------------------------------------


@pytest.mark.parametrize(
    ("action", "targets", "message"),
    [
        ("rename", [(1, 1)], "is not offered over a selection"),
        ("close", [], "at least one"),
        ("close", [(n, 1) for n in range(1, 1_002)], "at most 1000"),
    ],
    ids=["single-record-action", "no-rows", "too-many-rows"],
)
def test_a_request_the_declaration_refuses_runs_no_row(
    tmp_path: Path, action: str, targets: list[tuple[int, int]], message: str
) -> None:
    _records, actions = _services(tmp_path)

    with pytest.raises(ActionSelectionError, match=message):
        actions.execute_selection("tp.Course", action, _targets(*targets), {}, _context())
    assert CALLS == []


def test_a_parameter_that_does_not_type_runs_no_row(tmp_path: Path) -> None:
    _records, actions = _services(tmp_path)

    with pytest.raises(ValidationFailed) as refused:
        actions.execute_selection(
            "tp.Course", "close", _targets((1, 1)), {"seats": "many"}, _context()
        )

    assert {issue.rule for issue in refused.value.issues} == {"action_parameter"}
    assert CALLS == []


def test_a_person_who_may_not_run_it_runs_no_row(tmp_path: Path) -> None:
    _records, actions = _services(tmp_path)

    with pytest.raises(AuthorizationError):
        actions.execute_selection(
            "tp.Course", "close", _targets((1, 1)), {}, _context("clerk")
        )
    assert CALLS == []


# --- an idempotent action -----------------------------------------------------


def test_a_retried_request_answers_what_already_ran_and_runs_the_rest(
    tmp_path: Path,
) -> None:
    records, actions = _services(tmp_path)
    # Row 1 is closed elsewhere first, so the first request refuses it before
    # running anything -- a refusal that leaves its key unspent.
    first = actions.execute_selection(
        "tp.Course",
        "close",
        _targets((2, 1)),
        {"note": "x"},
        _context(),
        idempotency_key="request-1",
    )
    assert first.outcomes[0].status == "executed"

    again = actions.execute_selection(
        "tp.Course",
        "close",
        _targets((2, 1), (1, 1)),
        {"note": "x"},
        _context(),
        idempotency_key="request-1",
    )

    assert [(o.identity, o.status) for o in again.outcomes] == [
        (2, "executed"),
        (1, "executed"),
    ]
    # Row 2 was answered from the record of its first run, not run again.
    assert [identity for identity, _ in CALLS] == [2, 1]
    assert records.get("tp.Course", 2, _context())["version"] == 2


def test_rows_of_one_request_never_share_a_key(tmp_path: Path) -> None:
    _records, actions = _services(tmp_path)

    result = actions.execute_selection(
        "tp.Course",
        "close",
        _targets((1, 1), (2, 1)),
        {},
        _context(),
        idempotency_key="request-2",
    )

    assert [o.status for o in result.outcomes] == ["executed", "executed"]
