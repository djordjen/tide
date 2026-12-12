"""An action's handler writing other records (Training Planner write set, W).

Ruled 2026-12-11, "W1 A": a handler that takes a fourth argument is handed
`records`, which creates and updates OTHER records. Each write is a full
save as the person running the action -- their permissions, the target's
locks, validations and warning gate, its generated values and its audit --
and the row's own commit and every write the handler made land together or
not at all. Over a selection that is per row: one row's refusal takes its
own writes with it and costs its siblings nothing.

What the writer will not do is as deliberate: it does not touch the
action's own record (the handler changes that in place, as every handler
always has), and it does not attach files.

A three-argument handler keeps the path it always had: no unit of work is
opened for an action that cannot write anything but its own record.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

from tide import compile_project
from tide.data import InMemoryRepository, SQLAlchemyRepository
from tide.data.framework_schema import framework_stores
from tide.runtime import Channel, Principal, RequestContext
from tide.runtime.errors import (
    ActionWriteError,
    AuthorizationError,
    TideRuntimeError,
    ValidationFailed,
)
from tide.services import ActionService, RecordsService
from tide.services.action_store import InMemoryActionExecutionStore
from tide.services.records import MassUpdateTarget

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: Writes, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "security: {paths: [security]}\n"
)
POLICIES = (
    "permissions:\n"
    "- tp.view\n"
    "- tp.edit\n"
    "- tp.log\n"
    "- tp.attend\n"
    "roles:\n"
    "  operator: {grants: [tp.view, tp.edit, tp.log, tp.attend]}\n"
    "  clerk: {grants: [tp.view, tp.edit, tp.log]}\n"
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
    "  seats: {type: integer, default: 1}\n"
    "  logged: {type: boolean, default: false}\n"
    "  brochure: {type: file, max_size: 1mb}\n"
    "  version:\n"
    "    type: integer\n"
    "    required: true\n"
    "    default: 1\n"
    "    readonly: true\n"
    "    write: system\n"
    "    concurrency_token: true\n"
    "actions:\n"
    "  log:\n"
    "    label: Log\n"
    "    permission: tp.log\n"
    "    execute: hooks.log\n"
    "    selection: multiple\n"
    "    idempotent: true\n"
    "    expose: {rest: true}\n"
    "    parameters:\n"
    "      remarks: {type: string}\n"
    "  plain:\n"
    "    label: Plain\n"
    "    permission: tp.log\n"
    "    execute: hooks.plain\n"
)
PRESENCE = (
    "entity: tp.Presence\n"
    "display: code\n"
    "permissions: {list: tp.view, read: tp.view, create: tp.attend,"
    " update: tp.attend, delete: tp.attend}\n"
    "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  code:\n"
    "    type: string\n"
    "    length: 20\n"
    "    readonly: true\n"
    "    write: system\n"
    "    generated_by: hooks.presence_code\n"
    "  course: {type: reference, target: tp.Course}\n"
    "  remarks: {type: string, length: 60, required: true}\n"
    "  seat: {type: integer, default: 1}\n"
    "  stamp: {type: string, length: 20, readonly: true}\n"
    "  scan: {type: file, max_size: 1mb}\n"
    "validations:\n"
    "- id: crowded\n"
    "  assert: \"seat <= 10\"\n"
    "  severity: warning\n"
    "  message: A seat past ten is unusual.\n"
    "- id: noted\n"
    "  when: \"remarks == 'note'\"\n"
    "  assert: \"false\"\n"
    "  severity: info\n"
    "  message: A note was taken.\n"
)
HOOKS = (
    "def log(record, context, payload, records):\n"
    "    record['logged'] = True\n"
    "\n\ndef plain(record, context, payload):\n"
    "    record['logged'] = True\n"
    "\n\ndef presence_code(values, context, repository):\n"
    "    return 'P-' + str(repository.next_sequence_value('presence'))\n"
)

Handler = Callable[..., Any]


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "writes"
    for relative, text in {
        "tide.yaml": MANIFEST,
        "security/policies.yaml": POLICIES,
        "models/course.yaml": COURSE,
        "models/presence.yaml": PRESENCE,
        "hooks.py": HOOKS,
    }.items():
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _context(role: str = "operator", correlation: str = "writes") -> RequestContext:
    return RequestContext(
        Principal(f"tests:{role}", roles=frozenset({role})),
        channel=Channel.REST,
        correlation_id=correlation,
    )


def _log_presence(
    record: dict[str, Any], context: RequestContext, payload: Any, records: Any
) -> None:
    """TP's Log: one presence for the course, and the course marked."""

    records.create(
        "tp.Presence",
        {
            "course": record["id"],
            "remarks": payload.get("remarks") or "present",
            "seat": record["seats"],
        },
    )
    record["logged"] = True


class _CountingRepository(InMemoryRepository):
    def __init__(self) -> None:
        super().__init__()
        self.scopes = 0

    def transaction(self):  # type: ignore[no-untyped-def]
        self.scopes += 1
        return super().transaction()


def _services(
    tmp_path: Path,
    log: Handler = _log_presence,
    *,
    repository: Any = None,
    audit: Any = None,
) -> tuple[RecordsService, ActionService]:
    model = compile_project(_project(tmp_path))
    store = audit if audit is not None else InMemoryActionExecutionStore()
    records = RecordsService(
        model,
        repository if repository is not None else InMemoryRepository(),
        audit_store=store,
    )
    actions = ActionService(model, records, execution_store=store)
    records.register_generator(
        "hooks.presence_code",
        lambda values, context, repo: f"P-{repo.next_sequence_value('presence')}",
    )
    actions.register("hooks.log", log)

    def plain(record: dict[str, Any], context: RequestContext, payload: Any) -> None:
        record["logged"] = True

    actions.register("hooks.plain", plain)
    context = _context()
    for title, seats in (("Radar", 4), ("Safety", 12), ("Bridge", 6)):
        records.commit(
            records.create("tp.Course", context, {"title": title, "seats": seats}),
            context,
        )
    return records, actions


def _presences(records: RecordsService) -> list[dict[str, Any]]:
    return sorted(
        records.repository.all("tp.Presence"), key=lambda row: row["id"]
    )


def _course(records: RecordsService, identity: int) -> dict[str, Any]:
    return next(
        row for row in records.repository.all("tp.Course") if row["id"] == identity
    )


def _trail(records: RecordsService, correlation: str) -> list[tuple[str, str, str]]:
    return [
        (event.entity, event.operation.value, event.source)
        for event in records.audit_store.record_audit_events(
            correlation_id=correlation
        )
    ]


# --- one record ---------------------------------------------------------------


def test_a_handler_writes_another_record_as_the_person(tmp_path: Path) -> None:
    records, actions = _services(tmp_path)
    context = _context(correlation="log-1")

    outcome = actions.execute(
        "tp.Course",
        "log",
        1,
        {"remarks": "on time"},
        context,
        idempotency_key="log-1",
        expected_version=1,
    )

    assert outcome.record["logged"] is True
    [presence] = _presences(records)
    assert presence["course"] == 1
    assert presence["remarks"] == "on time"
    # The target's own generated value ran inside the save, as for a person.
    assert presence["code"] == "P-1"
    # Each record answers in the trail: the handler's write as the person's
    # own save, the action's record as the action's.
    assert sorted(_trail(records, "log-1")) == [
        ("tp.Course", "update", "action"),
        ("tp.Presence", "create", "user"),
    ]


def test_the_persons_permissions_bound_what_a_handler_writes(
    tmp_path: Path,
) -> None:
    """The clerk may run Log but may not create a presence: nothing lands."""

    records, actions = _services(tmp_path)
    context = _context("clerk", correlation="clerk")

    with pytest.raises(AuthorizationError):
        actions.execute(
            "tp.Course", "log", 1, {}, context, idempotency_key="c-1",
            expected_version=1,
        )

    assert _presences(records) == []
    assert _course(records, 1)["logged"] is False
    assert _course(records, 1)["version"] == 1
    assert _trail(records, "clerk") == []


def test_a_refused_write_takes_the_rows_earlier_writes_with_it(
    tmp_path: Path,
) -> None:
    def two(record: dict[str, Any], context: Any, payload: Any, records: Any) -> None:
        records.create("tp.Presence", {"course": record["id"], "remarks": "first"})
        records.create("tp.Presence", {"course": record["id"]})  # remarks missing
        record["logged"] = True

    records, actions = _services(tmp_path, two)
    context = _context(correlation="two")

    with pytest.raises(ValidationFailed) as error:
        actions.execute(
            "tp.Course", "log", 1, {}, context, idempotency_key="t-1",
            expected_version=1,
        )

    assert any(issue.fields == ("remarks",) for issue in error.value.issues)
    assert _presences(records) == []
    assert _course(records, 1)["logged"] is False
    assert _trail(records, "two") == []


def test_a_handler_that_fails_after_writing_leaves_nothing(tmp_path: Path) -> None:
    def broken(record: dict[str, Any], context: Any, payload: Any, records: Any) -> None:
        records.create("tp.Presence", {"course": record["id"], "remarks": "first"})
        raise RuntimeError("the handler broke")

    records, actions = _services(tmp_path, broken)

    with pytest.raises(RuntimeError):
        actions.execute(
            "tp.Course", "log", 1, {}, _context(correlation="broken"),
            idempotency_key="b-1", expected_version=1,
        )

    assert _presences(records) == []
    assert _trail(records, "broken") == []


def test_the_own_commit_failing_takes_the_handlers_writes_with_it(
    tmp_path: Path,
) -> None:
    """The row's own record is part of the unit too: a stale course rolls
    back the presence its handler had already created."""

    records, actions = _services(tmp_path)

    with pytest.raises(TideRuntimeError):
        actions.execute(
            "tp.Course", "log", 1, {}, _context(correlation="stale"),
            idempotency_key="s-1", expected_version=7,
        )

    assert _presences(records) == []


def test_a_handler_updates_another_record_through_its_locks(tmp_path: Path) -> None:
    records, actions = _services(tmp_path)
    actions.execute(
        "tp.Course", "log", 1, {}, _context(), idempotency_key="u-0",
        expected_version=1,
    )
    [presence] = _presences(records)

    def amend(record: dict[str, Any], context: Any, payload: Any, records: Any) -> None:
        current = records.get("tp.Presence", presence["id"])
        records.update(
            "tp.Presence", presence["id"], {"remarks": current["remarks"] + "!"}
        )

    actions.register("hooks.log", amend)
    actions.execute(
        "tp.Course", "log", 2, {}, _context(), idempotency_key="u-1",
        expected_version=1,
    )
    assert _presences(records)[0]["remarks"] == "present!"

    def stamp(record: dict[str, Any], context: Any, payload: Any, records: Any) -> None:
        records.update("tp.Presence", presence["id"], {"remarks": "x"})
        records.update("tp.Presence", presence["id"], {"stamp": "forged"})

    actions.register("hooks.log", stamp)
    # A read-only field is read-only to the handler as to the person: the
    # refusal takes the row's earlier update with it.
    with pytest.raises(TideRuntimeError):
        actions.execute(
            "tp.Course", "log", 3, {}, _context(), idempotency_key="u-2",
            expected_version=1,
        )
    assert _presences(records)[0]["remarks"] == "present!"
    assert _presences(records)[0].get("stamp") is None


def test_the_writer_leaves_the_actions_own_record_and_files_alone(
    tmp_path: Path,
) -> None:
    def own(record: dict[str, Any], context: Any, payload: Any, records: Any) -> None:
        records.update("tp.Course", record["id"], {"title": "Renamed"})

    records, actions = _services(tmp_path, own)
    with pytest.raises(ActionWriteError, match="its own record"):
        actions.execute(
            "tp.Course", "log", 1, {}, _context(), idempotency_key="o-1",
            expected_version=1,
        )
    assert _course(records, 1)["title"] == "Radar"

    def scan(record: dict[str, Any], context: Any, payload: Any, records: Any) -> None:
        records.create(
            "tp.Presence",
            {"course": record["id"], "remarks": "x", "scan": "a-staged-upload"},
        )

    actions.register("hooks.log", scan)
    with pytest.raises(ActionWriteError, match="scan"):
        actions.execute(
            "tp.Course", "log", 1, {}, _context(), idempotency_key="o-2",
            expected_version=1,
        )
    assert _presences(records) == []


def test_a_unit_attaches_no_file_to_the_actions_own_record_either(
    tmp_path: Path,
) -> None:
    """The writer refuses files; so does any save inside the unit -- the
    file store is a second store a rollback could not reach."""

    def brochure(
        record: dict[str, Any], context: Any, payload: Any, records: Any
    ) -> None:
        records.create("tp.Presence", {"course": record["id"], "remarks": "x"})
        record["brochure"] = "a-staged-upload"

    records, actions = _services(tmp_path, brochure)
    with pytest.raises(ActionWriteError, match="brochure"):
        actions.execute(
            "tp.Course", "log", 1, {}, _context(), idempotency_key="f-1",
            expected_version=1,
        )
    assert _presences(records) == []


def test_a_writes_notices_ride_the_actions_outcome(tmp_path: Path) -> None:
    records, actions = _services(tmp_path)

    outcome = actions.execute(
        "tp.Course", "log", 1, {"remarks": "note"}, _context(),
        idempotency_key="n-1", expected_version=1,
    )

    assert [notice.rule for notice in outcome.notices] == ["noted"]


def test_an_idempotent_replay_writes_nothing_again(tmp_path: Path) -> None:
    records, actions = _services(tmp_path)

    for _ in range(2):
        actions.execute(
            "tp.Course", "log", 1, {}, _context(), idempotency_key="same",
            expected_version=1,
        )

    assert len(_presences(records)) == 1


def test_a_three_argument_handler_opens_no_unit_of_work(tmp_path: Path) -> None:
    repository = _CountingRepository()
    records, actions = _services(tmp_path, repository=repository)

    actions.execute("tp.Course", "plain", 1, {}, _context(), expected_version=1)
    assert repository.scopes == 0

    actions.execute(
        "tp.Course", "log", 3, {}, _context(), idempotency_key="k",
        expected_version=1,
    )
    assert repository.scopes == 1


# --- over a selection ---------------------------------------------------------


def test_over_a_selection_each_row_keeps_or_loses_its_own_writes(
    tmp_path: Path,
) -> None:
    """Safety's twelve seats trip the presence's warning: that row and its
    presence go back, the other two land with theirs; acknowledging the
    target's rule by id runs the row."""

    records, actions = _services(tmp_path)
    targets = [MassUpdateTarget(identity, 1) for identity in (1, 2, 3)]

    result = actions.execute_selection(
        "tp.Course", "log", targets, {}, _context(), idempotency_key="sel-1"
    )

    assert [outcome.status for outcome in result.outcomes] == [
        "executed",
        "refused",
        "executed",
    ]
    refused = result.outcomes[1]
    assert refused.code == "validation_failed"
    assert [issue.rule for issue in refused.issues] == ["crowded"]
    assert sorted(row["course"] for row in _presences(records)) == [1, 3]
    assert _course(records, 2)["logged"] is False

    again = actions.execute_selection(
        "tp.Course",
        "log",
        [MassUpdateTarget(2, 1)],
        {},
        _context(),
        idempotency_key="sel-2",
        acknowledged_warnings=frozenset({"crowded"}),
    )
    assert [outcome.status for outcome in again.outcomes] == ["executed"]
    assert sorted(row["course"] for row in _presences(records)) == [1, 2, 3]


# --- on a database --------------------------------------------------------------


def _sqlite(tmp_path: Path, *, framework: bool = True) -> tuple[Any, Any]:
    model = compile_project(_project(tmp_path))
    repository = SQLAlchemyRepository(
        model, f"sqlite+pysqlite:///{(tmp_path / 'writes.db').as_posix()}"
    )
    repository.create_schema()
    if not framework:
        return repository, InMemoryActionExecutionStore()
    stores = framework_stores(repository.engine)
    stores.create_schema()
    return repository, stores.actions


def test_on_sqlite_a_row_and_its_writes_commit_together(tmp_path: Path) -> None:
    repository, audit = _sqlite(tmp_path)
    records, actions = _services(tmp_path, repository=repository, audit=audit)
    try:
        actions.execute(
            "tp.Course", "log", 1, {}, _context(correlation="sql-1"),
            idempotency_key="sql-1", expected_version=1,
        )
        [presence] = _presences(records)
        # The generated code claimed its number inside the unit: on SQLite
        # a second connection would wait on the very transaction it serves.
        assert presence["code"] == "P-1"
        assert sorted(_trail(records, "sql-1")) == [
            ("tp.Course", "update", "action"),
            ("tp.Presence", "create", "user"),
        ]
    finally:
        repository.dispose()


@pytest.mark.parametrize("framework", [True, False], ids=["managed", "process-local"])
def test_on_sqlite_a_refused_row_leaves_no_rows_and_no_trail(
    tmp_path: Path, framework: bool
) -> None:
    """Managed: the trail is in the same transaction. Process-local (legacy
    mode keeps its framework stores in memory): the trail waits for the
    unit and is dropped with it."""

    def broken(record: dict[str, Any], context: Any, payload: Any, records: Any) -> None:
        records.create("tp.Presence", {"course": record["id"], "remarks": "first"})
        raise RuntimeError("the handler broke")

    repository, audit = _sqlite(tmp_path, framework=framework)
    records, actions = _services(
        tmp_path, broken, repository=repository, audit=audit
    )
    try:
        with pytest.raises(RuntimeError):
            actions.execute(
                "tp.Course", "log", 1, {}, _context(correlation="sql-2"),
                idempotency_key="sql-2", expected_version=1,
            )
        assert _presences(records) == []
        assert _course(records, 1)["logged"] is False
        assert _trail(records, "sql-2") == []

        actions.register("hooks.log", _log_presence)
        actions.execute(
            "tp.Course", "log", 1, {}, _context(correlation="sql-3"),
            idempotency_key="sql-3", expected_version=1,
        )
        assert [row["remarks"] for row in _presences(records)] == ["present"]
        assert sorted(_trail(records, "sql-3")) == [
            ("tp.Course", "update", "action"),
            ("tp.Presence", "create", "user"),
        ]
    finally:
        repository.dispose()


def test_the_trail_keeps_its_order_and_its_time(tmp_path: Path) -> None:
    """Buffered events keep the order and the moment they were made."""

    moments = iter(
        datetime(2026, 12, 12, 9, minute, tzinfo=timezone.utc) for minute in range(60)
    )
    repository, audit = _sqlite(tmp_path, framework=False)
    model = compile_project(_project(tmp_path))
    records = RecordsService(
        model, repository, audit_store=audit, clock=lambda: next(moments)
    )
    actions = ActionService(model, records, execution_store=audit)
    records.register_generator(
        "hooks.presence_code",
        lambda values, context, repo: f"P-{repo.next_sequence_value('presence')}",
    )

    def twice(record: dict[str, Any], context: Any, payload: Any, writer: Any) -> None:
        writer.create("tp.Presence", {"course": record["id"], "remarks": "a"})
        writer.create("tp.Presence", {"course": record["id"], "remarks": "b"})

    actions.register("hooks.log", twice)
    actions.register("hooks.plain", lambda record, context, payload: None)
    context = _context(correlation="order")
    try:
        records.commit(records.create("tp.Course", context, {"title": "Radar"}), context)
        actions.execute(
            "tp.Course", "log", 1, {}, context, idempotency_key="order",
            expected_version=1,
        )
        events = audit.record_audit_events(correlation_id="order")
        assert [(event.entity, event.operation.value, event.identity) for event in events] == [
            ("tp.Course", "create", 1),
            ("tp.Presence", "create", 1),
            ("tp.Presence", "create", 2),
            ("tp.Course", "update", 1),
        ]
        moments_seen = [event.occurred_at for event in events]
        assert moments_seen == sorted(moments_seen)
        assert len(set(moments_seen)) == len(moments_seen)
    finally:
        repository.dispose()


# --- the reference application -----------------------------------------------


def test_invoicing_drafts_an_invoice_for_each_selected_customer() -> None:
    from tide.runtime.application import configure_application_runtime

    model = compile_project(Path(__file__).parents[1] / "applications" / "invoicing")
    records = RecordsService(model, InMemoryRepository())
    actions = ActionService(model, records)
    assert configure_application_runtime(model, records, actions) is True
    clerk = RequestContext(
        Principal("tests:clerk", roles=frozenset({"sales_clerk"})),
        channel=Channel.REST,
        correlation_id="draft",
    )
    for code in ("ADRIA", "MORA"):
        records.commit(
            records.create("crm.Customer", clerk, {"code": code, "name": code}),
            clerk,
        )

    result = actions.execute_selection(
        "crm.Customer",
        "draft_invoice",
        [MassUpdateTarget(1, None), MassUpdateTarget(2, None)],
        {},
        clerk,
    )

    assert [outcome.status for outcome in result.outcomes] == ["executed", "executed"]
    invoices = sorted(records.repository.all("sales.Invoice"), key=lambda row: row["id"])
    assert [invoice["customer"] for invoice in invoices] == [1, 2]
    # The invoice's own defaults and generator ran, as for a person's New.
    assert {invoice["status"] for invoice in invoices} == {"draft"}
    assert {invoice["currency"] for invoice in invoices} == {"EUR"}
    assert all(invoice["number"].startswith("INV-") for invoice in invoices)

    auditor = RequestContext(
        Principal("tests:auditor", roles=frozenset({"auditor"})),
        channel=Channel.REST,
        correlation_id="draft-auditor",
    )
    with pytest.raises(AuthorizationError):
        actions.execute("crm.Customer", "draft_invoice", 1, {}, auditor)
    assert len(records.repository.all("sales.Invoice")) == 2
