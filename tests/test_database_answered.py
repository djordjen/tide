"""Calculated fields the database answers: counts of rows a record does not hold.

An associated collection is not part of its record (D4), so a calculated
field that counts one cannot be worked out from the record in hand. It is
answered where the rows are -- a correlated subquery in SQL, the in-memory
store's own rows -- and, being one value per row, it sorts and filters too.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from invoicing_variants import rewritten_project
from tide import CompilationFailed, compile_project
from tide.calculated import calculate, calculated_fields
from tide.compiler.normalized import ApplicationModel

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
    ],
    ids=[
        "own-field",
        "two-levels",
        "another-record",
        "through-reference",
        "reader-through-reference",
        "walking-item",
        "plus-text",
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
