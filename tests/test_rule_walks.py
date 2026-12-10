"""A rule checked on a record in hand may walk a reference.

The expression language is one criteria system: a calculated field, a named
filter and a row policy already walk `customer.code`. A rule checked on a
record in hand -- a validation, an `immutable_when`, an appearance rule, an
action's condition, a stored calculated field -- holds a reference as an
identity, and walking it raised `cannot traverse int` on every save, locked
every record, hid every action and, for an appearance lock, let the edit
through. The service now lays the rows a rule walks onto the values it reads,
loaded once for the batch and held to their read criteria, so the rule reads
what a calculated field walking the same path reads.

Invoice 2 is Mora Trade's (customer 2, `MORA`) and invoice 3 Lovćen
Studio's (customer 3, `LOV`); both are drafts with one line, on Priority
support (`SUP`, 240.00) and the Annual license (`LIC`, 1200.00).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from invoicing_variants import rewritten_project
from test_associated_collections_absent import ADAPTERS, clerk, runtime

from tide import compile_project
from tide.runtime import ActionDisabled, ImmutableFieldError, ValidationFailed
from tide.runtime.application import configure_application_runtime
from tide.services import ActionService, RecordsService

INVOICE = "models/sales/invoice.yaml"
LINE = "models/sales/invoice_line.yaml"
MORA_INVOICE, LOV_INVOICE = 2, 3
MORA, LOV = 2, 3


def _services(
    tmp_path: Path, adapter: str, rewrites: list[tuple[str, str, str]]
) -> tuple[RecordsService, ActionService]:
    model = compile_project(rewritten_project(tmp_path, rewrites))
    _repository, records = runtime(adapter, model)
    actions = ActionService(model, records)
    configure_application_runtime(model, records, actions)
    return records, actions


def _validation(rule: str, *, severity: str = "") -> tuple[str, str, str]:
    level = f"    severity: {severity}\n" if severity else ""
    return (
        INVOICE,
        "validations:\n",
        "validations:\n"
        "  - id: walked\n"
        f'    assert: "{rule}"\n'
        f"{level}"
        "    message: The walked rule refuses this.\n",
    )


def _save(records: RecordsService, identity: int, **changes: Any) -> dict[str, Any]:
    session = records.begin_edit("sales.Invoice", identity, clerk())
    for name, value in changes.items():
        session.set(name, value)
    return records.commit(session, clerk())


def _refused_rules(records: RecordsService, identity: int, **changes: Any) -> set[str]:
    with pytest.raises(ValidationFailed) as refused:
        _save(records, identity, **changes)
    return {issue.rule for issue in refused.value.issues}


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_validation_reads_the_customer_it_walks_to(
    tmp_path: Path, adapter: str
) -> None:
    records, _actions = _services(
        tmp_path, adapter, [_validation("customer.code != 'MORA'")]
    )

    assert _save(records, LOV_INVOICE, currency="USD")["currency"] == "USD"
    assert _refused_rules(records, MORA_INVOICE, currency="USD") == {"walked"}


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_reference_changed_in_the_edit_walks_to_the_new_row(
    tmp_path: Path, adapter: str
) -> None:
    records, _actions = _services(
        tmp_path, adapter, [_validation("customer.code != 'MORA'")]
    )

    moved = _save(records, MORA_INVOICE, customer=LOV)

    assert moved["customer"] == LOV
    assert _refused_rules(records, LOV_INVOICE, customer=MORA) == {"walked"}


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_warning_walking_a_reference_is_acknowledged_by_its_id(
    tmp_path: Path, adapter: str
) -> None:
    records, _actions = _services(
        tmp_path,
        adapter,
        [_validation("customer.code != 'MORA'", severity="warning")],
    )

    assert _refused_rules(records, MORA_INVOICE, currency="USD") == {"walked"}
    session = records.begin_edit("sales.Invoice", MORA_INVOICE, clerk())
    session.set("currency", "USD")
    saved = records.commit(
        session, clerk(), acknowledged_warnings=frozenset({"walked"})
    )

    assert saved["currency"] == "USD"


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_record_handed_back_keeps_its_reference_as_an_identity(
    tmp_path: Path, adapter: str
) -> None:
    records, _actions = _services(
        tmp_path, adapter, [_validation("customer.code != 'NOBODY'")]
    )

    saved = _save(records, MORA_INVOICE, currency="USD")
    session = records.begin_edit("sales.Invoice", MORA_INVOICE, clerk())

    assert saved["customer"] == MORA
    assert session.original["customer"] == MORA
    assert session.values["customer"] == MORA


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_rule_walks_on_past_its_invoice(tmp_path: Path, adapter: str) -> None:
    records, _actions = _services(
        tmp_path,
        adapter,
        [
            (
                LINE,
                "validations:\n",
                "validations:\n"
                "  - id: walked\n"
                "    assert: \"invoice.customer.code != 'MORA'\"\n"
                "    message: Not for Mora.\n",
            )
        ],
    )

    assert _save(records, LOV_INVOICE, currency="USD")["currency"] == "USD"
    assert _refused_rules(records, MORA_INVOICE, currency="USD") == {"walked"}


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_rule_walks_its_own_reference(tmp_path: Path, adapter: str) -> None:
    records, _actions = _services(
        tmp_path,
        adapter,
        [
            (
                LINE,
                "validations:\n",
                "validations:\n"
                "  - id: walked\n"
                "    assert: \"product.code != 'SUP'\"\n"
                "    message: Not on support.\n",
            )
        ],
    )

    assert _save(records, LOV_INVOICE, currency="USD")["currency"] == "USD"
    assert _refused_rules(records, MORA_INVOICE, currency="USD") == {"walked"}


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_invoice_rule_walks_through_its_lines(tmp_path: Path, adapter: str) -> None:
    records, _actions = _services(
        tmp_path, adapter, [_validation("sum(lines.product.unit_price) < 1000")]
    )

    assert _save(records, MORA_INVOICE, currency="USD")["currency"] == "USD"
    assert _refused_rules(records, LOV_INVOICE, currency="USD") == {"walked"}


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_lock_condition_reads_the_customer_it_walks_to(
    tmp_path: Path, adapter: str
) -> None:
    records, _actions = _services(
        tmp_path,
        adapter,
        [
            (
                INVOICE,
                "  currency:\n",
                "  currency:\n    immutable_when: \"customer.code == 'MORA'\"\n",
            )
        ],
    )

    assert _save(records, LOV_INVOICE, currency="USD")["currency"] == "USD"
    with pytest.raises(ImmutableFieldError, match="is true"):
        _save(records, MORA_INVOICE, currency="USD")


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_appearance_lock_reads_the_customer_it_walks_to(
    tmp_path: Path, adapter: str
) -> None:
    records, _actions = _services(
        tmp_path,
        adapter,
        [
            (
                INVOICE,
                "appearance:\n",
                "appearance:\n"
                "  - name: mora_lock\n"
                "    when: \"customer.code == 'MORA'\"\n"
                "    enabled: false\n"
                "    fields: [currency]\n",
            )
        ],
    )

    assert _save(records, LOV_INVOICE, currency="USD")["currency"] == "USD"
    with pytest.raises(ImmutableFieldError, match="appearance rule"):
        _save(records, MORA_INVOICE, currency="USD")
    # The lock speaks for currency alone: the rule was judged, not failed.
    assert _save(records, MORA_INVOICE, invoice_date=date(2026, 7, 4))[
        "invoice_date"
    ] == date(2026, 7, 4)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_action_condition_reads_the_customer_it_walks_to(
    tmp_path: Path, adapter: str
) -> None:
    records, actions = _services(
        tmp_path,
        adapter,
        [
            (
                INVOICE,
                '    enabled_when: "count(lines) > 0"\n',
                "    enabled_when: \"count(lines) > 0 and customer.code != 'MORA'\"\n",
            )
        ],
    )

    posted = actions.execute(
        "sales.Invoice", "post", LOV_INVOICE, {}, clerk(), idempotency_key="post-lov"
    )
    with pytest.raises(ActionDisabled) as refused:
        actions.execute(
            "sales.Invoice",
            "post",
            MORA_INVOICE,
            {},
            clerk(),
            idempotency_key="post-mora",
        )

    assert posted.record["status"] == "posted"
    assert "could not be evaluated" not in str(refused.value)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_stored_calculated_field_takes_the_customer_it_walks_to(
    tmp_path: Path, adapter: str
) -> None:
    records, _actions = _services(
        tmp_path,
        adapter,
        [
            (
                INVOICE,
                "  lines:\n",
                "  customer_code:\n"
                "    type: string\n"
                "    length: 20\n"
                "    computed:\n"
                '      expression: "customer.code"\n'
                "      materialization: stored\n"
                "\n"
                "  lines:\n",
            )
        ],
    )

    saved = _save(records, MORA_INVOICE, currency="USD")
    moved = _save(records, LOV_INVOICE, customer=MORA)

    assert saved["customer_code"] == "MORA"
    assert saved["customer"] == MORA
    assert moved["customer_code"] == "MORA"
    assert records.get("sales.Invoice", MORA_INVOICE, clerk())["customer_code"] == (
        "MORA"
    )


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_line_stored_field_walks_past_its_invoice_and_leaves_it_whole(
    tmp_path: Path, adapter: str
) -> None:
    """The walk is laid on a copy of the invoice, never on the one saved.

    A line reads its invoice as it stands in the save, so a walk from it
    reaches the invoice's own values -- and laying the customer there would
    write a row where the customer's identity belongs.
    """

    records, _actions = _services(
        tmp_path,
        adapter,
        [
            (
                LINE,
                "  total:\n",
                "  customer_code:\n"
                "    type: string\n"
                "    length: 20\n"
                "    computed:\n"
                '      expression: "invoice.customer.code"\n'
                "      materialization: stored\n"
                "\n"
                "  total:\n",
            )
        ],
    )

    saved = _save(records, MORA_INVOICE, customer=LOV)
    stored = records.get("sales.Invoice", MORA_INVOICE, clerk())

    assert saved["customer"] == LOV
    assert [line["customer_code"] for line in saved["lines"]] == ["LOV"]
    assert stored["customer"] == LOV
    assert [line["customer_code"] for line in stored["lines"]] == ["LOV"]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_row_the_saver_may_not_read_reads_as_empty(
    tmp_path: Path, adapter: str
) -> None:
    """Held to the target's read criteria, as a calculated field's walk is.

    Invoicing hides an inactive customer from every read; a rule walking to
    one finds nothing there, the way a join to a hidden row finds nothing.
    """

    records, _actions = _services(
        tmp_path, adapter, [_validation("not is_empty(customer.code)")]
    )
    retire = records.begin_edit("crm.Customer", MORA, clerk())
    retire.set("active", False)
    records.commit(retire, clerk())

    assert _save(records, LOV_INVOICE, currency="USD")["currency"] == "USD"
    assert _refused_rules(records, MORA_INVOICE, currency="USD") == {"walked"}
