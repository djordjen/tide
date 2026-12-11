"""A validation answered by the application's Python (`handler:`).

The documented escape hatch for a rule an expression cannot say -- an
unusual algorithm, a lookup -- and until 2026-12-11 a dead one: compiled,
checked to name a function, and run by nothing (ruled "V A": make it true,
and refuse `run:`, which nothing read either).

A validation names `handler: hooks.seats_fit_the_room` instead of `assert`;
the application's `runtime.py` registers it (`records.register_validation`)
as it registers a save hook, and the server will not start without it. It
is handed the save hook's `SaveEvent` -- the record as saved (a copy: a
validation changes nothing), as stored, who is saving, `read` -- and answers
whether the rule holds. Everything else is the validation's: `when` decides
whether it is asked, `message` and `fields` say what is wrong, `severity`
decides whether it refuses.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import pytest

from test_save_hook import COURSE, HOOKS, SEAT, _context, _project
from tide import compile_project
from tide.data import InMemoryRepository
from tide.diagnostics import CompilationFailed
from tide.runtime.application import (
    ApplicationRuntimeError,
    verify_runtime_registrations,
)
from tide.runtime.errors import ValidationFailed
from tide.services import ActionService, RecordsService, SaveEvent

ROOM_RULE = (
    "validations:\n"
    "- id: seats_fit_the_room\n"
    "  when: \"status == 'open'\"\n"
    "  handler: hooks.seats_fit_the_room\n"
    "  message: The room cannot seat everyone.\n"
    "  fields: [seats]\n"
)

SEAT_RULE = (
    "- id: seat_has_a_known_rank\n"
    "  handler: hooks.seat_has_a_known_rank\n"
    "  message: The seat's rank is not one we train.\n"
    "  fields: [rank]\n"
)

VALIDATING_HOOKS = HOOKS + (
    "\n\ndef seats_fit_the_room(event):\n"
    "    return True\n"
    "\n\ndef seat_has_a_known_rank(event):\n"
    "    return True\n"
)

EVENTS: list[SaveEvent] = []


def _files(course: str = COURSE + ROOM_RULE, seat: str = SEAT + SEAT_RULE) -> dict[str, str]:
    return {
        "models/course.yaml": course,
        "models/seat.yaml": seat,
        "hooks.py": VALIDATING_HOOKS,
    }


def _records(
    tmp_path: Path,
    room: Callable[[SaveEvent], bool] = lambda event: True,
    rank: Callable[[SaveEvent], bool] = lambda event: True,
) -> RecordsService:
    model = compile_project(_project(tmp_path, **_files()))
    records = RecordsService(model, InMemoryRepository())
    records.register_save_hook("hooks.number_seats", lambda event: None)
    records.register_validation("hooks.seats_fit_the_room", lambda event: True)
    records.register_validation("hooks.seat_has_a_known_rank", lambda event: True)
    for name in ("Master", "Cadet"):
        records.commit(records.create("tp.Rank", _context(), {"name": name}), _context())
    records.commit(
        records.create(
            "tp.Course",
            _context(),
            {"title": "Safety", "seats": [{"name": "Ana", "seat_no": 1, "rank": 1}]},
        ),
        _context(),
    )

    def watching(check: Callable[[SaveEvent], bool]) -> Callable[[SaveEvent], bool]:
        def answer(event: SaveEvent) -> bool:
            EVENTS.append(event)
            return check(event)

        return answer

    records.register_validation("hooks.seats_fit_the_room", watching(room))
    records.register_validation("hooks.seat_has_a_known_rank", watching(rank))
    EVENTS.clear()
    return records


def _edit(records: RecordsService, change: Callable[[dict[str, Any]], None], **options: Any) -> dict[str, Any]:
    session = records.begin_edit("tp.Course", 1, _context())
    change(session.values)
    return records.commit(session, _context(), **options)


def _too_many(event: SaveEvent) -> bool:
    return len(event.record["seats"]) <= 2


# --- the declaration ----------------------------------------------------------


def test_the_handler_is_the_validations_metadata(tmp_path: Path) -> None:
    model = compile_project(_project(tmp_path, **_files()))

    (rule,) = model.entity("tp.Course").metadata["validations"]
    assert rule["handler"] == "hooks.seats_fit_the_room"
    assert "assert" not in rule


@pytest.mark.parametrize(
    ("rule", "code", "message"),
    [
        (
            ROOM_RULE + "  assert: \"title != null\"\n",
            "TIDE222",
            "a validation is answered by assert or by handler, not both",
        ),
        (
            ROOM_RULE.replace("  handler: hooks.seats_fit_the_room\n", ""),
            "TIDE222",
            "validation requires either assert or handler",
        ),
        (
            ROOM_RULE.replace("hooks.seats_fit_the_room", "hooks.nothing"),
            "TIDE225",
            "handler function 'nothing' does not exist in 'hooks'",
        ),
        (
            ROOM_RULE + "  run: [before_commit]\n",
            "TIDE102",
            "run",
        ),
    ],
    ids=["both", "neither", "no-such-function", "run"],
)
def test_a_validation_that_cannot_be_answered_is_refused(
    tmp_path: Path, rule: str, code: str, message: str
) -> None:
    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, **_files(course=COURSE + rule)))

    found = [d for d in caught.value.diagnostics if d.code == code]
    assert found, [(d.code, d.message) for d in caught.value.diagnostics]
    # An unknown key is named by where it sits, not in the message.
    assert message in found[0].message or found[0].path[-1] == message


def test_a_declared_handler_nothing_registered_stops_the_start(tmp_path: Path) -> None:
    model = compile_project(_project(tmp_path, **_files()))
    records = RecordsService(model, InMemoryRepository())
    records.register_save_hook("hooks.number_seats", lambda event: None)
    records.register_validation("hooks.seats_fit_the_room", lambda event: True)
    actions = ActionService(model, records)
    actions.register("hooks.close_course", lambda record, context, payload: None)

    with pytest.raises(ApplicationRuntimeError, match="hooks.seat_has_a_known_rank"):
        verify_runtime_registrations(model, records, actions)

    records.register_validation("hooks.seat_has_a_known_rank", lambda event: True)
    verify_runtime_registrations(model, records, actions)
    assert records.registered_validations == frozenset(
        {"hooks.seats_fit_the_room", "hooks.seat_has_a_known_rank"}
    )


# --- what it answers ----------------------------------------------------------


def test_a_rule_that_does_not_hold_refuses_the_save(tmp_path: Path) -> None:
    records = _records(tmp_path, room=_too_many)

    _edit(records, lambda values: values["seats"].append({"name": "Bo", "seat_no": 2}))
    with pytest.raises(ValidationFailed) as refused:
        _edit(records, lambda values: values["seats"].append({"name": "Cy", "seat_no": 3}))

    (issue,) = refused.value.issues
    assert (issue.rule, issue.message, issue.fields, issue.severity) == (
        "seats_fit_the_room",
        "The room cannot seat everyone.",
        ("seats",),
        "error",
    )
    assert len(records.get("tp.Course", 1, _context())["seats"]) == 2


def test_the_handler_is_handed_the_record_as_saved_and_as_stored(tmp_path: Path) -> None:
    records = _records(tmp_path)

    _edit(records, lambda values: values.update(title="Navigation"))

    room = [event for event in EVENTS if event.entity == "tp.Course"]
    (event,) = room
    assert event.record["title"] == "Navigation"
    # After the change rules and the save hook: what the save will store.
    assert event.record["note"] == "Navigation"
    assert event.stored is not None and event.stored["title"] == "Safety"
    assert event.context.principal.identifier == "tests:operator"
    assert event.read("tp.Rank", 2)["name"] == "Cadet"


def test_a_new_record_has_nothing_stored(tmp_path: Path) -> None:
    records = _records(tmp_path)

    records.commit(records.create("tp.Course", _context(), {"title": "Radar"}), _context())

    (event,) = [event for event in EVENTS if event.entity == "tp.Course"]
    assert event.is_new


def test_a_validation_changes_nothing(tmp_path: Path) -> None:
    def meddling(event: SaveEvent) -> bool:
        event.record["title"] = "Changed by a check"
        return True

    records = _records(tmp_path, room=meddling)
    stored = _edit(records, lambda values: values.update(note="x"))

    assert stored["title"] == "Safety"


def test_when_decides_whether_it_is_asked(tmp_path: Path) -> None:
    records = _records(tmp_path, room=lambda event: False)

    _edit(records, lambda values: values.update(status="closed"))

    assert [event.entity for event in EVENTS] == ["tp.Seat"]


def test_a_warning_waits_for_its_acknowledgement(tmp_path: Path) -> None:
    course = COURSE + ROOM_RULE + "  severity: warning\n"
    model = compile_project(_project(tmp_path, **_files(course=course)))
    records = RecordsService(model, InMemoryRepository())
    records.register_save_hook("hooks.number_seats", lambda event: None)
    records.register_validation("hooks.seats_fit_the_room", lambda event: False)
    records.register_validation("hooks.seat_has_a_known_rank", lambda event: True)

    with pytest.raises(ValidationFailed):
        records.commit(records.create("tp.Course", _context(), {"title": "A"}), _context())
    session = records.create("tp.Course", _context(), {"title": "A"})
    records.commit(
        session, _context(), acknowledged_warnings=frozenset({"seats_fit_the_room"})
    )

    assert [issue.rule for issue in session.notices] == ["seats_fit_the_room"]


def test_a_line_is_asked_about_as_a_line(tmp_path: Path) -> None:
    records = _records(tmp_path, rank=lambda event: event.record.get("rank") != 2)

    with pytest.raises(ValidationFailed) as refused:
        _edit(
            records,
            lambda values: values["seats"].append({"name": "Bo", "seat_no": 2, "rank": 2}),
        )

    (issue,) = refused.value.issues
    assert issue.rule == "seat_has_a_known_rank"
    seats = [event for event in EVENTS if event.entity == "tp.Seat"]
    stored_ana, new_bo = seats
    assert stored_ana.stored is not None and stored_ana.stored["name"] == "Ana"
    assert new_bo.is_new and new_bo.record["name"] == "Bo"


def test_a_handler_that_fails_stores_nothing(tmp_path: Path) -> None:
    def failing(event: SaveEvent) -> bool:
        raise RuntimeError("the check broke")

    records = _records(tmp_path, room=failing)
    with pytest.raises(RuntimeError, match="the check broke"):
        _edit(records, lambda values: values.update(title="Radar"))

    assert records.get("tp.Course", 1, _context())["title"] == "Safety"
