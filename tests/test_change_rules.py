"""When these fields change, set those (XAF's OnChanged), at every save.

An entity's `on_change:` rules run in the save -- the web, the terminal,
REST, MCP, a mass update and an action all arrive there -- whenever a field
a rule names under `when` differs from what is stored (ruled 2026-12-11,
"L1 A": they absorb `on_select`). A rule's result can set off the next one.
A rule never overwrites a field the save already changed -- the person's own
edit, or an earlier rule's result -- nor a value an earlier rule worked
from, which is what ends Discount <-> Total without the discount drifting.

A rule is the model's, as a stored calculated field is: it reads the rows
it walks to as stored. What it writes is written as the person saving: a
field they may not change, or one a lock holds, refuses the save.

A form asks as the person edits (`POST /_tide/on-change`): the rules a
field sets off, run over the record as the form holds it, and nothing
stored. The field just changed is the only one taken as the person's -- the
form is answered at the moment, as XAF's OnChanged is -- and what it shows
is what the save then finds.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

import pytest

from tide import compile_project
from tide.data import InMemoryRepository, SQLAlchemyRepository
from tide.diagnostics import CompilationFailed
from tide.runtime import Channel, Principal, RequestContext
from tide.runtime.errors import (
    AuthorizationError,
    ImmutableFieldError,
    NotFoundError,
    ValidationFailed,
)
from tide.services import RecordsService
from tide.services.records import MassUpdateTarget

TOKEN = "change-rules-token-0123456789abcdef"

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: ChangeRules, version: 0.1.0}\n"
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
    "roles:\n"
    "  operator: {grants: [tp.all, tp.edit, tp.view]}\n"
    "  clerk: {grants: [tp.edit, tp.view]}\n"
    "field_policies:\n"
    "- entity: tp.Attendance\n"
    "  field: voucher\n"
    "  write: tp.all\n"
)

GRANTS = (
    "permissions: {list: tp.view, read: tp.view, create: tp.edit,"
    " update: tp.edit, delete: tp.all}\n"
)

COMPANY = (
    "entity: tp.Company\n"
    "display: name\n"
    + GRANTS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  name: {type: string, length: 60, required: true}\n"
    "  fee: {type: decimal, precision: 10, scale: 2}\n"
)

PARTICIPANT = (
    "entity: tp.Participant\n"
    "display: name\n"
    + GRANTS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  name: {type: string, length: 60, required: true}\n"
    "  rank: {type: string, length: 20}\n"
    "  company: {type: reference, target: tp.Company, storage: company_id}\n"
)

TOPIC = (
    "entity: tp.Topic\n"
    "display: name\n"
    + GRANTS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  name: {type: string, length: 60, required: true}\n"
)

ATTENDANCE = (
    "entity: tp.Attendance\n"
    "expose:\n"
    "  tui: true\n"
    "  rest:\n"
    "    path: attendances\n"
    "    operations: [list, get, create, update]\n"
    + GRANTS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  participant:\n"
    "    {type: reference, target: tp.Participant, storage: participant_id,"
    " required: true}\n"
    "  customer:\n"
    "    {type: reference, target: tp.Company, storage: customer_id, required: true}\n"
    "  rank: {type: string, length: 20}\n"
    "  contact: {type: string, length: 60}\n"
    "  voucher: {type: string, length: 20}\n"
    "  status: {type: string, length: 10, default: open}\n"
    "  course_fee: {type: decimal, precision: 10, scale: 2}\n"
    "  discount: {type: decimal, precision: 5, scale: 2, default: 0}\n"
    "  total:\n"
    "    type: decimal\n"
    "    precision: 10\n"
    "    scale: 2\n"
    "    immutable_when: \"status == 'closed'\"\n"
    "  hours: {type: integer}\n"
    "  hours_fee: {type: decimal, precision: 10, scale: 2}\n"
    "  remarks:\n"
    "    type: collection\n"
    "    target: tp.Remark\n"
    "    inverse: attendance\n"
    "    cascade: [create, update]\n"
    "    orphan_delete: true\n"
    "on_change:\n"
    "- when: [participant]\n"
    "  set:\n"
    "    customer: participant.company\n"
    "    rank: participant.rank\n"
    "    contact: participant.company.name\n"
    "- when: [customer]\n"
    "  set:\n"
    "    course_fee: customer.fee\n"
    "    voucher: null\n"
    "- when: [course_fee, discount]\n"
    "  set:\n"
    "    total: 'round(coalesce(course_fee, 0) - coalesce(course_fee, 0)"
    " * coalesce(discount, 0) / 100, 2)'\n"
    "- when: [total]\n"
    "  set:\n"
    "    discount: 'iif(coalesce(course_fee, 0) == 0, 0,"
    " round(100 * (course_fee - coalesce(total, 0)) / course_fee, 2))'\n"
    "- when: [hours]\n"
    "  set:\n"
    "    hours_fee: 'round(customer.fee / hours, 2)'\n"
)

REMARK = (
    "entity: tp.Remark\n"
    + GRANTS
    + "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  topic: {type: reference, target: tp.Topic, storage: topic_id}\n"
    "  title: {type: string, length: 60, required: true}\n"
    "  sort_no: {type: integer}\n"
    "  attendance:\n"
    "    type: reference\n"
    "    target: tp.Attendance\n"
    "    storage: attendance_id\n"
    "    inverse: remarks\n"
    "    required: true\n"
    "    on_delete: cascade\n"
    "on_change:\n"
    "- when: [topic]\n"
    "  set: {title: topic.name}\n"
    "- when: [attendance]\n"
    "  set: {sort_no: 'count(attendance.remarks) * 10'}\n"
)


VIEWS = {
    "views/attendance-browse.yaml": (
        "view: tp.Attendance.browse\n"
        "entity: tp.Attendance\n"
        "kind: browse\n"
        "columns: [participant, total]\n"
    ),
    "views/attendance-edit.yaml": (
        "view: tp.Attendance.edit\n"
        "entity: tp.Attendance\n"
        "kind: form\n"
        "layout:\n"
        "- group: Attendance\n"
        "  rows:\n"
        "  - [participant, customer]\n"
        "  - [course_fee, discount]\n"
        "  - [total, voucher]\n"
        "- collection: remarks\n"
        "  view: tp.Remark.inline_edit\n"
        "  actions: [add, apply, remove]\n"
    ),
    "views/remark-inline.yaml": (
        "view: tp.Remark.inline_edit\n"
        "entity: tp.Remark\n"
        "kind: inline_edit\n"
        "columns: [topic, title]\n"
        "layout:\n"
        "- group: Remark\n"
        "  rows:\n"
        "  - [topic, title]\n"
    ),
}


def _project(tmp_path: Path, **replacements: str) -> Path:
    project = tmp_path / "change-rules"
    files = {
        **VIEWS,
        "tide.yaml": MANIFEST,
        "security/policies.yaml": POLICIES,
        "models/company.yaml": COMPANY,
        "models/participant.yaml": PARTICIPANT,
        "models/topic.yaml": TOPIC,
        "models/attendance.yaml": ATTENDANCE,
        "models/remark.yaml": REMARK,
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
        correlation_id="change-rules",
    )


def _seed(records: RecordsService) -> None:
    """Two companies, a participant at each, a topic; attendance 1 at Adria."""

    for name, fee in (("Adria", "1000.00"), ("Bora", "800.00"), ("Delta", None)):
        session = records.create(
            "tp.Company", _context(), {"name": name, "fee": fee and Decimal(fee)}
        )
        records.commit(session, _context())
    for name, rank, company in (
        ("Ana", "Master", 1),
        ("Bo", "Cadet", 2),
        ("Dee", "Bosun", 3),
    ):
        session = records.create(
            "tp.Participant",
            _context(),
            {"name": name, "rank": rank, "company": company},
        )
        records.commit(session, _context())
    for name in ("Safety", "Navigation"):
        records.commit(records.create("tp.Topic", _context(), {"name": name}), _context())
    session = records.create("tp.Attendance", _context(), {"participant": 1})
    records.commit(session, _context())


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
    service = RecordsService(model, repository)
    _seed(service)
    yield service
    if isinstance(repository, SQLAlchemyRepository):
        repository.dispose()


def _update(
    records: RecordsService, changes: dict[str, Any], role: str = "operator"
) -> dict[str, Any]:
    session = records.begin_edit("tp.Attendance", 1, _context(role))
    session.values.update(changes)
    records.commit(session, _context(role))
    return records.get("tp.Attendance", 1, _context())


# --- the declaration ----------------------------------------------------------


def test_the_rules_are_the_entitys_metadata(tmp_path: Path) -> None:
    model = compile_project(_project(tmp_path))

    rules = model.entity("tp.Attendance").metadata["on_change"]
    assert rules[0] == {
        "when": ("participant",),
        "set": {
            "customer": "participant.company",
            "rank": "participant.rank",
            "contact": "participant.company.name",
        },
    }
    # YAML's null clears; it reaches the model as the expression it means.
    assert rules[1]["set"]["voucher"] == "null"


def _rule(when: str, target: str, expression: str) -> str:
    return (
        "- when: [" + when + "]\n"
        "  set:\n"
        f"    {target}: {expression}\n"
    )


@pytest.mark.parametrize(
    ("rule", "code", "message"),
    [
        (
            _rule("nobody", "rank", "'participant.rank'"),
            "TIDE311",
            "a change rule is set off by a field of tp.Attendance; 'nobody' is not one",
        ),
        (
            _rule("remarks", "rank", "'participant.rank'"),
            "TIDE311",
            "a change rule is set off by a field the save stores; 'remarks' is a collection",
        ),
        (
            _rule("participant", "nobody", "'participant.rank'"),
            "TIDE311",
            "a change rule sets a field of tp.Attendance; 'nobody' is not one",
        ),
        (
            _rule("participant", "id", "1"),
            "TIDE311",
            "a change rule sets a field a person could: 'id' is not one",
        ),
        (
            _rule("participant", "remarks", "null"),
            "TIDE311",
            "a change rule sets a field a person could: 'remarks' is not one",
        ),
        (
            _rule("participant, rank", "rank", "'participant.rank'"),
            "TIDE311",
            "a change rule does not set a field that sets it off: 'rank'",
        ),
        (
            _rule("participant", "customer", "'participant.rank'"),
            "TIDE307",
            "expected 'reference[tp.Company]'",
        ),
        (
            _rule("participant", "contact", "'concat(participant.name, now())'"),
            "TIDE302",
            "now() is read in a default only",
        ),
    ],
)
def test_a_rule_is_refused_where_it_is_declared(
    tmp_path: Path, rule: str, code: str, message: str
) -> None:
    attendance = ATTENDANCE.replace(
        "- when: [hours]\n  set:\n    hours_fee: 'round(customer.fee / hours, 2)'\n",
        rule,
    )
    assert attendance != ATTENDANCE

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, **{"models/attendance.yaml": attendance}))

    found = {(d.code, d.message) for d in caught.value.diagnostics}
    assert any(c == code and message in m for c, m in found), found


def test_a_calculated_field_sets_off_no_rule(tmp_path: Path) -> None:
    # Worked out after the rules run, so it never differs when they look.
    attendance = ATTENDANCE.replace(
        "  hours: {type: integer}\n",
        "  hours: {type: integer}\n"
        "  double:\n"
        "    type: integer\n"
        "    computed: {expression: 'hours * 2', materialization: stored}\n",
    ).replace("- when: [hours]\n", "- when: [double]\n")

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, **{"models/attendance.yaml": attendance}))

    assert (
        "TIDE311",
        "a change rule is set off by a field the save stores; 'double' is calculated",
    ) in {(d.code, d.message) for d in caught.value.diagnostics}


# --- at the save ----------------------------------------------------------------


def test_a_new_record_runs_the_rules_its_values_set_off(
    records: RecordsService,
) -> None:
    stored = records.get("tp.Attendance", 1, _context())

    # Participant -> customer, rank, contact; customer -> fee; fee -> total.
    assert stored["customer"] == 1
    assert stored["rank"] == "Master"
    assert stored["contact"] == "Adria"
    assert stored["course_fee"] == Decimal("1000.00")
    assert stored["total"] == Decimal("1000.00")
    assert stored["discount"] == Decimal("0")


def test_a_changed_field_sets_off_its_rules_and_their_chain(
    records: RecordsService,
) -> None:
    stored = _update(records, {"participant": 2, "voucher": "V-1"})

    assert stored["customer"] == 2
    assert stored["rank"] == "Cadet"
    assert stored["contact"] == "Bora"
    assert stored["course_fee"] == Decimal("800.00")
    assert stored["total"] == Decimal("800.00")
    # The person typed a voucher in this save: the customer rule's clearing
    # does not overwrite it.
    assert stored["voucher"] == "V-1"


def test_a_rule_clears_what_its_trigger_makes_stale(records: RecordsService) -> None:
    _update(records, {"voucher": "V-1"})

    stored = _update(records, {"customer": 2})

    assert stored["voucher"] is None
    assert stored["course_fee"] == Decimal("800.00")


def test_what_the_person_changed_in_the_save_wins(records: RecordsService) -> None:
    stored = _update(records, {"participant": 2, "rank": "Captain"})

    assert stored["rank"] == "Captain"
    assert stored["customer"] == 2


def test_an_unchanged_trigger_sets_off_nothing(records: RecordsService) -> None:
    _update(records, {"rank": "Captain"})

    stored = _update(records, {"contact": "Someone"})

    assert stored["rank"] == "Captain"
    assert stored["contact"] == "Someone"


def test_a_discount_moves_the_total_and_the_total_leaves_it_be(
    records: RecordsService,
) -> None:
    stored = _update(records, {"discount": Decimal("12.50")})

    assert stored["total"] == Decimal("875.00")
    assert stored["discount"] == Decimal("12.50")


def test_a_total_moves_the_discount_and_the_discount_leaves_it_be(
    records: RecordsService,
) -> None:
    stored = _update(records, {"total": Decimal("900.00")})

    assert stored["discount"] == Decimal("10.00")
    assert stored["total"] == Decimal("900.00")


def test_a_fee_moves_the_total_and_the_discount_does_not_drift(
    records: RecordsService,
) -> None:
    _update(records, {"discount": Decimal("12.50")})

    stored = _update(records, {"course_fee": Decimal("3.00")})

    # The total rule worked from the discount: 3 - 0.375, rounded to 2.62.
    # The discount rule, set off by that total, would rework the discount
    # from it into 12.67. A value an earlier rule read is left alone.
    assert stored["total"] == Decimal("2.62")
    assert stored["discount"] == Decimal("12.50")


def test_a_rule_writes_as_the_person_saving(records: RecordsService) -> None:
    # The clerk may change the customer but not the voucher, which the
    # customer rule clears: the save says so rather than writing it.
    _update(records, {"voucher": "V-1"})

    with pytest.raises(AuthorizationError, match="voucher"):
        _update(records, {"customer": 2}, role="clerk")


def test_a_rule_does_not_write_through_a_lock(records: RecordsService) -> None:
    _update(records, {"status": "closed"})

    with pytest.raises(ImmutableFieldError, match="total"):
        _update(records, {"discount": Decimal("5.00")})


def test_a_rule_that_cannot_be_worked_out_says_which(
    records: RecordsService,
) -> None:
    with pytest.raises(ValidationFailed) as caught:
        _update(records, {"hours": 0})

    assert [issue.fields for issue in caught.value.issues] == [("hours_fee",)]
    assert "hours_fee could not be worked out" in caught.value.issues[0].message


def test_a_line_runs_its_own_rules_in_its_owners_save(
    records: RecordsService,
) -> None:
    session = records.begin_edit("tp.Attendance", 1, _context())
    session.values["remarks"] = [{"topic": 1}, {"topic": 2, "title": "Mine"}]
    records.commit(session, _context())

    remarks = records.get("tp.Attendance", 1, _context())["remarks"]
    assert [(r["title"], r["sort_no"]) for r in remarks] == [
        ("Safety", 20),
        ("Mine", 20),
    ]

    # A stored line whose topic did not change keeps the title it has.
    edit = records.begin_edit("tp.Attendance", 1, _context())
    lines = [dict(line) for line in edit.values["remarks"]]
    lines[0]["title"] = "Renamed"
    lines[1]["topic"] = 1
    edit.values["remarks"] = lines
    records.commit(edit, _context())

    remarks = records.get("tp.Attendance", 1, _context())["remarks"]
    assert [(r["title"], r["sort_no"]) for r in remarks] == [
        ("Renamed", 20),
        ("Safety", 20),
    ]


def test_a_mass_update_runs_the_rules_on_every_row(records: RecordsService) -> None:
    result = records.mass_update(
        "tp.Attendance",
        {"discount": Decimal("10.00")},
        (MassUpdateTarget(1),),
        _context(),
    )

    assert result.updated == 1
    assert records.get("tp.Attendance", 1, _context())["total"] == Decimal("900.00")


# --- the doors ----------------------------------------------------------------


def _api(tmp_path: Path) -> Any:
    from fastapi.testclient import TestClient

    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app

    model = compile_project(_project(tmp_path))
    service = RecordsService(model, InMemoryRepository())
    _seed(service)
    app = build_fastapi_app(
        model,
        service,
        DevelopmentTokenAuthenticator(
            TOKEN, Principal("api:test", roles=frozenset({"operator"}))
        ),
    )
    return TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})


def test_a_rest_patch_runs_the_rules(tmp_path: Path) -> None:
    client = _api(tmp_path)

    response = client.patch("/api/v1/attendances/1", json={"participant": 2})

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["customer"], body["course_fee"], body["total"]) == (
        2,
        "800.00",
        "800.00",
    )


def test_a_rest_create_gets_what_the_rules_fill(tmp_path: Path) -> None:
    # The customer is required, and the participant rule is what fills it:
    # the input lets it be left out, as it does a field with a default.
    client = _api(tmp_path)

    response = client.post("/api/v1/attendances", json={"participant": 2})

    assert response.status_code == 201, response.text
    assert response.json()["customer"] == 2


def test_on_select_is_a_change_rule_now(tmp_path: Path) -> None:
    """`on_select: {assign: ...}` filled a line from a picker, and only
    there; `on_change` fills it through every door (ruled "L1 A")."""

    remark = REMARK.replace(
        "  topic: {type: reference, target: tp.Topic, storage: topic_id}\n",
        "  topic:\n"
        "    type: reference\n"
        "    target: tp.Topic\n"
        "    storage: topic_id\n"
        "    on_select: {assign: {title: {from: name}}}\n",
    )
    assert remark != REMARK

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, **{"models/remark.yaml": remark}))

    assert ("TIDE102", ("fields", "topic", "on_select")) in {
        (d.code, tuple(d.path)) for d in caught.value.diagnostics
    }


# --- asking while editing -----------------------------------------------------


MOVED = {
    "customer": 2,
    "rank": "Cadet",
    "contact": "Bora",
    "course_fee": Decimal("800.00"),
    "total": Decimal("800.00"),
}


def test_a_form_is_told_what_a_change_sets(records: RecordsService) -> None:
    changed = records.preview_change(
        "tp.Attendance", "participant", {"participant": 2}, _context(), identity=1
    )

    # The chain, as the save would run it; the discount is what the total
    # was worked from, so it stays. Nothing is stored by asking.
    assert changed == MOVED
    assert records.get("tp.Attendance", 1, _context())["participant"] == 1


def test_a_new_record_is_asked_about_from_what_it_starts_with(
    records: RecordsService,
) -> None:
    changed = records.preview_change(
        "tp.Attendance", "participant", {"participant": 2}, _context()
    )

    assert changed == MOVED
    with pytest.raises(NotFoundError):
        records.get("tp.Attendance", 2, _context())


def test_the_field_just_changed_is_the_only_one_taken_as_the_persons(
    records: RecordsService,
) -> None:
    # A voucher typed before the customer changed is cleared on the spot,
    # as OnChanged would; the save then finds it cleared.
    changed = records.preview_change(
        "tp.Attendance",
        "customer",
        {"customer": 2, "voucher": "V-9"},
        _context(),
        identity=1,
    )

    assert changed["voucher"] is None
    assert changed["course_fee"] == Decimal("800.00")


def test_a_line_is_asked_about_through_its_owner(records: RecordsService) -> None:
    changed = records.preview_change(
        "tp.Attendance",
        "topic",
        {},
        _context(),
        identity=1,
        collection="remarks",
        line={"topic": 2},
    )

    assert changed == {"title": "Navigation"}


def test_a_stored_line_is_asked_about_as_stored(records: RecordsService) -> None:
    session = records.begin_edit("tp.Attendance", 1, _context())
    session.values["remarks"] = [{"topic": 1, "title": "Kept"}]
    records.commit(session, _context())
    (line,) = records.get("tp.Attendance", 1, _context())["remarks"]

    changed = records.preview_change(
        "tp.Attendance",
        "topic",
        {},
        _context(),
        identity=1,
        collection="remarks",
        line={"id": line["id"]},
    )

    # Only the key travelled: the topic the rule reads is the stored line's.
    assert changed == {"title": "Safety"}


def test_a_record_is_asked_about_over_what_is_stored(
    records: RecordsService,
) -> None:
    changed = records.preview_change(
        "tp.Attendance", "discount", {"discount": Decimal("10")}, _context(), identity=1
    )

    # The fee the total is worked from is the stored record's.
    assert changed == {"total": Decimal("900.00")}


def test_a_line_reads_its_owner_as_edited(records: RecordsService) -> None:
    changed = records.preview_change(
        "tp.Attendance",
        "attendance",
        {"remarks": [{"title": "One"}, {"title": "Two"}]},
        _context(),
        identity=1,
        collection="remarks",
        line={"title": "Two"},
    )

    assert changed == {"sort_no": 20}


def test_the_answer_withholds_what_the_asker_may_not_read(tmp_path: Path) -> None:
    policies = POLICIES + "- entity: tp.Attendance\n  field: contact\n  read: tp.all\n"
    model = compile_project(_project(tmp_path, **{"security/policies.yaml": policies}))
    service = RecordsService(model, InMemoryRepository())
    _seed(service)

    changed = service.preview_change(
        "tp.Attendance", "participant", {"participant": 2}, _context("clerk"), identity=1
    )

    assert "contact" not in changed
    assert changed["rank"] == "Cadet"


def test_a_rule_that_cannot_be_worked_out_yet_is_left_for_the_save(
    records: RecordsService,
) -> None:
    changed = records.preview_change(
        "tp.Attendance", "hours", {"hours": 0}, _context(), identity=1
    )

    assert changed == {}


@pytest.mark.parametrize(
    ("role", "field", "collection", "error"),
    [
        ("clerk", "voucher", None, AuthorizationError),
        ("operator", "total", "nothing", NotFoundError),
        ("operator", "nothing", None, NotFoundError),
    ],
)
def test_asking_is_refused_where_editing_is(
    records: RecordsService,
    role: str,
    field: str,
    collection: str | None,
    error: type[Exception],
) -> None:
    with pytest.raises(error):
        records.preview_change(
            "tp.Attendance",
            field,
            {},
            _context(role),
            identity=1,
            collection=collection,
            line={} if collection else None,
        )


def test_rest_answers_what_a_change_sets(tmp_path: Path) -> None:
    client = _api(tmp_path)

    record = client.post(
        "/api/v1/_tide/on-change",
        json={
            "entity": "tp.Attendance",
            "field": "participant",
            "values": {"participant": 2},
            "identity": 1,
        },
    )
    line = client.post(
        "/api/v1/_tide/on-change",
        json={
            "entity": "tp.Attendance",
            "field": "topic",
            "identity": 1,
            "collection": "remarks",
            "line": {"topic": 2},
        },
    )

    assert record.status_code == 200, record.text
    assert record.json() == {
        "values": {
            "customer": 2,
            "rank": "Cadet",
            "contact": "Bora",
            "course_fee": "800.00",
            "total": "800.00",
        }
    }
    assert line.status_code == 200, line.text
    assert line.json() == {"values": {"title": "Navigation"}}


def test_the_manifest_marks_the_fields_that_set_a_rule_off(tmp_path: Path) -> None:
    manifest = _api(tmp_path).get("/api/v1/_tide/presentation").json()

    form = manifest["forms"]["tp.Attendance.edit"]
    fields = form["fields"]
    assert fields["participant"]["sets_off_rules"] is True
    assert fields["discount"]["sets_off_rules"] is True
    assert fields["voucher"]["sets_off_rules"] is False
    (remarks,) = [
        section for section in form["sections"] if section.get("name") == "remarks"
    ]
    assert remarks["fields"]["topic"]["sets_off_rules"] is True
    assert remarks["fields"]["title"]["sets_off_rules"] is False


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"entity": "tp.Nothing", "field": "x"}, 404),
        ({"entity": "tp.Attendance", "field": "topic", "collection": "remarks"}, 422),
        ({"entity": "tp.Attendance", "field": "participant", "values": {"participant": "two"}}, 400),
        ({"entity": "tp.Attendance", "field": "participant", "values": {"nothing": 1}}, 400),
    ],
)
def test_rest_refuses_a_question_it_cannot_read(
    tmp_path: Path, body: dict[str, Any], status: int
) -> None:
    response = _api(tmp_path).post("/api/v1/_tide/on-change", json=body)

    assert response.status_code == status, response.text


def test_the_remote_terminal_asks_the_server(tmp_path: Path) -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    import httpx

    from tide.api.client import TideApiClient
    from tide.api.remote import RemoteRecordsService

    app = _api(tmp_path).app
    model = compile_project(_project(tmp_path / "client"))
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
        changed = remote.preview_change(
            "tp.Attendance", "participant", {"participant": 2}, context, identity=1
        )
        line = remote.preview_change(
            "tp.Attendance",
            "topic",
            {},
            context,
            identity=1,
            collection="remarks",
            line={"topic": 1},
        )

    assert changed == MOVED
    assert line == {"title": "Safety"}
    assert paths.count("/api/v1/_tide/on-change") == 2


def test_the_terminal_form_shows_what_a_change_sets(tmp_path: Path) -> None:
    import asyncio

    from textual.widgets import Input, Select
    from textual_support import wait_until

    from tide.tui import TideApp
    from tide.tui.form import RecordEditScreen

    model = compile_project(_project(tmp_path))
    records = RecordsService(model, InMemoryRepository())
    _seed(records)
    app = TideApp(
        model,
        records,
        RequestContext(
            Principal("tui:operator", roles=frozenset({"operator"})),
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
            await pilot.pause()
            # Opening the record asked nothing: its values are not a change.
            assert screen.query_one("#field-total", Input).value == "1000.00"

            screen.query_one("#field-participant", Select).value = 2
            await wait_until(
                pilot,
                lambda: screen.query_one("#field-total", Input).value == "800.00",
                description="the chain's total",
            )
            assert screen.query_one("#field-customer", Select).value == 2
            assert screen.query_one("#field-course_fee", Input).value == "800.00"

            # A typed field is asked about when the person leaves it.
            discount = screen.query_one("#field-discount", Input)
            discount.focus()
            discount.value = "10"
            await pilot.pause()
            assert screen.query_one("#field-total", Input).value == "800.00"
            screen.query_one("#field-voucher", Input).focus()
            await wait_until(
                pilot,
                lambda: screen.query_one("#field-total", Input).value == "720.00",
                description="the discounted total",
            )

            screen.action_save()
            await wait_until(
                pilot,
                lambda: records.get("tp.Attendance", 1, _context())["participant"]
                == 2,
                description="the save",
            )
            stored = records.get("tp.Attendance", 1, _context())
            assert (stored["customer"], stored["discount"], stored["total"]) == (
                2,
                Decimal("10.00"),
                Decimal("720.00"),
            )

    asyncio.run(exercise())
