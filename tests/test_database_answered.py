"""Calculated fields the database answers: counts of rows a record does not hold.

An associated collection is not part of its record (D4), so a calculated
field that counts one cannot be worked out from the record in hand. It is
answered where the rows are -- a correlated subquery in SQL, the in-memory
store's own rows -- and, being one value per row, it sorts and filters too.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import pytest
from sqlalchemy import event

from invoicing_variants import rewritten_project
from test_associated_collections_absent import ADAPTERS, clerk, page, runtime
from tide import CompilationFailed, compile_project
from tide.calculated import calculate, calculated_fields
from tide.compiler.normalized import ApplicationModel
from tide.data import FilterCondition, QuerySpec, SQLAlchemyRepository, SortField
from tide.runtime import AuthorizationError, Channel, Principal, RequestContext
from tide.runtime.application import configure_application_runtime
from tide.runtime.errors import ImmutableFieldError, ValidationFailed
from tide.security import PROTECTED
from tide.services import ActionService

CUSTOMER = "models/crm/customer.yaml"
INVOICE = "models/sales/invoice.yaml"
COLLECTION = "  invoices:\n"


def _customer_field(name: str, expression: str, field_type: str = "integer") -> tuple[str, str, str]:
    return (
        CUSTOMER,
        COLLECTION,
        f"  {name}:\n"
        f"    type: {field_type}\n"
        "    computed:\n"
        f'      expression: "{expression}"\n'
        "      materialization: virtual\n"
        "\n" + COLLECTION,
    )


def _invoice_field(name: str, expression: str, field_type: str = "integer") -> tuple[str, str, str]:
    return (
        INVOICE,
        "  lines:\n",
        f"  {name}:\n"
        f"    type: {field_type}\n"
        "    computed:\n"
        f'      expression: "{expression}"\n'
        "      materialization: virtual\n"
        "\n  lines:\n",
    )


def _compiled(tmp_path: Path, *rewrites: tuple[str, str, str]) -> ApplicationModel:
    return compile_project(rewritten_project(tmp_path, rewrites))


def _shape(model: ApplicationModel, entity: str, field: str) -> Any:
    return model.entity(entity).fields[field].metadata.get("queryable")


def test_a_count_of_an_associated_collection_is_answered_by_the_database(
    tmp_path: Path,
) -> None:
    model = _compiled(
        tmp_path,
        _invoice_field("is_draft", "status == 'draft'", "boolean"),
        _customer_field("invoice_count", "count(invoices)"),
        _customer_field("invoiced", "sum(invoices.total)", "decimal"),
        _customer_field("has_drafts", "any(invoices.is_draft)", "boolean"),
        _customer_field("busy", "invoice_count > 2", "boolean"),
    )

    for name in ("invoice_count", "invoiced", "has_drafts"):
        shape = _shape(model, "crm.Customer", name)
        assert shape is not None, name
        assert shape["database"] is True, name
        assert shape["collections"] == (("invoices", "sales.Invoice"),), name
    # The target's own calculated field is worked out on each invoice.
    assert _shape(model, "crm.Customer", "has_drafts")["computes"] == (
        (("invoices",), "is_draft", "status == 'draft'"),
    )
    # A field reading the count is worked out from it like any other value:
    # queryable, and not itself one the database has to answer.
    busy = _shape(model, "crm.Customer", "busy")
    assert busy is not None
    assert not busy.get("database")
    assert busy["computes"] == (((), "invoice_count", "count(invoices)"),)
    # It is built from the invoices all the same: whoever may read it may
    # read those, and it travels no further than the count does.
    assert busy["collections"] == (("invoices", "sales.Invoice"),)


def test_the_python_half_works_on_rows_and_leaves_database_answers_alone(
    tmp_path: Path,
) -> None:
    model = _compiled(
        tmp_path,
        _invoice_field("is_draft", "status == 'draft'", "boolean"),
        _customer_field("invoice_count", "count(invoices)"),
        _customer_field("has_drafts", "any(invoices.is_draft)", "boolean"),
        _customer_field("busy", "invoice_count > 2", "boolean"),
    )
    fields = {
        field.name: field
        for field in calculated_fields(model.entity("crm.Customer"), model.entities)
    }

    # Every step of a field that folds the rows is the database's to answer;
    # a field reading the answer is worked out like any other.
    assert [step.database for step in fields["has_drafts"].steps] == [True, True]
    assert [step.database for step in fields["busy"].steps] == [True, False]

    # Where the rows are in hand -- the in-memory store -- every step runs,
    # the row-level one on each row.
    rows: dict[str, Any] = {"invoices": [{"status": "posted"}, {"status": "draft"}]}
    assert calculate(fields["has_drafts"], rows) is True
    assert [row["is_draft"] for row in rows["invoices"]] == [False, True]

    # Where only the record is, the database's answer is already on it and
    # stays; what reads it is worked out from it.
    record: dict[str, Any] = {"invoice_count": 3}
    assert calculate(fields["busy"], record, database_answered=True) is True
    assert record["invoice_count"] == 3


def test_an_owned_collection_is_still_counted_from_the_record(tmp_path: Path) -> None:
    model = _compiled(tmp_path, _invoice_field("line_count", "count(lines)"))

    # Owned rows are part of the record and in hand wherever it is: the
    # count is a value over them, as it always was.
    assert _shape(model, "sales.Invoice", "line_count") is None


@pytest.mark.parametrize(
    ("rewrites", "entity", "field", "reason"),
    [
        (
            (_customer_field("mixed", "count(invoices) + length(code)"),),
            "crm.Customer",
            "mixed",
            "also reads 'code'",
        ),
        (
            (_customer_field("deep", "count(invoices.lines)"),),
            "crm.Customer",
            "deep",
            "one field of its rows",
        ),
        (
            (_invoice_field("siblings", "count(customer.invoices)"),),
            "sales.Invoice",
            "siblings",
            "another record's rows",
        ),
        (
            (
                _customer_field("invoice_count", "count(invoices)"),
                _invoice_field("siblings", "customer.invoice_count"),
            ),
            "sales.Invoice",
            "siblings",
            "through a reference",
        ),
        (
            (
                _customer_field("invoice_count", "count(invoices)"),
                _customer_field("busy", "invoice_count > 2", "boolean"),
                _invoice_field("busy_customer", "customer.busy", "boolean"),
            ),
            "sales.Invoice",
            "busy_customer",
            "through a reference",
        ),
        (
            (
                _invoice_field("customer_name", "customer.name", "string"),
                _customer_field("names", "count(invoices.customer_name)"),
            ),
            "crm.Customer",
            "names",
            "not one value from its own row",
        ),
        (
            (_customer_field("label", "'Invoices: ' + count(invoices)", "string"),),
            "crm.Customer",
            "label",
            "concat",
        ),
        (
            (
                _customer_field("invoice_count", "count(invoices)"),
                (CUSTOMER, "    inverse: customer\n", ""),
            ),
            "crm.Customer",
            "invoice_count",
            "no inverse",
        ),
    ],
    ids=[
        "own-field",
        "two-levels",
        "another-record",
        "through-reference",
        "reader-through-reference",
        "walking-item",
        "plus-text",
        "no-inverse",
    ],
)
def test_a_calculated_field_the_database_cannot_answer_is_refused(
    tmp_path: Path,
    rewrites: tuple[tuple[str, str, str], ...],
    entity: str,
    field: str,
    reason: str,
) -> None:
    with pytest.raises(CompilationFailed) as failure:
        _compiled(tmp_path, *rewrites)

    refused = [
        diagnostic
        for diagnostic in failure.value.diagnostics
        if diagnostic.code == "TIDE310"
    ]
    assert len(refused) == 1, failure.value.diagnostics
    assert refused[0].path == ("fields", field, "computed", "expression")
    model_file = {"crm.Customer": CUSTOMER, "sales.Invoice": INVOICE}[entity]
    assert Path(refused[0].location.file).as_posix().endswith(model_file)
    assert reason in refused[0].message, refused[0].message


def test_a_rule_reading_its_own_rows_is_pointed_at_a_calculated_field(
    tmp_path: Path,
) -> None:
    with pytest.raises(CompilationFailed) as failure:
        _compiled(
            tmp_path,
            (
                CUSTOMER,
                "fields:\n",
                "validations:\n"
                "  - id: not_too_many\n"
                '    assert: "count(invoices) < 100"\n'
                "    message: Too many invoices.\n"
                "\n"
                "fields:\n",
            ),
        )

    (refused,) = [
        diagnostic
        for diagnostic in failure.value.diagnostics
        if diagnostic.code == "TIDE309"
    ]
    assert "declare a calculated field on crm.Customer" in refused.message


def test_a_rule_reading_another_records_rows_is_not_offered_one(
    tmp_path: Path,
) -> None:
    # A count reached through a reference is not one the database answers,
    # so the remedy that works on the customer is not offered here.
    with pytest.raises(CompilationFailed) as failure:
        _compiled(
            tmp_path,
            (
                INVOICE,
                '    assert: "count(lines) > 0"\n',
                '    assert: "count(customer.invoices) > 0"\n',
            ),
        )

    (refused,) = [
        diagnostic
        for diagnostic in failure.value.diagnostics
        if diagnostic.code == "TIDE309"
    ]
    assert "declare a calculated field" not in refused.message


# --- The repository answers them -----------------------------------------

POLICIES = "security/policies.yaml"
# Demo data: ADRIA holds invoices 1, 4, 7 (posted), MORA 2 (draft), 5
# (cancelled), 8 (draft), LOV 3, 6 (drafts) and 9 (an empty draft); the
# runtime adds customer 4, NONE, with no invoices at all.
COUNTED = (
    _invoice_field("is_draft", "status == 'draft'", "boolean"),
    _customer_field("invoice_count", "count(invoices)"),
    _customer_field("has_drafts", "any(invoices.is_draft)", "boolean"),
    _customer_field("busy", "invoice_count > 2", "boolean"),
    _customer_field("last_invoiced", "max(invoices.invoice_date)", "date"),
    (
        CUSTOMER,
        COLLECTION,
        "  invoiced:\n"
        "    type: decimal\n"
        "    precision: 12\n"
        "    scale: 2\n"
        "    computed:\n"
        '      expression: "sum(invoices.total)"\n'
        "      materialization: virtual\n"
        "\n" + COLLECTION,
    ),
)
SHOWN = ("invoice_count", "invoiced", "has_drafts", "busy", "last_invoiced")
CANCELLED_HIDDEN = (
    POLICIES,
    "\nfield_policies:\n",
    "\n  - id: live_invoices\n"
    "    entity: sales.Invoice\n"
    "    operations: [list, read]\n"
    "    criteria: \"status != 'cancelled'\"\n"
    "\nfield_policies:\n",
)
CUSTOMER_READER = (
    POLICIES,
    "  invoice_poster:\n",
    "  customer_reader:\n"
    "    grants:\n"
    "      - crm.customer.read\n"
    "\n  invoice_poster:\n",
)


def _answers(record: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(record[name] for name in SHOWN)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_every_reader_of_a_customer_shows_what_the_database_counts(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(adapter, _compiled(tmp_path, *COUNTED))

    listed = page(records, "crm.Customer")
    read = records.get("crm.Customer", 3, clerk())
    session = records.begin_edit("crm.Customer", 3, clerk())
    session.set("name", "Lovćen Studio d.o.o.")
    committed = records.commit(session, clerk())

    assert [(record["id"], *_answers(record)) for record in listed] == [
        (1, 3, Decimal("4610.00"), False, True, date(2026, 7, 13)),
        (2, 3, Decimal("1440.00"), True, True, date(2026, 7, 15)),
        (3, 3, Decimal("1752.50"), True, True, date(2026, 7, 17)),
        (4, 0, Decimal("0.00"), False, False, None),
    ]
    lov = (3, Decimal("1752.50"), True, True, date(2026, 7, 17))
    assert _answers(read) == lov
    assert _answers(committed) == lov
    for shown in (read, committed, *listed):
        assert "invoices" not in shown
        # In the declared type, not merely equal to it: 1 == True.
        assert type(shown["has_drafts"]) is bool
        assert type(shown["invoice_count"]) is int


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_customer_page_sorts_and_filters_by_what_the_database_counts(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(adapter, _compiled(tmp_path, *COUNTED))

    by_amount = records.query(
        "crm.Customer",
        QuerySpec(sort=(SortField("invoiced", descending=True),)),
        clerk(),
    )
    large = records.query(
        "crm.Customer",
        QuerySpec(
            filters=(FilterCondition("invoiced", "gte", Decimal("1500")),),
            sort=(SortField("id"),),
        ),
        clerk(),
    )
    drafting = records.query(
        "crm.Customer",
        QuerySpec(
            filters=(FilterCondition("has_drafts", "eq", True),),
            sort=(SortField("id"),),
        ),
        clerk(),
    )

    assert [record["id"] for record in by_amount] == [1, 3, 2, 4]
    assert [record["id"] for record in large] == [1, 3]
    assert [record["id"] for record in drafting] == [2, 3]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_count_counts_only_the_rows_the_reader_may_read(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(
        adapter, _compiled(tmp_path, *COUNTED, CANCELLED_HIDDEN)
    )

    mora = records.get("crm.Customer", 2, clerk())
    fewer = records.query(
        "crm.Customer",
        QuerySpec(
            filters=(FilterCondition("invoice_count", "lt", 3),),
            sort=(SortField("id"),),
        ),
        clerk(),
    )

    # MORA's cancelled invoice is not one this reader may read, so it is
    # not one it is told about by a count either -- the related list
    # leaves it out the same way.
    assert _answers(mora) == (2, Decimal("1200.00"), True, False, date(2026, 7, 15))
    assert [record["id"] for record in fewer] == [2, 4]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_reader_who_may_not_read_invoices_is_not_told_how_many(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(
        adapter, _compiled(tmp_path, *COUNTED, CUSTOMER_READER)
    )
    reader = RequestContext(
        Principal("user:reader", roles=frozenset({"customer_reader"})),
        channel=Channel.TUI,
    )

    read = records.get("crm.Customer", 1, reader)
    listed = records.query("crm.Customer", QuerySpec(sort=(SortField("id"),)), reader)

    for shown in (read, *listed):
        assert all(shown[name] is PROTECTED for name in SHOWN), shown
    with pytest.raises(AuthorizationError):
        records.query(
            "crm.Customer",
            QuerySpec(sort=(SortField("invoice_count"),)),
            reader,
        )


def test_a_customer_page_reads_its_counts_not_its_invoices(tmp_path: Path) -> None:
    repository, records = runtime("sql", _compiled(tmp_path, *COUNTED))
    assert isinstance(repository, SQLAlchemyRepository)
    statements: list[str] = []

    @event.listens_for(repository.engine, "before_cursor_execute")
    def capture(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append(statement.upper())

    page(records, "crm.Customer")
    records.get("crm.Customer", 1, clerk())

    # No statement reads an invoice row; one per read asks for the counts.
    assert not [s for s in statements if re.search(r"SALES_INVOICE\.NUMBER", s)]
    assert len([s for s in statements if "TIDE_ANSWER_" in s]) == 2


# --- Rules checked on a record see its calculated fields ------------------

INVOICE_COUNT = _customer_field("invoice_count", "count(invoices)")
DUE_AFTER_INVOICE = (
    INVOICE,
    "  - id: invoice_has_lines\n",
    "  - id: due_after_invoice\n"
    '    assert: "due_date > invoice_date"\n'
    "    message: An invoice falls due after it is issued.\n"
    "\n  - id: invoice_has_lines\n",
)
MANY_INVOICES = (
    CUSTOMER,
    "    inverse: customer\n",
    "    inverse: customer\n"
    "\nvalidations:\n"
    "  - id: many_invoices\n"
    "    severity: warning\n"
    '    assert: "invoice_count < 3"\n'
    "    message: This customer already has several invoices.\n",
)
CODE_SETTLED = (
    CUSTOMER,
    "    unique: true\n    edit_mask: {regex: \"[A-Z][A-Z0-9-]{0,19}\"}\n",
    "    unique: true\n    edit_mask: {regex: \"[A-Z][A-Z0-9-]{0,19}\"}\n"
    '    immutable_when: "invoice_count > 0"\n',
)
EMAIL_SETTLED = (
    CUSTOMER,
    "    inverse: customer\n",
    "    inverse: customer\n"
    "\nappearance:\n"
    "  - name: invoiced\n"
    '    when: "invoice_count > 0"\n'
    "    enabled: false\n"
    "    fields: [email]\n",
)
LINE = "models/sales/invoice_line.yaml"
# Value only -- it counts the invoice's own lines -- and built from a
# field that is not: a rule reading it needs both worked out.
READY = _invoice_field("ready", "count(lines) > 0 and due_date > invoice_date", "boolean")
POST_WHEN_READY = (
    INVOICE,
    '    enabled_when: "count(lines) > 0"\n',
    '    enabled_when: "ready"\n',
)
BULK_LINE = (
    LINE,
    "  total:\n",
    "  bulk:\n"
    "    type: boolean\n"
    "    computed:\n"
    '      expression: "quantity > 1"\n'
    "      materialization: virtual\n"
    "\n  total:\n",
)
BULK_SAYS_SO = (
    LINE,
    "  - id: unusual_quantity\n",
    "  - id: bulk_says_so\n"
    '    assert: "bulk or quantity <= 1"\n'
    "    message: A line of more than one is bulk.\n"
    "\n  - id: unusual_quantity\n",
)
AVERAGE_LINE = (
    INVOICE,
    "  lines:\n",
    "  average_line:\n"
    "    type: decimal\n"
    "    precision: 12\n"
    "    scale: 2\n"
    "    computed:\n"
    '      expression: "sum(lines.total) / 3"\n'
    "      materialization: virtual\n"
    "\n  lines:\n",
)
AVERAGE_IS_POSITIVE = (
    INVOICE,
    "  - id: invoice_has_lines\n",
    "  - id: average_is_positive\n"
    '    assert: "average_line >= 0"\n'
    "    message: A line never costs less than nothing.\n"
    "\n  - id: invoice_has_lines\n",
)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_validation_reading_a_calculated_field_sees_it(
    adapter: str, tmp_path: Path
) -> None:
    """`due_date` has no column: a rule reading it saw nothing and refused."""

    _repository, records = runtime(adapter, _compiled(tmp_path, DUE_AFTER_INVOICE))
    session = records.begin_edit("sales.Invoice", 2, clerk())
    session.set("currency", "USD")

    committed = records.commit(session, clerk())

    assert committed["currency"] == "USD"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_warning_reads_what_the_database_counts(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(
        adapter, _compiled(tmp_path, INVOICE_COUNT, MANY_INVOICES)
    )
    busy = records.begin_edit("crm.Customer", 1, clerk())
    busy.set("name", "Adria Consulting d.o.o.")
    quiet = records.begin_edit("crm.Customer", 4, clerk())
    quiet.set("name", "Still no invoices")
    fresh = records.create("crm.Customer", clerk())
    fresh.set("code", "NEW")
    fresh.set("name", "A customer with no invoices yet")

    with pytest.raises(ValidationFailed) as refused:
        records.commit(busy, clerk())
    records.commit(quiet, clerk())
    created = records.commit(fresh, clerk())

    assert [issue.rule for issue in refused.value.issues] == ["many_invoices"]
    # A new customer holds no invoices: it counts none, and is not warned.
    assert created["invoice_count"] == 0


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_immutable_when_reads_what_the_database_counts(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(
        adapter, _compiled(tmp_path, INVOICE_COUNT, CODE_SETTLED)
    )
    invoiced = records.begin_edit("crm.Customer", 1, clerk())
    invoiced.set("code", "ADRIA2")
    uninvoiced = records.begin_edit("crm.Customer", 4, clerk())
    uninvoiced.set("code", "NONE2")

    with pytest.raises(ImmutableFieldError):
        records.commit(invoiced, clerk())
    assert records.commit(uninvoiced, clerk())["code"] == "NONE2"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_appearance_rule_reads_what_the_database_counts_at_commit(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(
        adapter, _compiled(tmp_path, INVOICE_COUNT, EMAIL_SETTLED)
    )
    invoiced = records.begin_edit("crm.Customer", 1, clerk())
    invoiced.set("email", "accounts@adria.example")
    uninvoiced = records.begin_edit("crm.Customer", 4, clerk())
    uninvoiced.set("email", "hello@none.example")

    with pytest.raises(ImmutableFieldError):
        records.commit(invoiced, clerk())
    assert records.commit(uninvoiced, clerk())["email"] == "hello@none.example"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_action_condition_reads_a_calculated_field(
    adapter: str, tmp_path: Path
) -> None:
    model = _compiled(tmp_path, READY, POST_WHEN_READY)
    _repository, records = runtime(adapter, model)
    actions = ActionService(model, records)
    configure_application_runtime(model, records, actions)

    outcome = actions.execute("sales.Invoice", "post", 2, {}, clerk())

    assert outcome.record["status"] == "posted"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_rule_reads_the_lines_calculated_field(
    adapter: str, tmp_path: Path
) -> None:
    _repository, records = runtime(
        adapter, _compiled(tmp_path, BULK_LINE, BULK_SAYS_SO)
    )
    session = records.begin_edit("sales.Invoice", 2, clerk())
    session.set("currency", "USD")

    assert records.commit(session, clerk())["currency"] == "USD"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_value_a_rule_reads_is_not_checked_as_an_input(
    adapter: str, tmp_path: Path
) -> None:
    """184.1666... is what the average is, not a value someone typed in."""

    _repository, records = runtime(
        adapter, _compiled(tmp_path, AVERAGE_LINE, AVERAGE_IS_POSITIVE)
    )
    session = records.begin_edit("sales.Invoice", 6, clerk())
    session.set("currency", "USD")

    assert records.commit(session, clerk())["currency"] == "USD"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_rule_counts_what_its_reader_may_not_be_shown(
    adapter: str, tmp_path: Path
) -> None:
    """The rule is the model's: the count it reads is not withheld from it."""

    keeper = (
        POLICIES,
        "  invoice_poster:\n",
        "  customer_keeper:\n"
        "    grants:\n"
        "      - crm.customer.read\n"
        "      - crm.customer.write\n"
        "\n  invoice_poster:\n",
    )
    _repository, records = runtime(
        adapter, _compiled(tmp_path, INVOICE_COUNT, MANY_INVOICES, keeper)
    )
    context = RequestContext(
        Principal("user:keeper", roles=frozenset({"customer_keeper"})),
        channel=Channel.TUI,
    )
    busy = records.begin_edit("crm.Customer", 1, context)
    busy.set("name", "Adria Consulting d.o.o.")
    quiet = records.begin_edit("crm.Customer", 4, context)
    quiet.set("name", "Still no invoices")

    with pytest.raises(ValidationFailed) as refused:
        records.commit(busy, context)
    committed = records.commit(quiet, context)

    assert [issue.rule for issue in refused.value.issues] == ["many_invoices"]
    assert committed["invoice_count"] is PROTECTED
