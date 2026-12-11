"""An associated collection is not part of its record, on any surface.

`crm.Customer.invoices` declares no `cascade`, so a customer's invoices are
a list of `sales.Invoice` narrowed to that customer -- not a value the
customer holds. These pin D4: the key is ABSENT (never an empty list, which
would claim "no rows") from a read, a page, an edit session, a duplicate, a
commit's answer, REST, OpenAPI, MCP and the remote twin -- while the rules
the database answers still see the rows, and an owned collection (`lines`)
stays exactly where it was.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
from typing import Any

import httpx
import pytest
from sqlalchemy import event

from invoicing_variants import rewritten_project, with_runtime
from tide import compile_project
from tide.api.client import TideApiClient
from tide.api.remote import RemoteRecordsService
from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app
from tide.data import InMemoryRepository, QuerySpec, SQLAlchemyRepository, SortField
from tide.data.repository import Repository
from tide.mcp import RuntimeMcpService
from tide.reporting import ReportService
from tide.compiler.normalized import ApplicationModel
from tide.runtime import AuthorizationError, Channel, Principal, RequestContext
from tide.runtime.application import configure_application_runtime
from tide.services import ActionService, AuditHistoryService, RecordsService
from tide.tui import seed_demo_data

ROOT = Path(__file__).parents[1]
INVOICING = ROOT / "applications" / "invoicing"
POLICIES = "security/policies.yaml"
CUSTOMER = "models/crm/customer.yaml"
TOKEN = "tide-associated-collections-test-token"
BASE_URL = "http://127.0.0.1"
ADAPTERS = ("memory", "sql")
# Customer 4 has no invoices: the row a policy over the collection refuses.
NO_INVOICES = {
    "id": 4,
    "code": "NONE",
    "name": "No invoices yet",
    "email": None,
    "active": True,
}


def clerk() -> RequestContext:
    return RequestContext(
        Principal("user:clerk", roles=frozenset({"sales_clerk"})),
        channel=Channel.TUI,
    )


def runtime(adapter: str, model: ApplicationModel) -> tuple[Repository, RecordsService]:
    repository: Repository
    if adapter == "memory":
        repository = InMemoryRepository()
    else:
        sql = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        sql.create_schema()
        repository = sql
    seed_demo_data(model, repository)
    repository.seed("crm.Customer", [dict(NO_INVOICES)])
    return repository, with_runtime(RecordsService(model, repository))


@pytest.fixture
def invoicing() -> ApplicationModel:
    return compile_project(INVOICING)


def page(records: RecordsService, entity: str) -> list[dict[str, Any]]:
    return records.query(entity, QuerySpec(sort=(SortField("id"),)), clerk())


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_customer_holds_no_invoices_on_any_service_path(
    adapter: str, invoicing: ApplicationModel
) -> None:
    _repository, records = runtime(adapter, invoicing)

    read = records.get("crm.Customer", 1, clerk())
    listed = page(records, "crm.Customer")
    session = records.begin_edit("crm.Customer", 1, clerk())
    draft = records.duplicate_draft("crm.Customer", 1, clerk())
    fresh = records.create("crm.Customer", clerk())
    session.set("name", "Adria Consulting d.o.o.")
    committed = records.commit(session, clerk())

    assert read["name"] == "Adria Consulting"
    assert [record["id"] for record in listed] == [1, 2, 3, 4]
    for shown in (read, *listed, session.original, session.values, draft):
        assert "invoices" not in shown
    assert "invoices" not in fresh.values
    assert "invoices" not in fresh.original
    assert "invoices" not in committed
    # The owned collection is untouched: still part of the invoice.
    invoice = records.get("sales.Invoice", 1, clerk())
    assert [line["id"] for line in invoice["lines"]] == [1]


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_an_update_is_audited_without_the_invoices(
    adapter: str, invoicing: ApplicationModel
) -> None:
    _repository, records = runtime(adapter, invoicing)
    session = records.begin_edit("crm.Customer", 1, clerk())
    session.set("name", "Adria Consulting d.o.o.")

    records.commit(session, clerk())

    (event_,) = records.audit_store.record_audit_events(
        entity="crm.Customer", identity=1
    )
    assert [change.field for change in event_.changes] == ["name"]


def test_a_customer_page_reads_no_invoice_rows(invoicing: ApplicationModel) -> None:
    repository, records = runtime("sql", invoicing)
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

    assert not [s for s in statements if re.search(r"FROM SALES_INVOICE", s)]


def counted_project(tmp_path: Path) -> Path:
    """Invoicing whose customers count their invoices -- twice.

    Once as a row policy (rows without invoices are refused, even for an
    update), once as a calculated field. Both are answered from the rows
    where they are, though no customer carries them any more.
    """

    return rewritten_project(
        tmp_path,
        (
            (
                POLICIES,
                "row_policies:\n",
                "row_policies:\n"
                "  - id: customers_with_invoices\n"
                "    entity: crm.Customer\n"
                "    operations: [list, read, update]\n"
                '    criteria: "count(invoices) > 0"\n'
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
        ),
    )


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_policy_and_a_calculated_field_still_count_the_invoices(
    adapter: str, tmp_path: Path
) -> None:
    model = compile_project(counted_project(tmp_path))
    _repository, records = runtime(adapter, model)

    listed = page(records, "crm.Customer")
    read = records.get("crm.Customer", 2, clerk())
    with pytest.raises(AuthorizationError):
        records.get("crm.Customer", 4, clerk())
    session = records.begin_edit("crm.Customer", 1, clerk())
    session.set("name", "Adria Consulting d.o.o.")
    committed = records.commit(session, clerk())

    assert [(record["id"], record["invoice_count"]) for record in listed] == [
        (1, 3),
        (2, 3),
        (3, 3),
    ]
    assert read["invoice_count"] == 3
    assert committed["invoice_count"] == 3
    for shown in (*listed, read, committed, session.values):
        assert "invoices" not in shown


def test_a_policy_recheck_still_refuses_a_customer_who_lost_the_rows(
    tmp_path: Path,
) -> None:
    """The commit re-checks the update policy over rows the session never
    held, so it asks the repository about the row as stored now -- here the
    rows vanished in between."""

    model = compile_project(counted_project(tmp_path))
    repository, records = runtime("memory", model)
    assert isinstance(repository, InMemoryRepository)
    session = records.begin_edit("crm.Customer", 3, clerk())
    session.set("name", "Lovćen")
    for identity in (3, 6, 9):
        repository._records["sales.Invoice"][identity]["customer"] = 1

    with pytest.raises(AuthorizationError):
        records.commit(session, clerk())


def _server(role: str = "sales_clerk") -> tuple[ApplicationModel, Any]:
    model = compile_project(INVOICING)
    repository = InMemoryRepository()
    seed_demo_data(model, repository)
    records = RecordsService(model, repository)
    return model, build_fastapi_app(
        model,
        records,
        DevelopmentTokenAuthenticator(
            TOKEN, Principal("api:test", roles=frozenset({role}))
        ),
    )


def test_rest_and_openapi_carry_no_invoices() -> None:
    _model, app = _server()
    headers = {"Authorization": f"Bearer {TOKEN}"}

    async def exercise() -> tuple[httpx.Response, ...]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            return (
                await client.get("/api/v1/customers/1", headers=headers),
                await client.get("/api/v1/customers", headers=headers),
                await client.get("/api/v1/invoices/1", headers=headers),
            )

    record, listed, invoice = asyncio.run(exercise())
    schemas = app.openapi()["components"]["schemas"]

    assert record.status_code == 200
    assert record.json()["code"] == "ADRIA"
    assert "invoices" not in record.json()
    assert listed.status_code == 200
    assert all("invoices" not in row for row in listed.json()["records"])
    assert invoice.json()["lines"][0]["quantity"] == "10"
    customer = schemas["CrmCustomerRecord"]["properties"]
    assert "code" in customer
    assert "invoices" not in customer
    assert "lines" in schemas["SalesInvoiceRecord"]["properties"]


def test_mcp_carries_no_invoices(invoicing: ApplicationModel) -> None:
    _repository, records = runtime("memory", invoicing)
    actions = ActionService(invoicing, records)
    configure_application_runtime(invoicing, records, actions)
    service = RuntimeMcpService(
        invoicing,
        records,
        actions=actions,
        audits=AuditHistoryService(
            invoicing, actions.execution_store, records, records.security
        ),
        reports=ReportService(invoicing, records),
    )
    context = RequestContext(
        Principal("mcp:test", roles=frozenset({"sales_clerk"})),
        channel=Channel.MCP,
    )

    record = service.record("crm.Customer", "1", context).model_dump(mode="json")

    assert record["record"]["code"] == "ADRIA"
    assert "invoices" not in record["record"]


def test_the_mcp_schema_says_where_the_invoices_are(
    invoicing: ApplicationModel,
) -> None:
    # The record will not carry them, so the schema names the query that
    # will: invoices whose `customer` is this customer.
    _repository, records = runtime("memory", invoicing)
    actions = ActionService(invoicing, records)
    configure_application_runtime(invoicing, records, actions)
    service = RuntimeMcpService(
        invoicing,
        records,
        actions=actions,
        audits=AuditHistoryService(
            invoicing, actions.execution_store, records, records.security
        ),
        reports=ReportService(invoicing, records),
    )
    context = RequestContext(
        Principal("mcp:test", roles=frozenset({"sales_clerk"})),
        channel=Channel.MCP,
    )

    customer = {
        field.name: field
        for field in service.entity_schema("crm.Customer", context).fields
    }
    invoice = {
        field.name: field
        for field in service.entity_schema("sales.Invoice", context).fields
    }

    assert customer["invoices"].type == "collection"
    assert customer["invoices"].target == "sales.Invoice"
    assert customer["invoices"].related_by == "customer"
    # Lines are the invoice's own rows: they arrive with it.
    assert invoice["lines"].related_by is None


def test_the_remote_twin_carries_no_invoices() -> None:
    model, app = _server()
    with _http_client(app) as transport:
        client = TideApiClient(model, BASE_URL, TOKEN, http_client=transport)
        session = client.connect()
        context = RequestContext(
            Principal(session.principal, roles=frozenset(session.roles)),
            channel=Channel.TUI,
        )
        records = RemoteRecordsService(model, client, session)

        read = records.get("crm.Customer", 1, context)
        fresh = records.create("crm.Customer", context)
        edit = records.begin_edit("crm.Customer", 1, context)

    assert read["code"] == "ADRIA"
    for shown in (read, fresh.values, fresh.original, edit.values):
        assert "invoices" not in shown


def _http_client(app: Any) -> httpx.Client:
    def dispatch(request: httpx.Request) -> httpx.Response:
        async def send() -> httpx.Response:
            async with httpx.AsyncClient(
                base_url=BASE_URL, transport=httpx.ASGITransport(app=app)
            ) as client:
                response = await client.request(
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

    return httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(dispatch))

