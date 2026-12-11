"""An entity's Python save hook: XAF's OnSaving, held to the record.

An entity names one function, `on_save: hooks.number_seats`, and the
application's `runtime.py` registers it as it registers an action's
handler (`records.register_save_hook`). Every save of that entity calls
it -- the form, REST, MCP, a mass update and an action all arrive there --
with a `SaveEvent`: the record as the save holds it, its own lines
included, to change in place; the record as stored (None for a new one);
the request's context; and `read`, which answers another record as
stored. It may change the record and its own lines and nothing else
(ruled 2026-12-11, "L3 A"): there is nothing in its hands that writes.

It runs after the change rules and before what is required is asked, so
what it writes is typed, checked and validated as everything else the
save holds is. It writes with an action's reach -- a field only the
application writes (`write: action_only`) included -- but never past the
person's own grants, a lock, a system-owned field or the key.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Iterator

import pytest
from fastapi.testclient import TestClient

from tide import compile_project
from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app
from tide.data import InMemoryRepository, SQLAlchemyRepository
from tide.diagnostics import CompilationFailed
from tide.runtime import Channel, Principal, RequestContext
from tide.runtime.application import (
    ApplicationRuntimeError,
    verify_runtime_registrations,
)
from tide.runtime.errors import (
    AuthorizationError,
    ImmutableFieldError,
    ValidationFailed,
)
from tide.services import ActionService, RecordsService, SaveEvent
from tide.services.records import MassUpdateTarget

TOKEN = "save-hook-token-0123456789abcdef"

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: SaveHook, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "security: {paths: [security]}\n"
)

POLICIES = (
    "permissions:\n"
    "- tp.all\n"
    "- tp.edit\n"
    "- tp.view\n"
    "roles:\n"
    "  operator: {grants: [tp.all, tp.edit, tp.view]}\n"
    "  clerk: {grants: [tp.edit, tp.view]}\n"
    "field_policies:\n"
    "- entity: tp.Course\n"
    "  field: secret\n"
    "  write: tp.all\n"
    "- entity: tp.Rank\n"
    "  field: priority\n"
    "  read: tp.all\n"
)

GRANTS = (
    "permissions: {list: tp.view, read: tp.view, create: tp.edit,"
    " update: tp.edit, delete: tp.all}\n"
)

RANK = (
    "entity: tp.Rank\n"
    "display: name\n"
    + GRANTS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  name: {type: string, length: 20, required: true}\n"
    "  priority: {type: integer}\n"
)

COURSE = (
    "entity: tp.Course\n"
    "expose:\n"
    "  rest:\n"
    "    path: courses\n"
    "    operations: [list, get, create, update]\n"
    + GRANTS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  title: {type: string, length: 60, required: true}\n"
    "  note: {type: string, length: 60}\n"
    "  status: {type: string, length: 10, default: open}\n"
    "  code: {type: string, length: 20, readonly: true, write: action_only}\n"
    "  serial: {type: string, length: 20, readonly: true, write: system}\n"
    "  secret: {type: string, length: 20}\n"
    "  room:\n"
    "    type: string\n"
    "    length: 20\n"
    "    immutable_when: \"status == 'closed'\"\n"
    "  seats:\n"
    "    type: collection\n"
    "    target: tp.Seat\n"
    "    inverse: course\n"
    "    cascade: [create, update]\n"
    "    orphan_delete: true\n"
    "on_save: hooks.number_seats\n"
    "on_change:\n"
    "- when: [title]\n"
    "  set: {note: title}\n"
    "actions:\n"
    "  close:\n"
    "    label: Close\n"
    "    permission: tp.edit\n"
    "    execute: hooks.close_course\n"
)

SEAT = (
    "entity: tp.Seat\n"
    + GRANTS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  name: {type: string, length: 60, required: true}\n"
    "  seat_no: {type: integer, required: true}\n"
    "  level: {type: string, length: 10, default: basic}\n"
    "  rank: {type: reference, target: tp.Rank, storage: rank_id}\n"
    "  twice:\n"
    "    type: integer\n"
    "    readonly: true\n"
    "    computed: {expression: \"seat_no * 2\", materialization: stored}\n"
    "  course:\n"
    "    type: reference\n"
    "    target: tp.Course\n"
    "    storage: course_id\n"
    "    inverse: seats\n"
    "    required: true\n"
    "    on_delete: cascade\n"
    "validations:\n"
    "- id: seat_numbers_start_at_one\n"
    "  assert: seat_no >= 1\n"
    "  message: Seats are numbered from 1.\n"
    "  fields: [seat_no]\n"
)

HOOKS = (
    "def number_seats(event):\n"
    "    pass\n"
    "\n"
    "\n"
    "def close_course(record, context, payload):\n"
    "    record['status'] = 'closed'\n"
)


def _project(tmp_path: Path, **replacements: str) -> Path:
    project = tmp_path / "save-hook"
    files = {
        "tide.yaml": MANIFEST,
        "security/policies.yaml": POLICIES,
        "models/rank.yaml": RANK,
        "models/course.yaml": COURSE,
        "models/seat.yaml": SEAT,
        "hooks.py": HOOKS,
    }
    files.update(replacements)
    for relative, text in files.items():
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _context(role: str = "operator") -> RequestContext:
    return RequestContext(
        Principal(f"tests:{role}", roles=frozenset({role})),
        channel=Channel.REST,
        correlation_id="save-hook",
    )


Hook = Callable[[SaveEvent], None]
EVENTS: list[SaveEvent] = []


def _numbering(event: SaveEvent) -> None:
    """Number the seats 1, 2, 3... in the order their numbers put them."""

    EVENTS.append(event)
    seats = event.record.get("seats") or []
    ordered = sorted(
        enumerate(seats),
        key=lambda pair: (pair[1].get("seat_no") is None, pair[1].get("seat_no") or 0, pair[0]),
    )
    for number, (_, seat) in enumerate(ordered, start=1):
        seat["seat_no"] = number


def _service(tmp_path: Path, backend: str = "memory", hook: Hook = _numbering) -> RecordsService:
    model = compile_project(_project(tmp_path))
    if backend == "memory":
        repository: InMemoryRepository | SQLAlchemyRepository = InMemoryRepository()
    else:
        repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        repository.create_schema()
    service = RecordsService(model, repository)
    service.register_save_hook("hooks.number_seats", lambda event: None)
    for name, priority in (("Master", 1), ("Cadet", 9)):
        service.commit(
            service.create("tp.Rank", _context(), {"name": name, "priority": priority}),
            _context(),
        )
    service.commit(
        service.create(
            "tp.Course",
            _context(),
            {
                "title": "Safety",
                "seats": [
                    {"name": "Ana", "seat_no": 1, "rank": 1},
                    {"name": "Bo", "seat_no": 2, "rank": 2},
                    {"name": "Cy", "seat_no": 3, "rank": 2},
                ],
            },
        ),
        _context(),
    )
    service.register_save_hook("hooks.number_seats", hook)
    EVENTS.clear()
    return service


@pytest.fixture(params=("memory", "sql"))
def records(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[RecordsService]:
    service = _service(tmp_path, request.param)
    yield service
    if isinstance(service.repository, SQLAlchemyRepository):
        service.repository.dispose()


def _seats(records: RecordsService) -> list[tuple[str, int]]:
    course = records.get("tp.Course", 1, _context())
    return sorted((seat["name"], seat["seat_no"]) for seat in course["seats"])


def _edit(records: RecordsService, change: Callable[[dict[str, Any]], None], role: str = "operator") -> dict[str, Any]:
    session = records.begin_edit("tp.Course", 1, _context(role))
    change(session.values)
    return records.commit(session, _context(role))


# --- the declaration ----------------------------------------------------------


def test_the_hook_is_the_entitys_metadata(tmp_path: Path) -> None:
    model = compile_project(_project(tmp_path))

    assert model.entity("tp.Course").metadata["on_save"] == "hooks.number_seats"


@pytest.mark.parametrize(
    ("course", "seat", "code", "message"),
    [
        (
            COURSE.replace("on_save: hooks.number_seats", "on_save: number_seats"),
            SEAT,
            "TIDE220",
            "a save hook must be a qualified dotted name",
        ),
        (
            COURSE.replace("on_save: hooks.number_seats", "on_save: nowhere.number_seats"),
            SEAT,
            "TIDE223",
            "handler module 'nowhere' does not exist inside the project",
        ),
        (
            COURSE.replace("on_save: hooks.number_seats", "on_save: hooks.renumber"),
            SEAT,
            "TIDE225",
            "",
        ),
        (
            COURSE,
            SEAT + "on_save: hooks.number_seats\n",
            "TIDE312",
            "tp.Seat is saved with its owner's record (tp.Course); declare the"
            " hook on the owner, which may change its lines",
        ),
    ],
)
def test_a_hook_that_cannot_run_is_refused(
    tmp_path: Path, course: str, seat: str, code: str, message: str
) -> None:
    with pytest.raises(CompilationFailed) as caught:
        compile_project(
            _project(tmp_path, **{"models/course.yaml": course, "models/seat.yaml": seat})
        )

    found = [d for d in caught.value.diagnostics if d.code == code]
    assert found, [d.code for d in caught.value.diagnostics]
    assert message in found[0].message


def test_a_declared_hook_nothing_registered_stops_the_start(tmp_path: Path) -> None:
    model = compile_project(_project(tmp_path))
    records = RecordsService(model, InMemoryRepository())
    actions = ActionService(model, records)
    actions.register("hooks.close_course", lambda record, context, payload: None)

    with pytest.raises(ApplicationRuntimeError, match="hooks.number_seats"):
        verify_runtime_registrations(model, records, actions)

    records.register_save_hook("hooks.number_seats", _numbering)
    verify_runtime_registrations(model, records, actions)
    assert records.registered_save_hooks == frozenset({"hooks.number_seats"})


# --- what the hook is handed --------------------------------------------------


def test_the_hook_gets_the_record_as_stored_and_as_saved(records: RecordsService) -> None:
    _edit(records, lambda values: values.update(title="Navigation"))

    (event,) = EVENTS
    assert event.entity == "tp.Course"
    assert not event.is_new
    assert event.stored is not None and event.stored["title"] == "Safety"
    # The change rules have run: the note followed the title.
    assert event.record["title"] == "Navigation"
    assert event.record["note"] == "Navigation"
    assert [seat["name"] for seat in event.record["seats"]] == ["Ana", "Bo", "Cy"]
    assert event.context.principal.identifier == "tests:operator"


def test_a_new_record_has_nothing_stored(records: RecordsService) -> None:
    records.commit(
        records.create("tp.Course", _context(), {"title": "Radar", "seats": []}),
        _context(),
    )

    (event,) = EVENTS
    assert event.is_new
    assert event.stored is None


def test_the_hook_reads_another_record_as_stored(tmp_path: Path) -> None:
    seen: list[Any] = []

    def reading(event: SaveEvent) -> None:
        seen.append(event.read("tp.Rank", 2))
        seen.append(event.read("tp.Rank", 99))

    records = _service(tmp_path, hook=reading)
    # The clerk may not read a rank's priority; the hook, like a rule, may.
    _edit(records, lambda values: values.update(title="Radar"), role="clerk")

    assert seen[0]["name"] == "Cadet"
    assert seen[0]["priority"] == 9
    assert seen[1] is None


# --- what it may change -------------------------------------------------------


def test_removing_a_line_closes_the_gap(records: RecordsService) -> None:
    _edit(records, lambda values: values["seats"].pop(1))

    assert _seats(records) == [("Ana", 1), ("Cy", 2)]


def test_a_line_the_hook_adds_starts_as_any_new_line(tmp_path: Path) -> None:
    def adding(event: SaveEvent) -> None:
        event.record["seats"].append({"name": "Dee", "seat_no": 4})

    records = _service(tmp_path, hook=adding)
    _edit(records, lambda values: None)

    course = records.get("tp.Course", 1, _context())
    (dee,) = [seat for seat in course["seats"] if seat["name"] == "Dee"]
    assert dee["level"] == "basic"
    assert dee["seat_no"] == 4


def test_a_line_the_hook_removes_is_gone(tmp_path: Path) -> None:
    def removing(event: SaveEvent) -> None:
        event.record["seats"][:] = [
            seat for seat in event.record["seats"] if seat["name"] != "Bo"
        ]

    records = _service(tmp_path, hook=removing)
    _edit(records, lambda values: None)

    assert [name for name, _ in _seats(records)] == ["Ana", "Cy"]


def test_the_hook_may_write_what_only_the_application_writes(tmp_path: Path) -> None:
    def coding(event: SaveEvent) -> None:
        event.record["code"] = "C-" + event.record["title"][:3].upper()

    records = _service(tmp_path, hook=coding)
    stored = _edit(records, lambda values: values.update(title="Radar"), role="clerk")

    assert stored["code"] == "C-RAD"


@pytest.mark.parametrize(
    ("write", "role", "error"),
    [
        (lambda record: record.update(secret="x"), "clerk", AuthorizationError),
        (lambda record: record.update(serial="S-1"), "operator", ImmutableFieldError),
        (lambda record: record.update(id=7), "operator", ImmutableFieldError),
        (lambda record: record["seats"][0].update(id=999), "operator", ValidationFailed),
        (lambda record: record.update(nothing=1), "operator", ValidationFailed),
    ],
    ids=["past-a-grant", "system-owned", "the-key", "a-line-not-its-own", "unknown"],
)
def test_the_hook_is_held_to_what_the_save_may_write(
    tmp_path: Path, write: Callable[[dict[str, Any]], None], role: str, error: type[Exception]
) -> None:
    records = _service(tmp_path, hook=lambda event: write(event.record))

    with pytest.raises(error):
        _edit(records, lambda values: values.update(note="x"), role=role)

    # Refused whole: the person's own edit was not stored either.
    assert records.get("tp.Course", 1, _context())["note"] == "Safety"


def test_a_lock_holds_against_the_hook(tmp_path: Path) -> None:
    records = _service(tmp_path, hook=lambda event: event.record.update(room="B2"))
    records.repository.write(
        "tp.Course",
        {**records.repository.get("tp.Course", 1), "status": "closed"},
        primary_key="id",
        version_field=None,
        expected_version=None,
        is_new=False,
    )

    with pytest.raises(ImmutableFieldError):
        _edit(records, lambda values: values.update(note="x"))


def test_what_the_hook_writes_is_typed_and_validated(tmp_path: Path) -> None:
    def zero(event: SaveEvent) -> None:
        event.record["seats"][0]["seat_no"] = 0

    records = _service(tmp_path, hook=zero)
    with pytest.raises(ValidationFailed) as refused:
        _edit(records, lambda values: values.update(note="x"))
    assert [issue.rule for issue in refused.value.issues] == ["seat_numbers_start_at_one"]

    records.register_save_hook(
        "hooks.number_seats",
        lambda event: event.record["seats"][0].update(seat_no="7"),
    )
    with pytest.raises(ValidationFailed) as refused:
        _edit(records, lambda values: values.update(note="x"))
    # Refused before anything is worked out from it: the calculated `twice`
    # would otherwise read "7" * 2 and be refused for the hook's mistake.
    assert [issue.message for issue in refused.value.issues] == [
        "seat_no must be a integer value"
    ]


def test_the_hook_may_fill_what_is_required(records: RecordsService) -> None:
    _edit(records, lambda values: values["seats"].append({"name": "Dee"}))

    assert ("Dee", 4) in _seats(records)


def test_the_rules_do_not_run_again_over_what_the_hook_changed(tmp_path: Path) -> None:
    records = _service(tmp_path, hook=lambda event: event.record.update(title="Radar"))
    stored = _edit(records, lambda values: values.update(status="open"))

    # The hook has the last word: it sets what follows from its own change.
    assert stored["title"] == "Radar"
    assert stored["note"] == "Safety"


def test_a_hook_that_fails_stores_nothing(tmp_path: Path) -> None:
    def failing(event: SaveEvent) -> None:
        event.record["note"] = "half"
        raise RuntimeError("the hook broke")

    records = _service(tmp_path, hook=failing)
    with pytest.raises(RuntimeError, match="the hook broke"):
        _edit(records, lambda values: values.update(title="Radar"))

    assert records.get("tp.Course", 1, _context())["title"] == "Safety"


def test_a_save_the_input_refuses_never_reaches_the_hook(records: RecordsService) -> None:
    with pytest.raises(ValidationFailed):
        _edit(records, lambda values: values["seats"][0].update(seat_no="one"))

    assert EVENTS == []


# --- every door ---------------------------------------------------------------


def test_an_action_runs_the_hook(tmp_path: Path) -> None:
    records = _service(tmp_path)
    actions = ActionService(records.model, records)
    actions.register(
        "hooks.close_course",
        lambda record, context, payload: record.update(status="closed"),
    )

    actions.execute("tp.Course", "close", 1, {}, _context())

    (event,) = EVENTS
    assert event.record["status"] == "closed"


def test_a_mass_update_runs_the_hook_for_every_row(records: RecordsService) -> None:
    records.commit(
        records.create(
            "tp.Course",
            _context(),
            {"title": "Radar", "seats": [{"name": "Eve", "seat_no": 5}]},
        ),
        _context(),
    )
    EVENTS.clear()

    records.mass_update(
        "tp.Course",
        {"note": "moved"},
        (MassUpdateTarget(1), MassUpdateTarget(2)),
        _context(),
    )

    assert [event.record["id"] for event in EVENTS] == [1, 2]
    assert ("Eve", 1) in [
        (seat["name"], seat["seat_no"])
        for seat in records.get("tp.Course", 2, _context())["seats"]
    ]


def test_rest_runs_the_hook(tmp_path: Path) -> None:
    records = _service(tmp_path)
    app = build_fastapi_app(
        records.model,
        records,
        DevelopmentTokenAuthenticator(
            TOKEN, Principal("tests:api", roles=frozenset({"operator"}))
        ),
    )
    client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})

    created = client.post(
        "/api/v1/courses",
        json={"title": "Radar", "seats": [{"name": "Eve", "seat_no": 3}]},
    )

    assert created.status_code == 201, created.text
    assert [seat["seat_no"] for seat in created.json()["seats"]] == [1]


def test_asking_while_editing_never_runs_the_hook(records: RecordsService) -> None:
    records.preview_change(
        "tp.Course", "title", {"title": "Radar"}, _context(), identity=1
    )

    assert EVENTS == []



# --- the reference application --------------------------------------------------

INVOICING = Path(__file__).parents[1] / "applications" / "invoicing"


def _invoicing() -> tuple[RecordsService, ActionService]:
    from tide.runtime.application import configure_application_runtime
    from tide.tui import seed_demo_data

    model = compile_project(INVOICING)
    repository = InMemoryRepository()
    seed_demo_data(model, repository)
    records = RecordsService(model, repository)
    actions = ActionService(model, records)
    assert configure_application_runtime(model, records, actions)
    return records, actions


def _clerk() -> RequestContext:
    return RequestContext(
        Principal("tests:clerk", roles=frozenset({"sales_clerk"})),
        channel=Channel.REST,
        correlation_id="save-hook",
    )


def _numbers(records: RecordsService, identity: Any) -> list[tuple[str, int]]:
    lines = records.get("sales.Invoice", identity, _clerk())["lines"]
    return sorted((line["description"], line["line_number"]) for line in lines)


def test_invoicing_numbers_a_drafts_lines_with_no_gap() -> None:
    records, _actions = _invoicing()
    created = records.commit(
        records.create(
            "sales.Invoice",
            _clerk(),
            {
                "customer": 1,
                "lines": [
                    {"line_number": 1, "product": 1, "quantity": 1, "description": "One"},
                    {"line_number": 2, "product": 1, "quantity": 1, "description": "Two"},
                    {"line_number": 3, "product": 1, "quantity": 1, "description": "Three"},
                ],
            },
        ),
        _clerk(),
    )

    session = records.begin_edit("sales.Invoice", created["id"], _clerk())
    session.values["lines"] = [
        line for line in session.values["lines"] if line["description"] != "Two"
    ]
    records.commit(session, _clerk())

    assert _numbers(records, created["id"]) == [("One", 1), ("Three", 2)]


def test_invoicing_leaves_an_issued_invoices_numbers_as_issued() -> None:
    from tide.runtime import load_application_module

    actions = load_application_module(INVOICING / "actions.py")
    posted = {"status": "posted", "lines": [{"line_number": 1}, {"line_number": 3}]}
    draft = {"status": "draft", "lines": [{"line_number": 3}, {"line_number": None}, {"line_number": 1}]}

    actions.number_invoice_lines(posted)
    actions.number_invoice_lines(draft)

    assert [line["line_number"] for line in posted["lines"]] == [1, 3]
    # Same order their numbers put them; a line given none goes last.
    assert [line["line_number"] for line in draft["lines"]] == [2, 3, 1]
