"""Associated collections: rows that point at a record, not rows it owns.

A collection that declares `cascade` is owned -- part of its record, edited
and checked with it. Any other collection is associated: a list of another
entity narrowed to this record, read through its own query and never held
in the record a rule is checked on.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from invoicing_variants import INVOICING, rewritten_project
from tide import CompilationFailed, compile_project

INVOICE = "models/sales/invoice.yaml"
LINE = "models/sales/invoice_line.yaml"
CUSTOMER = "models/crm/customer.yaml"
POLICIES = "security/policies.yaml"
INVOICE_REPORT = "reports/sales/invoice.yaml"


@pytest.mark.parametrize(
    ("rule", "path", "anchor", "replacement", "location"),
    [
        (
            "validation",
            INVOICE,
            '    assert: "count(lines) > 0"\n',
            '    assert: "count(customer.invoices) > 0"\n',
            ("validations", 0, "assert"),
        ),
        (
            "appearance",
            INVOICE,
            "    when: \"status == 'cancelled'\"\n",
            '    when: "count(customer.invoices) > 10"\n',
            ("appearance", 0, "when"),
        ),
        (
            "action guard",
            INVOICE,
            '    enabled_when: "count(lines) > 0"\n',
            '    enabled_when: "count(customer.invoices) > 0"\n',
            ("actions", "post", "enabled_when"),
        ),
        (
            "field lock",
            LINE,
            "    length: 200\n    required: true\n"
            "    immutable_when: \"invoice.status != 'draft'\"\n",
            "    length: 200\n    required: true\n"
            '    immutable_when: "count(invoice.customer.invoices) > 5"\n',
            ("fields", "description", "immutable_when"),
        ),
        (
            "stored calculated field",
            INVOICE,
            "  lines:\n",
            "  customer_invoices:\n"
            "    type: integer\n"
            "    computed:\n"
            '      expression: "count(customer.invoices)"\n'
            "      materialization: stored\n"
            "\n"
            "  lines:\n",
            ("fields", "customer_invoices", "computed", "expression"),
        ),
        (
            "report expression",
            INVOICE_REPORT,
            "    - expression: \"'Page ' + page_number\"\n",
            "    - expression: \"'Invoices ' + count(customer.invoices)\"\n",
            ("bands", "page_footer", 0, "expression"),
        ),
    ],
)
def test_a_rule_checked_on_the_record_may_not_read_an_associated_collection(
    tmp_path: Path,
    rule: str,
    path: str,
    anchor: str,
    replacement: str,
    location: tuple[object, ...],
) -> None:
    """The rows are not in the record, so the rule could only ever see none.

    `customer.invoices` is reached through a reference on purpose: the
    refusal is about the step that names the collection, wherever it is.
    """

    project = rewritten_project(tmp_path, ((path, anchor, replacement),))

    with pytest.raises(CompilationFailed) as failure:
        compile_project(project)

    refused = [
        diagnostic
        for diagnostic in failure.value.diagnostics
        if diagnostic.code == "TIDE309"
    ]
    assert len(refused) == 1, (rule, failure.value.diagnostics)
    assert refused[0].path == location
    assert "'customer.invoices'" in refused[0].message or (
        "'invoice.customer.invoices'" in refused[0].message
    )
    assert "crm.Customer.invoices" in refused[0].message


def test_rules_the_database_answers_may_read_one(tmp_path: Path) -> None:
    """A query criterion and a calculated field read the rows where they
    are: the database answers them (D2a), and no record carries the rows."""

    project = rewritten_project(
        tmp_path,
        (
            (
                POLICIES,
                "row_policies:\n",
                "row_policies:\n"
                "  - id: customers_with_invoices\n"
                "    entity: crm.Customer\n"
                "    operations: [list]\n"
                '    criteria: "count(invoices) >= 0"\n'
                "\n",
            ),
            (
                CUSTOMER,
                "  invoices:\n",
                "  invoice_count:\n"
                "    type: integer\n"
                "    computed:\n"
                '      expression: "count(invoices)"\n'
                "      materialization: virtual\n"
                "\n"
                "  invoices:\n",
            ),
            (
                CUSTOMER,
                "fields:\n",
                "filters:\n"
                "  with_invoices:\n"
                "    label: With invoices\n"
                '    criteria: "count(invoices) > 0"\n'
                "\n"
                "fields:\n",
            ),
        ),
    )

    model = compile_project(project)

    assert "invoice_count" in model.entity("crm.Customer").fields


def test_the_reference_application_reads_no_associated_collection_in_a_rule() -> None:
    compile_project(INVOICING)
