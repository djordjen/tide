"""A form's section over an associated collection: a list of another entity.

`crm.Customer.invoices` is not part of the customer, so its section is not
an inline editor of rows the record holds. It names a browse view of the
target, carries no actions -- an invoice is edited as an invoice -- and the
manifest describes it as `source: related`: rows the client reads through
the target's own query with the related edge, never off the record.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from invoicing_variants import INVOICING, rewritten_project
from tide import CompilationFailed, compile_project
from tide.api.contracts import TidePresentationFormCollection
from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app
from tide.compiler.normalized import ApplicationModel
from tide.data import InMemoryRepository
from tide.runtime import Principal
from tide.services import RecordsService
from tide.tui import seed_demo_data

CUSTOMER_EDIT = "views/crm/customer-edit.yaml"
POLICIES = "security/policies.yaml"
SECTION = "  - collection: invoices\n    view: sales.Invoice.browse\n"
TOKEN = "tide-related-sections-test-token-long-enough"


@pytest.mark.parametrize(
    ("case", "replacement", "location", "words"),
    [
        (
            "an inline editor",
            "  - collection: invoices\n    view: sales.InvoiceLine.inline_edit\n",
            ("layout", 1, "view"),
            "browse view of sales.Invoice",
        ),
        (
            "a browse of another entity",
            "  - collection: invoices\n    view: crm.Customer.browse\n",
            ("layout", 1, "view"),
            "browse view of sales.Invoice",
        ),
        (
            "no view at all",
            "  - collection: invoices\n",
            ("layout", 1),
            "browse view of sales.Invoice",
        ),
        (
            "actions",
            SECTION + "    actions: [add]\n",
            ("layout", 1, "actions"),
            "edited as records of their own",
        ),
    ],
)
def test_a_related_section_names_a_browse_of_its_rows_and_nothing_else(
    tmp_path: Path,
    case: str,
    replacement: str,
    location: tuple[object, ...],
    words: str,
) -> None:
    project = rewritten_project(tmp_path, ((CUSTOMER_EDIT, SECTION, replacement),))

    with pytest.raises(CompilationFailed) as failure:
        compile_project(project)

    refused = [
        diagnostic
        for diagnostic in failure.value.diagnostics
        if diagnostic.code == "TIDE244"
    ]
    assert len(refused) == 1, (case, failure.value.diagnostics)
    assert refused[0].path == location, case
    assert words in refused[0].message, (case, refused[0].message)
    assert "crm.Customer.invoices" in refused[0].message, case


def test_the_reference_customer_form_declares_its_invoices() -> None:
    model = compile_project(INVOICING)
    layout = model.views["crm.Customer.edit"].data["layout"]

    assert {"collection": "invoices", "view": "sales.Invoice.browse"} in layout


def _manifest(model: ApplicationModel, role: str) -> dict[str, Any]:
    repository = InMemoryRepository()
    seed_demo_data(model, repository)
    app = build_fastapi_app(
        model,
        RecordsService(model, repository),
        DevelopmentTokenAuthenticator(
            TOKEN, Principal("api:test", roles=frozenset({role}))
        ),
    )

    async def fetch() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            return await client.get(
                "/api/v1/_tide/presentation",
                headers={"Authorization": f"Bearer {TOKEN}"},
            )

    response = asyncio.run(fetch())
    assert response.status_code == 200, response.text
    manifest: dict[str, Any] = response.json()
    return manifest


def _sections(manifest: dict[str, Any], form: str) -> dict[str, dict[str, Any]]:
    return {
        section["name"]: section
        for section in manifest["forms"][form]["sections"]
        if section["kind"] == "collection"
    }


def test_the_manifest_describes_the_invoices_as_a_related_list() -> None:
    manifest = _manifest(compile_project(INVOICING), "sales_clerk")
    section = _sections(manifest, "crm.Customer.edit")["invoices"]

    assert section["source"] == "related"
    assert section["entity"] == "sales.Invoice"
    assert section["view"] == "sales.Invoice.browse"
    assert section["query_path"] == "/api/v1/invoices/_query"
    assert section["resource_path"] == "/api/v1/invoices"
    assert section["identity_field"] == "id"
    # The browse's columns, minus the one naming the customer the list is
    # already inside.
    assert [column["name"] for column in section["columns"]] == [
        "number",
        "invoice_date",
        "due_date",
        "status",
        "total",
    ]
    # Everything the invoice list may be asked, by the browse's own rules:
    # `due_date` is calculated, and one value from one row, so it sorts and
    # filters like the stored dates.
    assert section["sortable_fields"] == [
        "number",
        "invoice_date",
        "due_date",
        "status",
        "total",
    ]
    assert section["filterable_fields"] == section["sortable_fields"]
    # The page the invoice list itself asks for.
    assert section["page_size"] == manifest["views"]["sales.Invoice.browse"]["page_size"]
    # Read here, edited as an invoice.
    assert section["writable"] is False
    assert section["fields"] == {}
    assert section["groups"] == []
    assert section["actions"] == []
    assert section["draft_operations"] == []


def test_an_owned_section_says_nothing_about_a_source() -> None:
    manifest = _manifest(compile_project(INVOICING), "sales_clerk")
    lines = _sections(manifest, "sales.Invoice.edit")["lines"]

    assert lines["source"] is None
    assert lines["query_path"] is None
    assert lines["resource_path"] is None
    assert lines["sortable_fields"] == []
    assert lines["filterable_fields"] == []
    assert lines["page_size"] is None
    assert lines["writable"] is True


@pytest.mark.parametrize(
    ("case", "form", "section", "change", "words"),
    [
        (
            "a related list with no page",
            "crm.Customer.edit",
            "invoices",
            {"page_size": None},
            "query paths and page size",
        ),
        (
            "a related list with nowhere to ask",
            "crm.Customer.edit",
            "invoices",
            {"query_path": None},
            "query paths and page size",
        ),
        (
            "a related list edited in place",
            "crm.Customer.edit",
            "invoices",
            {"writable": True},
            "not edited in place",
        ),
        (
            "owned rows paged",
            "sales.Invoice.edit",
            "lines",
            {"page_size": 10},
            "only a related collection is queried as a list",
        ),
        (
            "owned rows sorted by the server",
            "sales.Invoice.edit",
            "lines",
            {"sortable_fields": ["description"]},
            "only a related collection is queried as a list",
        ),
        (
            "owned rows filtered by the server",
            "sales.Invoice.edit",
            "lines",
            {"filterable_fields": ["description"]},
            "only a related collection is queried as a list",
        ),
        (
            "owned rows with a query path",
            "sales.Invoice.edit",
            "lines",
            {"query_path": "/api/v1/invoice-lines/_query"},
            "only a related collection is queried as a list",
        ),
    ],
)
def test_the_contract_keeps_a_list_and_an_editor_apart(
    case: str,
    form: str,
    section: str,
    change: dict[str, Any],
    words: str,
) -> None:
    manifest = _manifest(compile_project(INVOICING), "sales_clerk")
    served = _sections(manifest, form)[section]
    # What the server sent is valid as sent, so the refusal is the change's.
    TidePresentationFormCollection.model_validate(served)

    with pytest.raises(ValidationError) as refused:
        TidePresentationFormCollection.model_validate({**served, **change})

    assert words in str(refused.value), case


def test_related_columns_are_the_ones_the_principal_may_read(
    tmp_path: Path,
) -> None:
    project = rewritten_project(
        tmp_path,
        (
            (
                POLICIES,
                "field_policies:\n",
                "field_policies:\n"
                "  - entity: sales.Invoice\n"
                "    field: total\n"
                "    read: sales.invoice.audit\n"
                "\n",
            ),
        ),
    )
    manifest = _manifest(compile_project(project), "sales_clerk")
    section = _sections(manifest, "crm.Customer.edit")["invoices"]

    assert "total" not in [column["name"] for column in section["columns"]]


@pytest.mark.parametrize(
    ("case", "rewrites", "role"),
    [
        (
            "the collection field is withheld",
            (
                (
                    POLICIES,
                    "field_policies:\n",
                    "field_policies:\n"
                    "  - entity: crm.Customer\n"
                    "    field: invoices\n"
                    "    read: sales.invoice.audit\n"
                    "\n",
                ),
            ),
            "sales_clerk",
        ),
        (
            # Reads an invoice it is handed -- so the columns are readable --
            # but may not list them, which is what the related edge asks.
            "invoices may be read but not listed",
            (
                (
                    "models/sales/invoice.yaml",
                    "  list: sales.invoice.read\n",
                    "  list: sales.invoice.list\n",
                ),
                (
                    POLICIES,
                    "  - sales.invoice.read\n  - sales.invoice.write\n",
                    "  - sales.invoice.list\n"
                    "  - sales.invoice.read\n"
                    "  - sales.invoice.write\n",
                ),
                (
                    POLICIES,
                    "  summary_viewer:\n",
                    "  customer_reader:\n"
                    "    grants:\n"
                    "      - crm.customer.read\n"
                    "      - sales.invoice.read\n"
                    "\n"
                    "  summary_viewer:\n",
                ),
            ),
            "customer_reader",
        ),
    ],
)
def test_no_section_where_the_rows_could_not_be_read(
    tmp_path: Path,
    case: str,
    rewrites: tuple[tuple[str, str, str], ...],
    role: str,
) -> None:
    model = compile_project(rewritten_project(tmp_path, rewrites))
    manifest = _manifest(model, role)

    assert "invoices" not in _sections(manifest, "crm.Customer.edit"), case
    # The customer form itself is still there: only the list is withheld.
    assert "crm.Customer.edit" in manifest["forms"], case


def test_studio_offers_no_action_bar_on_a_related_section() -> None:
    from tide.development import DesignerDocumentReference, StudioService

    structure = StudioService(INVOICING).view_structure(
        DesignerDocumentReference(kind="view", name="crm.Customer.edit")
    )
    invoices = next(
        section for section in structure.sections if section.collection == "invoices"
    )

    assert invoices.kind == "collection"
    assert invoices.inline_view == "sales.Invoice.browse"
    # Reordering an action bar it may not have would write a layout the
    # compiler refuses.
    assert invoices.actions == ()
    assert invoices.available_actions == ()


def test_studio_offers_a_related_list_for_an_unused_associated_collection(
    tmp_path: Path,
) -> None:
    """The Layout dialog adds the customer's invoices back as a list.

    The offer names the target's browse views and is marked related, and the
    section it writes is the one the compiler asks for: the collection and
    the browse, with no action bar.
    """

    import yaml

    from tide.development import DesignerDocumentReference, StudioService

    project = rewritten_project(tmp_path, ((CUSTOMER_EDIT, SECTION, ""),))
    form = DesignerDocumentReference(kind="view", name="crm.Customer.edit")
    service = StudioService(project)

    structure = service.view_structure(form)
    offered = {
        collection.name: collection for collection in structure.available_collections
    }
    assert offered["invoices"].related is True
    assert offered["invoices"].views == ("sales.Invoice.browse",)

    changed = service.add_view_collection(form, "invoices", "sales.Invoice.browse")

    assert changed.valid, changed
    layout = yaml.safe_load(service.document(form).source)["layout"]
    assert layout[-1] == {"collection": "invoices", "view": "sales.Invoice.browse"}
    invoices = next(
        section
        for section in service.view_structure(form).sections
        if section.collection == "invoices"
    )
    assert invoices.actions == ()
    assert "invoices" not in {
        collection.name
        for collection in service.view_structure(form).available_collections
    }


def test_studio_offers_an_inline_editor_only_for_rows_the_record_owns(
    tmp_path: Path,
) -> None:
    from tide.development import (
        DesignerDocumentReference,
        StudioError,
        StudioService,
    )

    project = rewritten_project(tmp_path, ((CUSTOMER_EDIT, SECTION, ""),))
    # An inline editor of invoices exists -- the shape that used to be
    # offered for the customer's invoices, and is now refused there.
    (project / "views/sales/invoice-inline.yaml").write_text(
        "view: sales.Invoice.inline_edit\n"
        "entity: sales.Invoice\n"
        "kind: inline_edit\n"
        "columns: [number, status]\n",
        encoding="utf-8",
    )
    compile_project(project)
    form = DesignerDocumentReference(kind="view", name="crm.Customer.edit")
    service = StudioService(project)

    invoices = next(
        collection
        for collection in service.view_structure(form).available_collections
        if collection.name == "invoices"
    )

    # Offered as a list, never as an editor of rows the customer does not own.
    assert invoices.views == ("sales.Invoice.browse",)
    with pytest.raises(StudioError, match="browse view of sales.Invoice"):
        service.add_view_collection(form, "invoices", "sales.Invoice.inline_edit")
    assert not service.state.dirty
