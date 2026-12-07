"""The related edge: an owner's associated rows, read as a page of their own.

`crm.Customer.invoices` is not part of a customer (D4), so "this customer's
invoices" is a query of `sales.Invoice` narrowed by an edge that names the
owner -- `related = (owner entity, collection field, owner identity)`. Like
`lookup_source`, only the edge travels; the server's own model turns it
into `customer == <owner>`. Asking for one owner's rows is reading that
owner, so the owner's security comes first, then the collection field's,
then the target's own.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from invoicing_variants import INVOICING, rewritten_project
from tide import compile_project
from tide.api.client import TideApiClient
from tide.api.remote import RemoteRecordsService
from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app
from tide.compiler.normalized import ApplicationModel
from tide.data import (
    FilterCondition,
    InMemoryRepository,
    QuerySpec,
    SQLAlchemyRepository,
    SortField,
    SummaryRequest,
)
from tide.data.repository import Repository
from tide.runtime import (
    AuthorizationError,
    Channel,
    InvalidQueryCursor,
    NotFoundError,
    Principal,
    QueryFieldError,
    RequestContext,
)
from tide.services import RecordsService
from tide.tui import seed_demo_data

ADAPTERS = ("memory", "sql")
TOKEN = "tide-related-edge-test-token-long-enough"
BASE_URL = "http://127.0.0.1"
EXTRA_CUSTOMERS = (
    # No invoices at all: an empty page, not an error.
    {"id": 4, "code": "NONE", "name": "No invoices yet", "email": None, "active": True},
    # Hidden by `active_customers`: reading its invoices is reading it.
    {"id": 5, "code": "GONE", "name": "Retired Co", "email": None, "active": False},
)


def as_role(role: str) -> RequestContext:
    return RequestContext(
        Principal(f"user:{role}", roles=frozenset({role})), channel=Channel.TUI
    )


def clerk() -> RequestContext:
    return as_role("sales_clerk")


def runtime(adapter: str, model: ApplicationModel) -> RecordsService:
    repository: Repository
    if adapter == "memory":
        repository = InMemoryRepository()
    else:
        sql = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        sql.create_schema()
        repository = sql
    seed_demo_data(model, repository)
    repository.seed("crm.Customer", [dict(row) for row in EXTRA_CUSTOMERS])
    return RecordsService(model, repository)


def invoices_of(customer: int, **options: Any) -> QuerySpec:
    return QuerySpec(related=("crm.Customer", "invoices", customer), **options)


def ids(records: Any) -> list[Any]:
    return [record["id"] for record in records]


@pytest.fixture(params=ADAPTERS)
def records(request: pytest.FixtureRequest) -> RecordsService:
    return runtime(str(request.param), compile_project(INVOICING))


def test_an_owners_invoices_are_a_page_of_invoices(records: RecordsService) -> None:
    by_id = (SortField("id"),)

    first = records.query_page("sales.Invoice", invoices_of(1, sort=by_id), clerk())
    second = records.query_page("sales.Invoice", invoices_of(2, sort=by_id), clerk())
    none = records.query_page("sales.Invoice", invoices_of(4, sort=by_id), clerk())

    assert ids(first.records) == [1, 4, 7]
    assert ids(second.records) == [2, 5, 8]
    assert none.records == ()
    assert none.next_cursor is None


def test_the_edge_sorts_filters_pages_and_summarizes_like_any_query(
    records: RecordsService,
) -> None:
    drafts = records.query(
        "sales.Invoice",
        invoices_of(2, filters=(FilterCondition("status", "eq", "draft"),)),
        clerk(),
    )
    newest_first = records.query(
        "sales.Invoice",
        invoices_of(2, sort=(SortField("number", descending=True),)),
        clerk(),
    )
    page_one = records.query_page(
        "sales.Invoice", invoices_of(2, sort=(SortField("id"),), limit=2), clerk()
    )
    assert page_one.next_cursor is not None
    page_two = records.query_page(
        "sales.Invoice",
        invoices_of(
            2, sort=(SortField("id"),), limit=2, cursor=page_one.next_cursor
        ),
        clerk(),
    )
    counted = records.query_page(
        "sales.Invoice",
        invoices_of(1, summaries=(SummaryRequest("id", "count"),)),
        clerk(),
    )

    assert sorted(ids(drafts)) == [2, 8]
    assert ids(newest_first) == [8, 5, 2]
    assert ids(page_one.records) == [2, 5]
    assert ids(page_two.records) == [8]
    assert page_two.next_cursor is None
    assert counted.summaries == ((SummaryRequest("id", "count"), 3),)


def test_a_cursor_issued_for_one_owner_is_refused_for_another(
    records: RecordsService,
) -> None:
    page = records.query_page(
        "sales.Invoice", invoices_of(2, sort=(SortField("id"),), limit=2), clerk()
    )
    assert page.next_cursor is not None

    with pytest.raises(InvalidQueryCursor):
        records.query_page(
            "sales.Invoice",
            invoices_of(1, sort=(SortField("id"),), limit=2, cursor=page.next_cursor),
            clerk(),
        )
    with pytest.raises(InvalidQueryCursor):
        # Nor does it carry over to the unnarrowed list.
        records.query_page(
            "sales.Invoice",
            QuerySpec(sort=(SortField("id"),), limit=2, cursor=page.next_cursor),
            clerk(),
        )


def test_the_column_values_offered_are_the_owners_rows_only(
    records: RecordsService,
) -> None:
    answer = records.distinct_values(
        "sales.Invoice",
        "status",
        (),
        clerk(),
        related=("crm.Customer", "invoices", 2),
    )

    assert [value for value, _display in answer.values] == ["cancelled", "draft"]


def test_reading_an_owners_rows_is_reading_the_owner(records: RecordsService) -> None:
    """The edge answers exactly what reading the owner would."""

    with pytest.raises(AuthorizationError):
        # Hidden by the `active_customers` row policy, as its own read is.
        records.query("sales.Invoice", invoices_of(5), clerk())
    with pytest.raises(AuthorizationError):
        records.get("crm.Customer", 5, clerk())
    with pytest.raises(NotFoundError):
        records.query("sales.Invoice", invoices_of(99), clerk())
    with pytest.raises(AuthorizationError):
        # May list invoices, may not read customers at all.
        records.query("sales.Invoice", invoices_of(1), as_role("summary_viewer"))


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_a_withheld_collection_field_refuses_the_edge(
    adapter: str, tmp_path: Path
) -> None:
    project = rewritten_project(
        tmp_path,
        (
            (
                "security/policies.yaml",
                "field_policies:\n",
                "field_policies:\n"
                "  - entity: crm.Customer\n"
                "    field: invoices\n"
                "    read: sales.invoice.audit\n"
                "\n",
            ),
        ),
    )
    records = runtime(adapter, compile_project(project))

    with pytest.raises(AuthorizationError):
        records.query("sales.Invoice", invoices_of(1), clerk())
    # The auditor holds the grant, so the same edge answers.
    assert ids(
        records.query(
            "sales.Invoice", invoices_of(1, sort=(SortField("id"),)), as_role("auditor")
        )
    ) == [1, 4, 7]


@pytest.mark.parametrize(
    ("queried", "edge"),
    [
        ("sales.Invoice", ("crm.Nobody", "invoices", 1)),
        ("sales.Invoice", ("crm.Customer", "nothing", 1)),
        # A reference, not a collection.
        ("crm.Customer", ("sales.Invoice", "customer", 1)),
        # Owned: its rows are in the record, read the record.
        ("sales.InvoiceLine", ("sales.Invoice", "lines", 1)),
        # Names some other entity's rows.
        ("catalog.Product", ("crm.Customer", "invoices", 1)),
    ],
)
def test_a_bad_edge_is_a_bad_query(
    records: RecordsService, queried: str, edge: tuple[str, str, Any]
) -> None:
    with pytest.raises(QueryFieldError):
        records.query(queried, QuerySpec(related=edge), clerk())


def _server() -> tuple[ApplicationModel, Any]:
    model = compile_project(INVOICING)
    repository = InMemoryRepository()
    seed_demo_data(model, repository)
    repository.seed("crm.Customer", [dict(row) for row in EXTRA_CUSTOMERS])
    return model, build_fastapi_app(
        model,
        RecordsService(model, repository),
        DevelopmentTokenAuthenticator(
            TOKEN, Principal("api:test", roles=frozenset({"sales_clerk"}))
        ),
    )


def test_rest_reads_an_owners_rows_through_the_edge() -> None:
    _model, app = _server()
    headers = {"Authorization": f"Bearer {TOKEN}"}

    def edge(entity: str, field: str, identity: Any) -> dict[str, Any]:
        return {"related": {"entity": entity, "field": field, "identity": identity}}

    async def exercise() -> dict[str, httpx.Response]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:

            async def ask(path: str, body: dict[str, Any]) -> httpx.Response:
                return await client.post(path, json=body, headers=headers)

            return {
                "page": await ask(
                    "/api/v1/invoices/_query",
                    {**edge("crm.Customer", "invoices", 2), "sort": [{"field": "id"}]},
                ),
                "text identity": await ask(
                    "/api/v1/invoices/_query", edge("crm.Customer", "invoices", "2")
                ),
                "hidden owner": await ask(
                    "/api/v1/invoices/_query", edge("crm.Customer", "invoices", 5)
                ),
                "missing owner": await ask(
                    "/api/v1/invoices/_query", edge("crm.Customer", "invoices", 99)
                ),
                "owned edge": await ask(
                    "/api/v1/invoices/_query", edge("sales.Invoice", "lines", 1)
                ),
                "bad identity": await ask(
                    "/api/v1/invoices/_query", edge("crm.Customer", "invoices", "x")
                ),
                "unknown key": await ask(
                    "/api/v1/invoices/_query",
                    {"related": {"entity": "crm.Customer", "field": "invoices",
                                 "identity": 2, "criteria": "true"}},
                ),
                "distinct": await ask(
                    "/api/v1/invoices/_distinct",
                    {**edge("crm.Customer", "invoices", 2), "field": "status"},
                ),
                "hidden owner read": await client.get(
                    "/api/v1/customers/5", headers=headers
                ),
                "missing owner read": await client.get(
                    "/api/v1/customers/99", headers=headers
                ),
            }

    answers = asyncio.run(exercise())

    assert answers["page"].status_code == 200
    assert ids(answers["page"].json()["records"]) == [2, 5, 8]
    assert answers["text identity"].status_code == 200
    assert sorted(ids(answers["text identity"].json()["records"])) == [2, 5, 8]
    # The owner refuses the edge exactly as it refuses its own read.
    assert answers["hidden owner"].status_code == 403
    assert answers["hidden owner read"].status_code == 403
    assert answers["missing owner"].status_code == 404
    assert answers["missing owner read"].status_code == 404
    assert answers["owned edge"].status_code == 400
    assert answers["bad identity"].status_code == 400
    # Only the edge travels: no expression can ride along with it.
    assert answers["unknown key"].status_code == 422
    assert answers["distinct"].status_code == 200
    assert [item["value"] for item in answers["distinct"].json()["values"]] == [
        "cancelled",
        "draft",
    ]


def test_the_remote_twin_forwards_the_edge_and_nothing_else() -> None:
    model, app = _server()
    sent: list[bytes] = []
    with _http_client(app, sent) as transport:
        client = TideApiClient(model, BASE_URL, TOKEN, http_client=transport)
        session = client.connect()
        context = RequestContext(
            Principal(session.principal, roles=frozenset(session.roles)),
            channel=Channel.TUI,
        )
        records = RemoteRecordsService(model, client, session)

        page = records.query_page(
            "sales.Invoice", invoices_of(2, sort=(SortField("id"),)), context
        )
        plain = records.query_page(
            "sales.Invoice", QuerySpec(sort=(SortField("id"),), limit=3), context
        )

    assert ids(page.records) == [2, 5, 8]
    assert ids(plain.records) == [1, 2, 3]
    queries = [body for body in sent if b'"sort"' in body]
    assert b'"related":{"entity":"crm.Customer","field":"invoices","identity":2}' in (
        queries[0].replace(b" ", b"")
    )
    # A query that names no edge stays byte-identical to what it always sent.
    assert b"related" not in queries[1]


def _http_client(app: Any, sent: list[bytes]) -> httpx.Client:
    def dispatch(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)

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
