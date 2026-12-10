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

import asyncio
from datetime import date
from pathlib import Path
from typing import Any, Mapping

import httpx
import pytest
from invoicing_variants import rewritten_project
from sqlalchemy import event
from test_associated_collections_absent import TOKEN, ADAPTERS, clerk, runtime

from tide import compile_project
from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app
from tide.data import QuerySpec, SortField, SQLAlchemyRepository
from tide.reporting import ReportService
from tide.runtime import (
    ActionDisabled,
    AuthorizationError,
    ImmutableFieldError,
    Principal,
    ValidationFailed,
)
from tide.runtime.application import configure_application_runtime
from tide.services import ActionService, RecordsService

INVOICE = "models/sales/invoice.yaml"
LINE = "models/sales/invoice_line.yaml"
REPORT = "reports/sales/invoice.yaml"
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


# --- What a reader is shown: the record's state, a page, a report ---------


def _app(records: RecordsService, actions: ActionService, role: str) -> Any:
    return build_fastapi_app(
        records.model,
        records,
        DevelopmentTokenAuthenticator(
            TOKEN, Principal(f"api:{role}", roles=frozenset({role}))
        ),
        actions=actions,
        reports=ReportService(records.model, records),
    )


def _get(app: Any, *urls: str) -> list[dict[str, Any]]:
    async def fetch() -> list[dict[str, Any]]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            responses = [
                await client.get(url, headers={"Authorization": f"Bearer {TOKEN}"})
                for url in urls
            ]
        for response in responses:
            assert response.status_code == 200, response.text
        return [response.json() for response in responses]

    return asyncio.run(fetch())


def _painted(record: Mapping[str, Any]) -> str | None:
    return ((record.get("_tide") or {}).get("appearance") or {}).get("record")


_MORA_PAINTED = (
    INVOICE,
    "appearance:\n",
    "appearance:\n"
    "  - name: mora\n"
    "    when: \"customer.code == 'MORA'\"\n"
    "    emphasis: danger\n",
)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_record_and_a_page_are_painted_by_the_customer_they_walk_to(
    tmp_path: Path, adapter: str
) -> None:
    records, actions = _services(tmp_path, adapter, [_MORA_PAINTED])
    app = _app(records, actions, "sales_clerk")

    mora, lov, page = _get(
        app,
        f"/api/v1/invoices/{MORA_INVOICE}",
        f"/api/v1/invoices/{LOV_INVOICE}",
        "/api/v1/invoices",
    )

    assert _painted(mora) == "danger"
    assert _painted(lov) is None
    assert [row["id"] for row in page["records"] if _painted(row) == "danger"] == [
        2,
        5,
        8,
    ]
    # The verdict reads the walk; the record still names its customer.
    assert mora["customer"] == MORA


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_fields_open_to_edit_read_the_customer_they_walk_to(
    tmp_path: Path, adapter: str
) -> None:
    records, actions = _services(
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
    app = _app(records, actions, "sales_clerk")

    mora, lov = _get(
        app, f"/api/v1/invoices/{MORA_INVOICE}", f"/api/v1/invoices/{LOV_INVOICE}"
    )

    assert "currency" not in mora["_tide"]["writable_fields"]
    assert "invoice_date" in mora["_tide"]["writable_fields"]
    assert "currency" in lov["_tide"]["writable_fields"]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_the_actions_offered_read_the_customer_they_walk_to(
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
    app = _app(records, actions, "sales_clerk")

    mora, lov = _get(
        app, f"/api/v1/invoices/{MORA_INVOICE}", f"/api/v1/invoices/{LOV_INVOICE}"
    )

    assert mora["_tide"]["actions"]["post"] == {"visible": True, "enabled": False}
    assert lov["_tide"]["actions"]["post"] == {"visible": True, "enabled": True}


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_verdict_reads_only_what_its_reader_may_read(
    tmp_path: Path, adapter: str
) -> None:
    """A colour is a claim about the data, so it is never a way around a grant.

    The summary viewer reads invoices and nothing of customers: a rule over
    the customer's code cannot be evaluated for them, and paints nothing.
    """

    records, actions = _services(tmp_path, adapter, [_MORA_PAINTED])

    (clerk_view,) = _get(
        _app(records, actions, "sales_clerk"), f"/api/v1/invoices/{MORA_INVOICE}"
    )
    viewer, viewer_page = _get(
        _app(records, actions, "summary_viewer"),
        f"/api/v1/invoices/{MORA_INVOICE}",
        "/api/v1/invoices",
    )

    assert _painted(clerk_view) == "danger"
    assert _painted(viewer) is None
    assert not [row for row in viewer_page["records"] if _painted(row) == "danger"]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_report_line_reads_the_customer_it_walks_to(
    tmp_path: Path, adapter: str
) -> None:
    records, _actions = _services(
        tmp_path,
        adapter,
        [
            (
                REPORT,
                "  record_header:\n",
                "  record_header:\n"
                '    - expression: "customer.code"\n'
                "      label: Customer code\n",
            )
        ],
    )

    document = ReportService(records.model, records).build_for_record(
        "sales.invoice", MORA_INVOICE, clerk()
    )

    assert ("Customer code", "MORA") in {
        (value.label, value.text) for value in document.record_values
    }


def test_a_page_reads_the_customers_its_verdicts_walk_to_once(
    tmp_path: Path,
) -> None:
    records, _actions = _services(tmp_path, "sql", [_MORA_PAINTED])
    page = records.query(
        "sales.Invoice", QuerySpec(sort=(SortField("id"),)), clerk()
    )
    repository = records.repository
    assert isinstance(repository, SQLAlchemyRepository)
    statements: list[str] = []

    @event.listens_for(repository.engine, "before_cursor_execute")
    def capture(_connection, _cursor, statement, *_rest) -> None:  # type: ignore[no-untyped-def]
        statements.append(statement)

    states = records.state_values("sales.Invoice", page, clerk())

    assert len(page) == 9
    assert [state["customer"]["code"] for state in states][:3] == [
        "ADRIA",
        "MORA",
        "LOV",
    ]
    assert len([text for text in statements if "crm_customer" in text]) == 1


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_field_withheld_at_the_end_of_a_walk_stays_withheld(
    tmp_path: Path, adapter: str
) -> None:
    """The guard reaches the row a walk laid, not only the record's own fields.

    Here the clerk reads customers but not their code; the auditor reads
    both. A withheld value compared with `!=` is unequal to everything, so
    unguarded the rule would paint every invoice for the clerk; guarded it
    cannot be evaluated and paints nothing. At commit the rule is the
    model's, and still refuses the clerk's save of Mora's invoice.
    """

    records, actions = _services(
        tmp_path,
        adapter,
        [
            (
                INVOICE,
                "appearance:\n",
                "appearance:\n"
                "  - name: not_lov\n"
                "    when: \"customer.code != 'LOV'\"\n"
                "    emphasis: danger\n",
            ),
            _validation("customer.code != 'MORA'"),
            (
                "security/policies.yaml",
                "field_policies:\n",
                "field_policies:\n"
                "  - entity: crm.Customer\n"
                "    field: code\n"
                "    read: crm.customer.audit\n"
                "\n",
            ),
        ],
    )

    (clerk_view,) = _get(
        _app(records, actions, "sales_clerk"), f"/api/v1/invoices/{MORA_INVOICE}"
    )
    (auditor_view,) = _get(
        _app(records, actions, "auditor"), f"/api/v1/invoices/{MORA_INVOICE}"
    )

    assert _painted(clerk_view) is None
    assert _painted(auditor_view) == "danger"
    assert _refused_rules(records, MORA_INVOICE, currency="USD") == {"walked"}


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_report_refuses_a_walk_to_a_value_its_reader_may_not_read(
    tmp_path: Path, adapter: str
) -> None:
    records, _actions = _services(
        tmp_path,
        adapter,
        [
            (
                REPORT,
                "  record_header:\n",
                "  record_header:\n"
                '    - expression: "customer.code"\n'
                "      label: Customer code\n",
            ),
            (
                "security/policies.yaml",
                "field_policies:\n",
                "field_policies:\n"
                "  - entity: crm.Customer\n"
                "    field: code\n"
                "    read: crm.customer.audit\n"
                "\n",
            ),
        ],
    )

    with pytest.raises(AuthorizationError, match="protected in this report"):
        ReportService(records.model, records).build_for_record(
            "sales.invoice", MORA_INVOICE, clerk()
        )
