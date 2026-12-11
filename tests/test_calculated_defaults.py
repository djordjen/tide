"""A default worked out when the record is made (XAF's AfterConstruction).

`default: {expression: ...}` is the one spelling of a value a new record
starts with that is not a constant: `now()`, `add_days(today(), 7)`, the
caller as `$principal` (ruled 2026-12-11, "L2 A": it retires
`default_factory`). A default is worked out before there is a record, so it
reads no field; `now()` is a default's alone.

The server is where it is worked out. A form asks it for a new record's
values, and for a new line's through the line's owner -- adding a line is a
change to the owner, which is why a line entity's own create grant is not
what decides it. A REST or MCP caller that leaves a defaulted field out of a
new line gets the default at the save, as it always did on the record itself.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest

from tide import compile_project
from tide.data import InMemoryRepository, SQLAlchemyRepository
from tide.diagnostics import CompilationFailed
from tide.runtime import Channel, Principal, RequestContext
from tide.runtime.errors import AuthorizationError, NotFoundError
from tide.services import RecordsService

TOKEN = "calculated-defaults-token-0123456789"
NOW = datetime(2026, 12, 11, 14, 30, tzinfo=timezone.utc)

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: CalculatedDefaults, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "views: {paths: [views]}\n"
    "security: {paths: [security]}\n"
)

POLICIES = (
    "permissions:\n"
    "- tp.all\n"
    "- tp.edit\n"
    "- tp.view\n"
    "- tp.audit\n"
    "roles:\n"
    "  operator: {grants: [tp.all, tp.edit, tp.view]}\n"
    "  editor: {grants: [tp.edit, tp.view]}\n"
    "  reader: {grants: [tp.view]}\n"
    "field_policies:\n"
    "- entity: tp.Note\n"
    "  field: secret_code\n"
    "  read: tp.audit\n"
)

NOTE = (
    "entity: tp.Note\n"
    "display: title\n"
    "expose:\n"
    "  tui: true\n"
    "  rest:\n"
    "    path: notes\n"
    "    operations: [list, get, create, update]\n"
    "permissions: {list: tp.view, read: tp.view, create: tp.all,"
    " update: tp.edit, delete: tp.all}\n"
    "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  title: {type: string, length: 80, required: true}\n"
    "  kind: {type: string, length: 20, default: memo}\n"
    "  written_at: {type: datetime, default: {expression: 'now()'}}\n"
    "  author: {type: string, length: 80, default: {expression: $principal}}\n"
    "  due: {type: date, default: {expression: 'add_days(today(), 7)'}}\n"
    "  secret_code: {type: string, length: 20, default: S-1}\n"
    "  steps:\n"
    "    type: collection\n"
    "    target: tp.Step\n"
    "    inverse: note\n"
    "    cascade: [create, update]\n"
    "    orphan_delete: true\n"
)

STEP = (
    "entity: tp.Step\n"
    "permissions: {list: tp.all, read: tp.all, create: tp.all,"
    " update: tp.all, delete: tp.all}\n"
    "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  label: {type: string, length: 60, required: true, default: Step}\n"
    "  logged_at: {type: datetime, default: {expression: 'now()'}}\n"
    "  note:\n"
    "    type: reference\n"
    "    target: tp.Note\n"
    "    storage: note_id\n"
    "    inverse: steps\n"
    "    required: true\n"
    "    on_delete: cascade\n"
)

VIEWS = {
    "views/note-browse.yaml": (
        "view: tp.Note.browse\n"
        "entity: tp.Note\n"
        "kind: browse\n"
        "columns: [title]\n"
    ),
    "views/note-edit.yaml": (
        "view: tp.Note.edit\n"
        "entity: tp.Note\n"
        "kind: form\n"
        "layout:\n"
        "- group: Note\n"
        "  rows:\n"
        "  - - title\n"
        "    - kind\n"
        "  - - author\n"
        "    - due\n"
        "- collection: steps\n"
        "  view: tp.Step.inline_edit\n"
        "  actions: [add, apply, remove]\n"
    ),
    "views/step-inline.yaml": (
        "view: tp.Step.inline_edit\n"
        "entity: tp.Step\n"
        "kind: inline_edit\n"
        "columns: [label]\n"
        "layout:\n"
        "- group: Step\n"
        "  rows:\n"
        "  - - label\n"
    ),
}


def _project(tmp_path: Path, **replacements: str) -> Path:
    project = tmp_path / "calculated-defaults"
    files = {
        "tide.yaml": MANIFEST,
        "security/policies.yaml": POLICIES,
        "models/note.yaml": NOTE,
        "models/step.yaml": STEP,
    }
    files.update(VIEWS)
    files.update(replacements)
    for relative, text in files.items():
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _context(role: str = "operator", who: str = "tests:operator") -> RequestContext:
    return RequestContext(
        Principal(who, roles=frozenset({role})),
        channel=Channel.REST,
        correlation_id="calculated-defaults",
    )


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
    yield RecordsService(model, repository, clock=lambda: NOW)
    if isinstance(repository, SQLAlchemyRepository):
        repository.dispose()


# --- the declaration ----------------------------------------------------------


def test_a_default_expression_is_its_own_metadata(tmp_path: Path) -> None:
    model = compile_project(_project(tmp_path))
    note = model.entity("tp.Note")

    assert note.field("written_at").metadata["default_expression"] == "now()"
    assert "default" not in note.field("written_at").metadata
    # A constant stays a constant: nothing works it out.
    assert note.field("kind").metadata["default"] == "memo"
    assert "default_expression" not in note.field("kind").metadata


@pytest.mark.parametrize(
    ("field", "code", "message"),
    [
        (
            "  due: {type: date, default: {expression: 'add_days(written_at, 7)'}}\n",
            "TIDE306",
            "a default is worked out before the record exists: it reads no "
            "field, and 'written_at' is one",
        ),
        (
            "  due: {type: date, default: {expression: 'now()'}}\n",
            "TIDE307",
            "expression has type 'datetime'; expected 'date'",
        ),
        (
            "  due: {type: date, default: {expression: '$this.title'}}\n",
            "TIDE304",
            "unknown parameter $this",
        ),
        (
            "  due: {type: date, default: {expression: 'add_days(today('}}\n",
            "TIDE300",
            "invalid expression syntax",
        ),
    ],
)
def test_a_default_reads_no_record(
    tmp_path: Path, field: str, code: str, message: str
) -> None:
    note = NOTE.replace(
        "  due: {type: date, default: {expression: 'add_days(today(), 7)'}}\n",
        field,
    )
    assert note != NOTE

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, **{"models/note.yaml": note}))

    found = {(d.code, d.message) for d in caught.value.diagnostics}
    assert any(c == code and message in m for c, m in found), found


def test_a_line_default_does_not_read_its_owner(tmp_path: Path) -> None:
    # Not even through the owner reference: a line's default is worked out
    # before the line belongs to anything. A value taken from the owner is
    # a change rule's, worked out when the owner is chosen.
    step = STEP.replace(
        "default: Step}", "default: {expression: 'note.title'}}"
    )
    assert step != STEP

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, **{"models/step.yaml": step}))

    assert (
        "TIDE306",
        "a default is worked out before the record exists: it reads no "
        "field, and 'note.title' is one",
    ) in {(d.code, d.message) for d in caught.value.diagnostics}


@pytest.mark.parametrize(
    "addition",
    [
        "  stamped:\n"
        "    type: datetime\n"
        "    computed: {expression: 'now()', materialization: stored}\n",
        "validations:\n"
        "- id: not_past\n"
        "  assert: \"written_at == null or written_at >= now()\"\n"
        "  message: Not in the past\n",
    ],
)
def test_now_is_a_defaults_alone(tmp_path: Path, addition: str) -> None:
    """A stored value or a rule that read the moment would answer
    differently each time it was asked, about the same record."""

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, **{"models/note.yaml": NOTE + addition}))

    assert ("TIDE302", "now() is read in a default only") in {
        (d.code, d.message) for d in caught.value.diagnostics
    }


@pytest.mark.parametrize(
    ("declaration", "code", "path"),
    [
        (
            "  due: {type: date, default_factory: today}\n",
            "TIDE102",
            ("fields", "due", "default_factory"),
        ),
        (
            "  due: {type: date, default: {expresion: 'today()'}}\n",
            "TIDE102",
            ("fields", "due", "default", "expresion"),
        ),
        (
            "  due: {type: date, default: {expression: 'today()', when: always}}\n",
            "TIDE102",
            ("fields", "due", "default", "when"),
        ),
        (
            "  due: {type: date, default: {expression: ''}}\n",
            "TIDE103",
            ("fields", "due", "default", "expression"),
        ),
    ],
)
def test_the_retired_and_the_misspelled_are_refused(
    tmp_path: Path, declaration: str, code: str, path: tuple[str, ...]
) -> None:
    """`default_factory: today` is `default: {expression: "today()"}` now
    (one place to say how a record starts), and a mapping is only ever
    that expression -- a typo in it is not quietly a constant."""

    note = NOTE.replace(
        "  due: {type: date, default: {expression: 'add_days(today(), 7)'}}\n",
        declaration,
    )
    assert note != NOTE

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, **{"models/note.yaml": note}))

    assert (code, path) in {(d.code, tuple(d.path)) for d in caught.value.diagnostics}


def test_a_state_starts_in_a_named_state(tmp_path: Path) -> None:
    note = NOTE + (
        "  status:\n"
        "    type: choice\n"
        "    choices: [open, closed]\n"
        "    readonly: true\n"
        "    write: action_only\n"
        "    default: {expression: \"iif(today() == today(), 'open', 'closed')\"}\n"
        "actions:\n"
        "  close:\n"
        "    label: Close\n"
        "    permission: tp.all\n"
        "    execute: actions.close_note\n"
        "    transition: {field: status, from: open, to: closed}\n"
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, **{"models/note.yaml": note}))

    assert any(
        d.code == "TIDE272" and "state field 'status' must declare a default" in d.message
        for d in caught.value.diagnostics
    )


# --- the service --------------------------------------------------------------


def test_a_new_record_starts_with_its_defaults_worked_out(
    records: RecordsService,
) -> None:
    session = records.create("tp.Note", _context())

    assert session.values["kind"] == "memo"
    assert session.values["written_at"] == NOW
    assert session.values["author"] == "tests:operator"
    assert session.values["due"] == date.today() + timedelta(days=7)
    assert session.values["steps"] == []

    session.values["title"] = "First"
    stored = records.commit(session, _context())
    read = records.get("tp.Note", stored["id"], _context())
    assert read["author"] == "tests:operator"
    assert read["due"] == date.today() + timedelta(days=7)
    assert read["written_at"].replace(tzinfo=timezone.utc) == NOW


def test_what_the_caller_types_beats_the_default(records: RecordsService) -> None:
    session = records.create(
        "tp.Note", _context(), {"title": "Mine", "author": "Someone else"}
    )

    assert session.values["author"] == "Someone else"


def test_a_line_starts_with_its_defaults_through_its_owner(
    records: RecordsService,
) -> None:
    values = records.new_line_values("tp.Note", "steps", _context())

    assert values == {"label": "Step", "logged_at": NOW}


def test_adding_a_line_is_a_change_to_its_owner(records: RecordsService) -> None:
    # The editor may change a note and holds no grant on steps at all:
    # lines arrive through their owner, so the owner decides.
    assert records.new_line_values(
        "tp.Note", "steps", _context("editor", "tests:editor")
    )["label"] == "Step"
    with pytest.raises(AuthorizationError):
        records.new_line_values("tp.Note", "steps", _context("reader", "tests:reader"))
    with pytest.raises(NotFoundError):
        records.new_line_values("tp.Note", "title", _context())


def test_a_new_line_left_short_gets_its_defaults_at_the_save(
    records: RecordsService,
) -> None:
    """The input a REST caller is given says a defaulted line field may be
    left out; the save used to refuse the line for it ("label is required")."""

    session = records.create("tp.Note", _context(), {"title": "Lines", "steps": [{}]})
    stored = records.commit(session, _context())

    read = records.get("tp.Note", stored["id"], _context())
    assert [step["label"] for step in read["steps"]] == ["Step"]

    edit = records.begin_edit("tp.Note", stored["id"], _context())
    kept = dict(edit.values["steps"][0])
    kept["label"] = "Renamed"
    edit.values["steps"] = [kept, {"label": None}, {}]
    with pytest.raises(Exception, match="label is required"):
        # An explicit blank is the caller's own answer, not a gap to fill.
        records.commit(edit, _context())


# --- the doors ----------------------------------------------------------------


def _api_app(tmp_path: Path, *, role: str = "operator") -> tuple[Any, Any, Any]:
    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app

    model = compile_project(_project(tmp_path))
    repository = InMemoryRepository()
    app = build_fastapi_app(
        model,
        RecordsService(model, repository, clock=lambda: NOW),
        DevelopmentTokenAuthenticator(
            TOKEN, Principal("api:test", roles=frozenset({role}))
        ),
    )
    return model, repository, app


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


def test_rest_answers_a_new_records_values(tmp_path: Path) -> None:
    _, _, app = _api_app(tmp_path)

    answer = _rest(app, "POST", "/api/v1/_tide/new-record", json={"entity": "tp.Note"})
    line = _rest(
        app,
        "POST",
        "/api/v1/_tide/new-record",
        json={"entity": "tp.Note", "collection": "steps"},
    )

    assert answer.status_code == 200, answer.text
    assert answer.json() == {
        "values": {
            "kind": "memo",
            "written_at": NOW.isoformat(),
            "author": "api:test",
            "due": (date.today() + timedelta(days=7)).isoformat(),
            # Nobody may read it, so nobody is told how it starts.
            "steps": [],
        }
    }
    assert line.status_code == 200, line.text
    assert line.json() == {"values": {"label": "Step", "logged_at": NOW.isoformat()}}


@pytest.mark.parametrize(
    ("role", "body", "status"),
    [
        ("reader", {"entity": "tp.Note"}, 403),
        ("editor", {"entity": "tp.Note"}, 403),
        ("editor", {"entity": "tp.Note", "collection": "steps"}, 200),
        ("operator", {"entity": "tp.Nothing"}, 404),
        ("operator", {"entity": "tp.Note", "collection": "title"}, 404),
    ],
)
def test_rest_asks_the_grant_the_form_would(
    tmp_path: Path, role: str, body: dict[str, Any], status: int
) -> None:
    _, _, app = _api_app(tmp_path, role=role)

    answer = _rest(app, "POST", "/api/v1/_tide/new-record", json=body)

    assert answer.status_code == status, answer.text


def test_rest_create_fills_what_was_left_out(tmp_path: Path) -> None:
    _, repository, app = _api_app(tmp_path)

    created = _rest(
        app, "POST", "/api/v1/notes", json={"title": "Left out", "steps": [{}]}
    )

    assert created.status_code == 201, created.text
    body = created.json()
    assert body["author"] == "api:test"
    assert [step["label"] for step in body["steps"]] == ["Step"]
    # Unreadable is not unset: the value is stored all the same.
    assert repository.get("tp.Note", body["id"])["secret_code"] == "S-1"


def test_the_remote_terminal_asks_the_server(tmp_path: Path) -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    import httpx

    from tide.api.client import TideApiClient
    from tide.api.remote import RemoteRecordsService

    model, _, app = _api_app(tmp_path)
    base_url = "http://127.0.0.1"
    paths: list[str] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)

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
        created = remote.create("tp.Note", context, {"title": "Remote"})
        line = remote.new_line_values("tp.Note", "steps", context)

    # The server's clock and the server's idea of who is asking.
    assert created.values["written_at"] == NOW
    assert created.values["author"] == "api:test"
    assert created.values["due"] == date.today() + timedelta(days=7)
    assert created.values["title"] == "Remote"
    assert created.original["author"] == "api:test"
    assert line == {"label": "Step", "logged_at": NOW}
    assert paths.count("/api/v1/_tide/new-record") == 2


def test_the_terminal_adds_a_line_with_its_defaults(tmp_path: Path) -> None:
    """The editor may change a note and holds no grant on steps: the line
    comes through the note, as it does on the web and over REST."""

    import asyncio

    from textual_support import wait_until

    from tide.tui import TideApp
    from tide.tui.form import RecordEditScreen

    model = compile_project(_project(tmp_path))
    repository = InMemoryRepository()
    repository.seed("tp.Note", [{"id": 1, "title": "Stored", "steps": []}])
    records = RecordsService(model, repository, clock=lambda: NOW)
    app = TideApp(
        model,
        records,
        RequestContext(
            Principal("tui:editor", roles=frozenset({"editor"})),
            channel=Channel.TUI,
        ),
    )

    async def exercise() -> None:
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause()
            await wait_until(
                pilot,
                lambda: bool(app.screen.query("#records")),
                description="the browse",
            )
            app.open_record(1)
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, RecordEditScreen),
                description="the form",
            )
            screen = app.screen
            pane = screen.collections["steps"]
            screen.action_add_line()
            await pilot.pause()
            assert pane.lines[-1]["label"] == "Step"
            assert pane.lines[-1]["logged_at"] == NOW

    asyncio.run(exercise())
