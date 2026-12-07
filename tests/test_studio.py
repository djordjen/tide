from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
from pathlib import Path
import shutil
from typing import Any, get_args

import pytest
import yaml
from textual.containers import Horizontal
from textual.pilot import Pilot
from textual.widgets import Button, DataTable, Input, Select, Static, TextArea, Tree

from invoicing_variants import rewritten_project
from textual_support import press_button, wait_until
from tide.cli import main
from tide.development import DesignerDocumentReference, StudioError, StudioService
from tide.model.source import FieldType
from tide.tui import StudioApp
from tide.tui.studio import (
    StudioGroupsScreen,
    StudioLayoutScreen,
    StudioPreviewScreen,
    StudioSaveScreen,
)


ROOT = Path(__file__).parents[1]
INVOICING = ROOT / "applications" / "invoicing"


def test_studio_service_builds_semantic_tree_without_writing_sources() -> None:
    before = _source_state(INVOICING)

    service = StudioService(INVOICING)
    workspace = service.workspace
    invoice = service.document(
        DesignerDocumentReference(kind="entity", name="sales.Invoice")
    )

    assert workspace.application == "TIDE Invoicing"
    assert workspace.valid
    assert (workspace.entity_count, workspace.view_count, workspace.report_count) == (
        4,
        9,
        2,
    )
    assert [group.label for group in workspace.groups] == [
        "Application",
        "Entities",
        "Views",
        "Reports",
        "Source files",
    ]
    entities = next(group for group in workspace.groups if group.kind == "entity")
    assert [document.label for document in entities.documents] == [
        "catalog.Product",
        "crm.Customer",
        "sales.Invoice",
        "sales.InvoiceLine",
    ]
    assert invoice.file == "models/sales/invoice.yaml"
    assert invoice.properties[0].name == "entity"
    assert invoice.properties[0].value == "sales.Invoice"
    assert invoice.properties[0].editable is False
    assert next(item for item in invoice.properties if item.name == "fields").value == (
        "16 properties"
    )
    label = next(item for item in invoice.properties if item.path == ("label",))
    assert label.editable is True
    assert (
        next(
            item
            for item in invoice.properties
            if item.path == ("fields", "number", "length")
        ).value
        == "30"
    )
    field_type = next(
        item for item in invoice.properties if item.path == ("fields", "id", "type")
    )
    assert field_type.editor == "choice"
    # Derived from the contract rather than restated: Studio offers whatever
    # the metadata declares, and a list written out again here would only ever
    # record how many types existed the day it was written.
    assert field_type.choices == get_args(FieldType)
    primary_key = next(
        item
        for item in invoice.properties
        if item.path == ("fields", "id", "primary_key")
    )
    assert primary_key.editor == "boolean"
    assert primary_key.choices == ("true", "false")
    assert "actions:" in invoice.source
    assert _source_state(INVOICING) == before


def test_studio_service_edits_typed_properties_with_diff_undo_and_validation() -> None:
    before = _source_state(INVOICING)
    service = StudioService(INVOICING)
    invoice = DesignerDocumentReference(kind="entity", name="sales.Invoice")

    changed = service.set_property(invoice, ("label",), "Sales invoices")

    assert changed.valid
    assert changed.dirty
    assert changed.can_undo
    assert changed.changed_files == ("models/sales/invoice.yaml",)
    assert "-label: Invoices" in changed.diff
    assert "+label: Sales invoices" in changed.diff
    assert "label: Sales invoices" in service.document(invoice).source

    restored = service.undo()
    assert restored.valid
    assert not restored.dirty
    assert restored.can_redo
    assert "label: Invoices" in service.document(invoice).source

    repeated = service.redo()
    assert repeated.dirty
    assert "label: Sales invoices" in service.document(invoice).source

    invalid = service.set_property(invoice, ("display",), "missing")
    assert not invalid.valid
    assert invalid.can_undo
    assert invalid.diagnostics[0]["code"] == "TIDE215"
    assert invalid.workspace.application == "TIDE Invoicing"
    assert invalid.workspace.entity_count == 4

    with pytest.raises(StudioError, match="not directly editable"):
        service.set_property(invoice, ("entity",), "sales.RenamedInvoice")

    assert _source_state(INVOICING) == before


def test_studio_service_preserves_existing_scalar_types() -> None:
    service = StudioService(INVOICING)
    invoice = DesignerDocumentReference(kind="entity", name="sales.Invoice")

    service.set_property(invoice, ("fields", "number", "length"), "40")
    source = service.document(invoice).source

    assert "    length: 40" in source
    assert '    length: "40"' not in source
    with pytest.raises(StudioError, match="requires an integer"):
        service.set_property(invoice, ("fields", "number", "length"), "forty")
    with pytest.raises(StudioError, match="requires one of"):
        service.set_property(invoice, ("fields", "id", "type"), "currency")


def test_studio_service_applies_expert_yaml_in_memory_without_identity_bypass() -> None:
    before = _source_state(INVOICING)
    service = StudioService(INVOICING)
    invoice = DesignerDocumentReference(kind="entity", name="sales.Invoice")
    original = service.document(invoice).source
    replacement = original.replace("label: Invoices", "label: Expert invoices")

    changed = service.replace_document_source(invoice, replacement)

    assert changed.valid
    assert changed.dirty
    assert changed.can_undo
    assert "+label: Expert invoices" in changed.diff
    assert service.document(invoice).source == replacement
    assert service.undo().dirty is False

    with pytest.raises(StudioError, match="TIDEDES003"):
        service.replace_document_source(invoice, "entity: [\n")
    with pytest.raises(StudioError, match="TIDEDES012"):
        service.replace_document_source(
            invoice,
            original.replace("sales.Invoice", "sales.RenamedInvoice", 1),
        )

    assert _source_state(INVOICING) == before


def test_studio_service_resolves_list_form_and_inline_view_structure() -> None:
    before = _source_state(INVOICING)
    service = StudioService(INVOICING)

    browse = service.view_structure(
        DesignerDocumentReference(kind="view", name="sales.Invoice.browse")
    )
    inline = service.view_structure(
        DesignerDocumentReference(
            kind="view",
            name="sales.InvoiceLine.inline_edit",
        )
    )
    form = service.view_structure(
        DesignerDocumentReference(kind="view", name="sales.Invoice.edit")
    )

    assert browse.kind == "browse"
    assert browse.tracks[0].label == "Table columns"
    assert tuple(field.name for field in browse.fields) == (
        "number",
        "invoice_date",
        "due_date",
        "customer",
        "status",
        "total",
    )
    assert all(field.editable for field in browse.fields)
    assert [track.label for track in inline.tracks] == [
        "Table columns",
        "Line editor · left column",
        "Line editor · right column",
    ]
    inline_fields = {field.key: field for field in inline.fields}
    assert tuple(inline_fields[key].name for key in inline.tracks[1].fields) == (
        "line_number",
        "product",
        "description",
    )
    assert tuple(inline_fields[key].name for key in inline.tracks[2].fields) == (
        "unit_price",
        "quantity",
    )
    assert tuple(field.name for field in inline.available_fields) == (
        "id",
        "invoice",
    )
    assert inline_fields["layout-left:product"].can_move_right
    assert inline_fields["layout-right:quantity"].can_move_left
    assert not inline_fields["layout-left:description"].can_move_right
    assert [track.label for track in form.tracks] == [
        "Form · left column",
        "Form · right column",
    ]
    form_fields = {field.key: field for field in form.fields}
    assert form_fields["layout-left:invoice_date"].can_move_right
    assert not form_fields["layout-left:total"].can_move_right
    assert [
        (group.label, group.position, group.field_count) for group in form.groups
    ] == [
        ("Invoice", 0, 6),
        ("Totals", 2, 1),
        ("Posting", 3, 4),
        ("Cancellation", 4, 3),
    ]
    assert not form.groups[0].can_move_down
    assert not form.groups[1].can_move_up
    assert form.groups[1].can_move_down
    assert form.groups[2].can_move_up
    assert form.can_create_group
    assert form.editable
    assert _source_state(INVOICING) == before


def test_studio_service_moves_view_fields_atomically_with_undo() -> None:
    before = _source_state(INVOICING)
    service = StudioService(INVOICING)
    browse = DesignerDocumentReference(kind="view", name="sales.Invoice.browse")
    inline = DesignerDocumentReference(
        kind="view",
        name="sales.InvoiceLine.inline_edit",
    )
    form = DesignerDocumentReference(kind="view", name="sales.Invoice.edit")

    changed = service.move_view_field(browse, "columns:customer", -1)

    assert changed.valid
    assert changed.can_undo
    assert changed.changed_files == ("views/sales/invoice-browse.yaml",)
    assert (
        "columns: [number, invoice_date, customer, due_date, status, total]"
        in service.document(browse).source
    )
    assert tuple(
        field.name
        for field in service.view_structure(browse).fields
        if field.track == "columns"
    ) == ("number", "invoice_date", "customer", "due_date", "status", "total")
    assert not service.undo().dirty

    changed = service.move_view_field(inline, "layout-left:description", -1)

    assert changed.valid
    structure = service.view_structure(inline)
    by_key = {field.key: field for field in structure.fields}
    left = next(track for track in structure.tracks if track.key == "layout-left")
    assert tuple(by_key[key].name for key in left.fields) == (
        "line_number",
        "description",
        "product",
    )
    source = service.document(inline).source
    assert "      - [description, quantity]" in source
    assert "      - [product]" in source
    assert not service.undo().dirty

    changed = service.move_view_field(form, "layout-left:invoice_date", -1)

    assert changed.valid
    form_structure = service.view_structure(form)
    form_fields = {field.key: field for field in form_structure.fields}
    form_left = next(
        track for track in form_structure.tracks if track.key == "layout-left"
    )
    assert tuple(form_fields[key].name for key in form_left.fields)[:3] == (
        "invoice_date",
        "number",
        "customer",
    )
    source = service.document(form).source
    assert "      - [invoice_date, status]" in source
    assert "      - [number, due_date]" in source
    assert not service.undo().dirty
    assert _source_state(INVOICING) == before


def test_studio_service_swaps_view_columns_without_crossing_groups() -> None:
    before = _source_state(INVOICING)
    service = StudioService(INVOICING)
    inline = DesignerDocumentReference(
        kind="view",
        name="sales.InvoiceLine.inline_edit",
    )
    form = DesignerDocumentReference(kind="view", name="sales.Invoice.edit")

    changed = service.move_view_field_across(inline, "layout-left:product", 1)

    assert changed.valid
    inline_structure = service.view_structure(inline)
    inline_fields = {field.key: field for field in inline_structure.fields}
    left = next(
        track for track in inline_structure.tracks if track.key == "layout-left"
    )
    right = next(
        track for track in inline_structure.tracks if track.key == "layout-right"
    )
    assert tuple(inline_fields[key].name for key in left.fields) == (
        "line_number",
        "quantity",
        "description",
    )
    assert tuple(inline_fields[key].name for key in right.fields) == (
        "unit_price",
        "product",
    )
    assert "      - [quantity, product]" in service.document(inline).source
    assert not service.undo().dirty

    changed = service.move_view_field_across(form, "layout-left:invoice_date", 1)

    assert changed.valid
    assert "      - [due_date, invoice_date]" in service.document(form).source
    assert not service.undo().dirty

    with pytest.raises(StudioError, match="same layout group"):
        service.move_view_field_across(form, "layout-left:total", 1)
    with pytest.raises(StudioError, match="group boundary"):
        service.move_view_field(form, "layout-left:customer", 1)
    assert _source_state(INVOICING) == before


def test_studio_service_adds_and_removes_local_view_fields_atomically() -> None:
    before = _source_state(INVOICING)
    service = StudioService(INVOICING)
    browse = DesignerDocumentReference(kind="view", name="sales.Invoice.browse")
    inline = DesignerDocumentReference(
        kind="view",
        name="sales.InvoiceLine.inline_edit",
    )
    form = DesignerDocumentReference(kind="view", name="sales.Invoice.edit")

    changed = service.add_view_field(browse, "id")

    assert changed.valid
    assert "total, id]" in service.document(browse).source
    browse_structure = service.view_structure(browse)
    assert "id" not in {field.name for field in browse_structure.available_fields}
    assert next(
        field for field in browse_structure.fields if field.key == "columns:id"
    ).can_remove
    removed = service.remove_view_field(browse, "columns:id")
    assert removed.valid
    assert not removed.dirty

    changed = service.add_view_field(
        inline,
        "id",
        near_field_key="layout-left:description",
    )

    assert changed.valid
    source = service.document(inline).source
    assert (
        "columns: [line_number, product, description, quantity, unit_price, total, id]"
        in source
    )
    assert "      - [description, id]" in source
    inline_structure = service.view_structure(inline)
    assert next(
        field for field in inline_structure.fields if field.key == "columns:id"
    ).can_remove
    changed = service.add_view_field(
        inline,
        "invoice",
        near_field_key="layout-left:description",
    )
    assert changed.valid
    assert "      - [invoice]" in service.document(inline).source
    removed = service.remove_view_field(inline, "columns:invoice")
    assert removed.valid
    removed = service.remove_view_field(inline, "columns:id")
    assert removed.valid
    assert not removed.dirty

    changed = service.add_view_field(
        form,
        "id",
        near_field_key="layout-right:status",
    )

    assert changed.valid
    # Appended to the last row of the group it was added beside.
    assert "      - [customer, currency, id]" in service.document(form).source
    form_structure = service.view_structure(form)
    added = next(field for field in form_structure.fields if field.name == "id")
    assert added.source_group == "Invoice"
    removed = service.remove_view_field(form, added.key)
    assert removed.valid
    assert not removed.dirty
    assert _source_state(INVOICING) == before


def test_studio_service_manages_local_groups_and_explicit_add_targets() -> None:
    before = _source_state(INVOICING)
    service = StudioService(INVOICING)
    form = DesignerDocumentReference(kind="view", name="sales.Invoice.edit")

    with pytest.raises(StudioError, match="already exists"):
        service.create_view_group(form, "invoice")
    with pytest.raises(StudioError, match="collection or layout boundary"):
        service.move_view_group(form, "layout-group:2", -1)
    with pytest.raises(StudioError, match="only an empty"):
        service.remove_view_group(form, "layout-group:0")

    created = service.create_view_group(form, "Audit")

    assert created.valid
    structure = service.view_structure(form)
    audit = next(group for group in structure.groups if group.label == "Audit")
    assert audit.field_count == 0
    assert audit.can_remove
    assert audit.can_move_up
    assert "  - group: Audit" in service.document(form).source

    added = service.add_view_field(
        form,
        "id",
        destination_group_key=audit.key,
    )

    assert added.valid
    structure = service.view_structure(form)
    audit = next(group for group in structure.groups if group.label == "Audit")
    assert audit.field_count == 1
    assert not audit.can_remove
    id_field = next(field for field in structure.fields if field.name == "id")
    assert id_field.source_group == "Audit"
    assert "      - [id]" in service.document(form).source

    renamed = service.rename_view_group(form, audit.key, "Internal audit")

    assert renamed.valid
    structure = service.view_structure(form)
    audit = next(group for group in structure.groups if group.label == "Internal audit")
    id_field = next(field for field in structure.fields if field.name == "id")
    removed_field = service.remove_view_field(form, id_field.key)
    assert removed_field.valid
    structure = service.view_structure(form)
    audit = next(group for group in structure.groups if group.label == "Internal audit")
    assert audit.can_remove

    moved = service.move_view_group(form, audit.key, -1)

    assert moved.valid
    structure = service.view_structure(form)
    assert [group.label for group in structure.groups][-2:] == [
        "Internal audit",
        "Cancellation",
    ]
    audit = next(group for group in structure.groups if group.label == "Internal audit")
    removed_group = service.remove_view_group(form, audit.key)
    assert removed_group.valid
    assert not removed_group.dirty
    assert _source_state(INVOICING) == before


def test_studio_preserves_crlf_during_structural_and_expert_edits(
    tmp_path: Path,
) -> None:
    project = shutil.copytree(INVOICING, tmp_path / "crlf-invoicing")
    for path in project.rglob("*.yaml"):
        content = path.read_bytes().replace(b"\r\n", b"\n")
        path.write_bytes(content.replace(b"\n", b"\r\n"))
    service = StudioService(project)
    browse = DesignerDocumentReference(kind="view", name="sales.Invoice.browse")
    form = DesignerDocumentReference(kind="view", name="sales.Invoice.edit")

    assert service.add_view_field(browse, "id").dirty
    assert not service.remove_view_field(browse, "columns:id").dirty

    created = service.create_view_group(form, "Temporary")
    temporary = next(
        group
        for group in service.view_structure(form).groups
        if group.label == "Temporary"
    )
    assert created.dirty
    assert not service.remove_view_group(form, temporary.key).dirty

    source = service.document(form).source.replace("\r\n", "\n")
    invalid = service.replace_document_source(
        form,
        source.replace("base: generated.edit", "base: missing.edit"),
    )
    assert not invalid.valid
    assert "\r\n" in service.document(form).source


def test_studio_service_manages_tabs_collections_and_action_bars_in_memory() -> None:
    before = _source_state(INVOICING)
    service = StudioService(INVOICING)
    form = DesignerDocumentReference(kind="view", name="sales.Invoice.edit")

    structure = service.view_structure(form)
    assert [(section.label, section.kind) for section in structure.sections] == [
        ("Invoice", "group"),
        ("Lines", "collection"),
        ("Totals", "group"),
        ("Posting", "group"),
        ("Cancellation", "group"),
    ]
    assert structure.record_actions == ("cancel", "save", "post", "void")
    lines = next(
        section for section in structure.sections if section.collection == "lines"
    )
    assert lines.actions == ("add", "apply", "remove")
    assert not structure.available_collections

    changed = service.set_view_section_tab(form, "layout-section:0", "Details")
    assert changed.valid
    changed = service.set_view_section_tab(form, "layout-section:1", "Details")
    assert changed.valid
    changed = service.set_view_action_order(form, "record", ("post", "save", "cancel"))
    assert changed.valid
    changed = service.set_view_action_order(
        form,
        "layout-section:1",
        ("remove", "add", "apply"),
    )
    assert changed.valid

    structure = service.view_structure(form)
    assert [section.tab for section in structure.sections[:2]] == [
        "Details",
        "Details",
    ]
    assert structure.record_actions == ("post", "save", "cancel")
    lines = next(
        section for section in structure.sections if section.collection == "lines"
    )
    assert lines.actions == ("remove", "add", "apply")

    changed = service.move_view_section(form, lines.key, 1)
    assert changed.valid
    structure = service.view_structure(form)
    assert [section.label for section in structure.sections] == [
        "Invoice",
        "Totals",
        "Lines",
        "Posting",
        "Cancellation",
    ]
    lines = next(
        section for section in structure.sections if section.collection == "lines"
    )
    changed = service.remove_view_collection(form, lines.key)
    assert changed.valid
    structure = service.view_structure(form)
    available = next(
        collection
        for collection in structure.available_collections
        if collection.name == "lines"
    )
    assert available.related is False
    assert available.views == ("sales.InvoiceLine.inline_edit",)
    changed = service.add_view_collection(
        form,
        "lines",
        "sales.InvoiceLine.inline_edit",
    )
    assert changed.valid
    # Rows the invoice owns: an inline editor, with its action bar.
    assert yaml.safe_load(service.document(form).source)["layout"][-1] == {
        "collection": "lines",
        "view": "sales.InvoiceLine.inline_edit",
        "actions": ["add", "apply", "remove"],
    }

    with pytest.raises(StudioError, match="duplicate"):
        service.set_view_action_order(form, "record", ("save", "save"))
    with pytest.raises(StudioError, match="unknown"):
        service.set_view_action_order(form, "record", ("dance",))

    while service.state.can_undo:
        service.undo()
    assert not service.state.dirty
    assert _source_state(INVOICING) == before


def test_studio_service_previews_roles_and_terminal_constraints_without_data() -> None:
    before = _source_state(INVOICING)
    service = StudioService(INVOICING)
    form = DesignerDocumentReference(kind="view", name="sales.Invoice.edit")

    clerk = service.preview_view(
        form,
        role="sales_clerk",
        width=100,
        height=30,
    )

    assert clerk.fit == "fits"
    # The view declares minimum_width; it declares no minimum_height, and Studio
    # no longer invents one -- nothing outside Studio reads surfaces.tui, and no
    # renderer refuses to draw at any height.
    assert clerk.minimum_width == 100
    assert clerk.minimum_height is None
    assert clerk.available_roles == (
        "administrator",
        "auditor",
        "invoice_poster",
        "sales_clerk",
        "summary_viewer",
    )
    access = {item.operation: item.allowed for item in clerk.access}
    assert access == {
        "list": True,
        "read": True,
        "create": True,
        "update": True,
        "delete": False,
    }
    fields = {field.name: field for field in clerk.fields}
    assert fields["customer"].status == "conditional"
    assert fields["posted_by"].status == "protected"
    assert fields["lines"].status == "conditional"
    actions = {(action.bar, action.name): action for action in clerk.actions}
    assert actions[("record", "save")].enabled
    assert actions[("record", "post")].enabled
    assert actions[("record", "post")].runtime_condition
    assert actions[("layout-section:1", "add")].enabled
    assert not clerk.writes_performed
    assert not clerk.application_database_accessed
    assert not clerk.application_code_executed

    auditor = service.preview_view(
        form,
        role="auditor",
        width=100,
        height=30,
    )
    auditor_fields = {field.name: field for field in auditor.fields}
    auditor_actions = {action.name: action for action in auditor.actions}
    assert auditor.fit == "fits"
    assert auditor_fields["posted_by"].status == "read_only"
    assert auditor_fields["lines"].status == "read_only"
    assert not auditor_actions["save"].enabled
    assert not auditor_actions["post"].enabled

    summary = service.preview_view(
        form,
        role="summary_viewer",
        width=80,
        height=24,
    )
    summary_fields = {field.name: field for field in summary.fields}
    assert summary.fit == "constrained"
    assert summary_fields["lines"].status == "protected"
    assert summary_fields["posted_by"].status == "protected"
    assert any("declared minimum of 100" in warning for warning in summary.warnings)
    assert not any("minimum" in warning.lower() and "height" in warning.lower()
                   for warning in summary.warnings)

    blocked = service.preview_view(form, role=None, width=100, height=30)
    assert blocked.fit == "blocked"
    assert any("cannot open" in warning for warning in blocked.warnings)
    customer_browse = DesignerDocumentReference(
        kind="view",
        name="crm.Customer.browse",
    )
    customer = service.preview_view(
        customer_browse,
        role="auditor",
        width=80,
        height=24,
    )
    assert customer.fit == "fits"
    # `active` declares no width, so the terminal auto-sizes it and there is no
    # honest total to compare against. Studio used to assume 14 and warn anyway.
    assert customer.content_width is None
    assert not any("horizontal scrolling" in warning for warning in customer.warnings)
    assert any("row policy" in warning for warning in customer.warnings)
    assert all(field.status == "read_only" for field in customer.fields)
    denied_customer = service.preview_view(
        customer_browse,
        role="summary_viewer",
        width=80,
        height=24,
    )
    assert denied_customer.fit == "blocked"
    with pytest.raises(StudioError, match="unknown Studio preview role"):
        service.preview_view(form, role="missing", width=100, height=30)
    assert not service.state.dirty
    assert _source_state(INVOICING) == before


def test_studio_group_change_uses_the_same_save_boundary(tmp_path: Path) -> None:
    project = shutil.copytree(INVOICING, tmp_path / "invoicing")
    view_file = project / "views" / "sales" / "invoice-edit.yaml"
    service = StudioService(project)
    form = DesignerDocumentReference(kind="view", name="sales.Invoice.edit")
    service.create_view_group(form, "Audit")

    review = service.prepare_save()
    assert review.preparation.ready
    assert review.preparation.approval_prompt is not None
    result = service.save(review, review.preparation.approval_prompt)

    assert not result.state.dirty
    assert "  - group: Audit" in view_file.read_text(encoding="utf-8")
    assert (project / result.receipt_path).is_file()


def test_studio_structural_view_change_uses_the_same_save_boundary(
    tmp_path: Path,
) -> None:
    project = shutil.copytree(INVOICING, tmp_path / "invoicing")
    view_file = project / "views" / "sales" / "invoice-browse.yaml"
    service = StudioService(project)
    browse = DesignerDocumentReference(kind="view", name="sales.Invoice.browse")
    service.move_view_field(browse, "columns:customer", -1)

    review = service.prepare_save()
    assert review.preparation.ready
    assert review.preparation.approval_prompt is not None
    result = service.save(review, review.preparation.approval_prompt)

    assert not result.state.dirty
    assert (
        "columns: [number, invoice_date, customer, due_date, status, total]"
        in view_file.read_text(encoding="utf-8")
    )
    assert (project / result.receipt_path).is_file()


def test_a_saved_source_does_not_keep_the_modification_time_it_replaced(
    tmp_path: Path,
) -> None:
    """A Designer save has to look like a change to everything downstream.

    The replacement inherited the target's stat so its permissions would
    survive, and `copystat` carries mtime along with the mode. Git compares
    size and mtime before it compares content, so a saved file whose length
    did not change looked untouched: `git status` reported a clean tree after
    a real edit. Found by reordering `[posted_at, posted_by, version]` to
    `[posted_at, version, posted_by]` through Studio -- same bytes, same
    length, same timestamp, and no sign anything had happened.
    """

    project = shutil.copytree(INVOICING, tmp_path / "invoicing")
    target = project / "models" / "sales" / "invoice.yaml"
    stale = 1_600_000_000  # 2020-09-13, comfortably before this checkout
    os.utime(target, (stale, stale))

    service = StudioService(project)
    service.set_property(
        DesignerDocumentReference(kind="entity", name="sales.Invoice"),
        ("label",),
        "Saved invoices",
    )
    review = service.prepare_save()
    service.save(review, review.preparation.approval_prompt)

    assert target.stat().st_mtime > stale, (
        "the saved file still carries the timestamp of the file it replaced"
    )


def test_studio_service_reviews_and_saves_through_the_approved_boundary(
    tmp_path: Path,
) -> None:
    project = shutil.copytree(INVOICING, tmp_path / "invoicing")
    invoice_file = project / "models" / "sales" / "invoice.yaml"
    original = invoice_file.read_text(encoding="utf-8")
    service = StudioService(project)
    invoice = DesignerDocumentReference(kind="entity", name="sales.Invoice")
    service.set_property(invoice, ("label",), "Saved invoices")

    review = service.prepare_save()

    assert review.writes_performed is False
    assert review.application_database_accessed is False
    assert review.preparation.ready
    assert review.preparation.base_state == "current"
    assert review.preparation.changed_files == ("models/sales/invoice.yaml",)
    assert review.preparation.approval_prompt is not None
    assert "+label: Saved invoices" in review.preparation.diff
    assert invoice_file.read_text(encoding="utf-8") == original

    with pytest.raises(StudioError, match="approval phrase does not match"):
        service.save(review, "SAVE something-else")
    assert invoice_file.read_text(encoding="utf-8") == original

    result = service.save(review, review.preparation.approval_prompt)

    assert result.writes_performed is True
    assert result.application_database_accessed is False
    assert result.changed_files == ("models/sales/invoice.yaml",)
    assert result.state.valid
    assert not result.state.dirty
    assert not result.state.can_undo
    assert not result.state.can_redo
    assert "label: Saved invoices" in invoice_file.read_text(encoding="utf-8")
    assert (project / result.receipt_path).is_file()
    assert service.state == result.state


def test_studio_save_review_detects_stale_sources_without_writing(
    tmp_path: Path,
) -> None:
    project = shutil.copytree(INVOICING, tmp_path / "invoicing")
    invoice_file = project / "models" / "sales" / "invoice.yaml"
    service = StudioService(project)
    invoice = DesignerDocumentReference(kind="entity", name="sales.Invoice")
    service.set_property(invoice, ("label",), "Candidate invoices")
    external = invoice_file.read_text(encoding="utf-8").replace(
        "label: Invoices",
        "label: Externally changed invoices",
    )
    invoice_file.write_text(external, encoding="utf-8")

    review = service.prepare_save()

    assert not review.preparation.ready
    assert review.preparation.base_state == "stale"
    assert review.preparation.blockers[0].code == "TIDEDSAVE003"
    assert review.writes_performed is False
    assert "Externally changed invoices" in invoice_file.read_text(encoding="utf-8")
    assert service.state.dirty


def test_studio_save_review_exposes_recovery_preview_guidance(
    tmp_path: Path,
) -> None:
    project = shutil.copytree(INVOICING, tmp_path / "invoicing")
    service = StudioService(project)
    invoice = DesignerDocumentReference(kind="entity", name="sales.Invoice")
    service.set_property(invoice, ("label",), "Candidate invoices")
    lock = project / ".tide-designer-save.lock"
    lock.write_text("legacy-approval-id\n", encoding="utf-8")

    review = service.prepare_save()

    assert not review.preparation.ready
    assert any(
        blocker.code == "TIDEDSAVE006" for blocker in review.preparation.blockers
    )
    assert review.recovery is not None
    assert review.recovery.recovery_required
    assert review.recovery_command is not None
    assert "tide designer recover" in review.recovery_command
    assert "--preview" in review.recovery_command
    assert lock.is_file()


def test_textual_studio_browses_properties_and_yaml_without_writes() -> None:
    before = _source_state(INVOICING)
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            tree = app.query_one("#studio-tree", Tree)
            assert tree.root.label.plain == "TIDE Invoicing"
            assert [node.label.plain for node in tree.root.children] == [
                "Application (1)",
                "Entities (4)",
                "Views (9)",
                    "Reports (2)",
                    "Source files (20)",
            ]
            entity_group = tree.root.children[1]
            invoice_node = next(
                node
                for node in entity_group.children
                if node.label.plain == "sales.Invoice"
            )
            expected_target = DesignerDocumentReference(
                kind="entity",
                name="sales.Invoice",
            )
            tree.select_node(invoice_node)
            for _attempt in range(50):
                await pilot.pause()
                if app.selected_target == expected_target:
                    break

            assert app.selected_target == expected_target
            rows = app.query_one("#property-table", DataTable)
            entity_key = _property_key(app, ("entity",))
            assert rows.get_row(entity_key) == [
                "entity",
                "sales.Invoice",
                "Locked",
            ]
            source = app.query_one("#source-preview", TextArea)
            assert "entity: sales.Invoice" in source.text
            assert "models/sales/invoice.yaml" in str(
                app.query_one("#source-title", Static).content
            )
            assert "no database connection" in str(
                app.query_one("#studio-status", Static).content
            )

    asyncio.run(exercise())
    assert _source_state(INVOICING) == before


def test_textual_studio_applies_reviews_and_undoes_in_memory_edit() -> None:
    before = _source_state(INVOICING)
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(130, 40)) as pilot:
            await pilot.pause()
            await _select_invoice(pilot, app)

            table = app.query_one("#property-table", DataTable)
            label_key = _property_key(app, ("label",))
            label_row = list(app._property_rows).index(label_key)
            table.move_cursor(row=label_row)
            await pilot.pause()

            editor = app.query_one("#property-value", Input)
            assert not editor.disabled
            assert editor.value == "Invoices"
            editor.value = "Sales invoices"
            await pilot.click("#apply-property")
            await pilot.pause()

            assert app.state.valid
            assert app.state.dirty
            assert not app.query_one("#undo-edit", Button).disabled
            assert "-label: Invoices" in app.query_one("#source-preview", TextArea).text
            assert (
                "+label: Sales invoices"
                in app.query_one("#source-preview", TextArea).text
            )
            assert "Unsaved in-memory changes" in str(
                app.query_one("#studio-status", Static).content
            )

            await pilot.click("#show-source")
            await pilot.pause()
            assert (
                "label: Sales invoices"
                in app.query_one("#source-preview", TextArea).text
            )

            await pilot.click("#undo-edit")
            await pilot.pause()
            assert not app.state.dirty
            await pilot.click("#show-source")
            await pilot.pause()
            assert "label: Invoices" in app.query_one("#source-preview", TextArea).text
            assert not app.query_one("#redo-edit", Button).disabled

    asyncio.run(exercise())
    assert _source_state(INVOICING) == before


def test_textual_studio_keeps_invalid_edit_visible_with_diagnostics() -> None:
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(130, 40)) as pilot:
            await pilot.pause()
            await _select_invoice(pilot, app)

            table = app.query_one("#property-table", DataTable)
            display_key = _property_key(app, ("display",))
            table.move_cursor(row=list(app._property_rows).index(display_key))
            await pilot.pause()
            app.query_one("#property-value", Input).value = "missing"
            await pilot.click("#apply-property")
            await pilot.pause()

            assert not app.state.valid
            assert app.state.can_undo
            assert "Invalid in-memory candidate" in str(
                app.query_one("#studio-status", Static).content
            )
            await pilot.click("#show-diagnostics")
            await pilot.pause()
            diagnostics = app.query_one("#source-preview", TextArea).text
            assert "TIDE215" in diagnostics
            assert "has no field 'missing'" in diagnostics

    asyncio.run(exercise())


def test_textual_studio_uses_schema_choice_and_boolean_controls() -> None:
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(130, 40)) as pilot:
            await pilot.pause()
            await _select_invoice(pilot, app)

            table = app.query_one("#property-table", DataTable)
            type_key = _property_key(app, ("fields", "id", "type"))
            table.move_cursor(row=list(app._property_rows).index(type_key))
            await pilot.pause()

            selector = app.query_one("#property-choice", Select)
            assert selector.display
            assert selector.value == "integer"
            assert app.selected_property is not None
            # Derived, for the reason the headless assertion above gives: a
            # tail written out here records how many types existed the day it
            # was written, and says nothing when a tenth arrives.
            assert app.selected_property.choices == get_args(FieldType)
            assert not app.query_one("#property-value", Input).display

            required_key = _property_key(
                app,
                ("fields", "invoice_date", "required"),
            )
            table.move_cursor(row=list(app._property_rows).index(required_key))
            await pilot.pause()
            assert selector.value == "true"
            selector.value = "false"
            await pilot.click("#apply-property")
            await pilot.pause()

            assert app.state.dirty
            await pilot.click("#show-source")
            await pilot.pause()
            assert (
                "    required: false" in app.query_one("#source-preview", TextArea).text
            )

    asyncio.run(exercise())


def test_textual_studio_colors_yaml_and_searches_current_preview() -> None:
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(130, 40)) as pilot:
            await pilot.pause()
            await _select_invoice(pilot, app)

            preview = app.query_one("#source-preview", TextArea)
            assert preview.language == "yaml"

            await pilot.press("ctrl+f")
            await pilot.pause()
            search = app.query_one("#source-search", Horizontal)
            assert search.display
            query = app.query_one("#source-search-query", Input)
            query.value = "readonly"
            await pilot.pause()

            assert len(app._search_matches) == 9
            assert preview.selected_text.casefold() == "readonly"
            assert "1 / 9" in str(
                app.query_one("#source-search-status", Static).content
            )

            await pilot.press("enter")
            await pilot.pause()
            assert "2 / 9" in str(
                app.query_one("#source-search-status", Static).content
            )
            await pilot.click("#search-previous")
            await pilot.pause()
            assert "1 / 9" in str(
                app.query_one("#source-search-status", Static).content
            )

            await pilot.click("#search-close")
            await pilot.pause()
            assert not search.display

    asyncio.run(exercise())


def test_textual_studio_expert_yaml_apply_cancel_and_undo_are_in_memory() -> None:
    before = _source_state(INVOICING)
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(130, 40)) as pilot:
            await pilot.pause()
            await _select_invoice(pilot, app)

            preview = app.query_one("#source-preview", TextArea)
            original = preview.text
            await pilot.click("#edit-source")
            await pilot.pause()

            assert app._source_editing
            assert not preview.read_only
            assert app.query_one("#studio-tree", Tree).disabled
            assert app.query_one("#apply-source", Button).display
            preview.load_text(
                original.replace("label: Invoices", "label: Expert invoices")
            )
            await pilot.press("ctrl+s")
            await pilot.pause()

            assert not app._source_editing
            assert preview.read_only
            assert app.state.valid
            assert app.state.dirty
            assert "+label: Expert invoices" in preview.text

            await pilot.click("#show-source")
            await pilot.pause()
            assert "label: Expert invoices" in preview.text

            await pilot.click("#undo-edit")
            await pilot.pause()
            assert not app.state.dirty
            await pilot.click("#show-source")
            await pilot.click("#edit-source")
            await pilot.pause()
            preview.load_text("entity: [\n")
            await pilot.click("#apply-source")
            await pilot.pause()
            assert app._source_editing
            assert not app.state.dirty

            await pilot.press("escape")
            await pilot.pause()
            assert not app._source_editing
            assert preview.read_only
            assert "entity: sales.Invoice" in preview.text

    asyncio.run(exercise())
    assert _source_state(INVOICING) == before


def test_textual_studio_keeps_invalid_view_structure_explained_and_safe() -> None:
    before = _source_state(INVOICING)
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.Invoice.edit")

            source = app.query_one("#source-preview", TextArea)
            original = source.text
            await pilot.click("#edit-source")
            await pilot.pause()
            source.load_text(
                original.replace("base: generated.edit", "base: missing.edit")
            )
            await pilot.click("#apply-source")
            await pilot.pause()

            assert not app.state.valid
            assert app.view_structure is None
            assert app.query_one("#view-structure", Horizontal).display
            explanation = str(
                app.query_one("#view-structure-preview", Static).content
            )
            assert "unknown base view 'missing.edit'" in explanation
            assert app.query_one("#preview-view", Button).disabled
            assert app.query_one("#manage-view-layout", Button).disabled

            await pilot.press("ctrl+z")
            await pilot.pause()
            assert app.state.valid
            assert app.view_structure is not None
            assert not app.query_one("#preview-view", Button).disabled

    asyncio.run(exercise())
    assert _source_state(INVOICING) == before


def test_textual_studio_reviews_and_explicitly_saves_a_candidate(
    tmp_path: Path,
) -> None:
    project = shutil.copytree(INVOICING, tmp_path / "invoicing")
    invoice_file = project / "models" / "sales" / "invoice.yaml"
    app = StudioApp(StudioService(project))

    def receipts() -> tuple[Path, ...]:
        return tuple((project / ".tide" / "designer").glob("*.json"))

    existing = set(receipts())

    async def exercise() -> None:
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause()
            await _select_invoice(pilot, app)

            table = app.query_one("#property-table", DataTable)
            label_key = _property_key(app, ("label",))
            table.move_cursor(row=list(app._property_rows).index(label_key))
            await pilot.pause()
            app.query_one("#property-value", Input).value = "Studio saved invoices"
            await pilot.click("#apply-property")
            await _wait_until(
                pilot,
                lambda: not app.query_one("#save-candidate", Button).disabled,
            )

            assert not app.query_one("#save-candidate", Button).disabled
            await pilot.press("ctrl+s")
            await _wait_until(
                pilot,
                lambda: isinstance(app.screen, StudioSaveScreen)
                and len(app.screen.query("#studio-save-diff")) == 1,
            )

            assert isinstance(app.screen, StudioSaveScreen)
            screen = app.screen
            diff = screen.query_one("#studio-save-diff", TextArea)
            assert "+label: Studio saved invoices" in diff.text
            approval = screen.query_one("#studio-save-approval", Input)
            expected = screen.review.preparation.approval_prompt
            assert expected is not None
            approval.value = expected
            await _wait_until(
                pilot,
                lambda: not screen.query_one("#confirm-save", Button).disabled,
            )
            assert not screen.query_one("#confirm-save", Button).disabled
            await pilot.click("#confirm-save")
            await _wait_until(
                pilot,
                lambda: not isinstance(app.screen, StudioSaveScreen),
            )

            assert not isinstance(app.screen, StudioSaveScreen)
            assert app.state.valid
            assert not app.state.dirty
            assert app.query_one("#save-candidate", Button).disabled
            assert "label: Studio saved invoices" in invoice_file.read_text(
                encoding="utf-8"
            )
            # What this save wrote, not what the directory holds. The project
            # is copied from the checked-in application, so anyone who has run
            # Studio against it locally brings their own receipts along.
            assert len(set(receipts()) - existing) == 1

    asyncio.run(exercise())


def test_textual_studio_moves_and_previews_resolved_view_fields_without_writes() -> (
    None
):
    before = _source_state(INVOICING)
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.InvoiceLine.inline_edit")

            panel = app.query_one("#view-structure", Horizontal)
            assert panel.display
            assert app.view_structure is not None
            assert "Line editor · left column" in str(
                app.query_one("#view-structure-preview", Static).content
            )
            table = app.query_one("#view-field-table", DataTable)
            description_key = _view_field_key(app, "layout-left:description")
            table.move_cursor(row=list(app._view_field_rows).index(description_key))
            await _wait_until(
                pilot,
                lambda: not app.query_one(
                    "#move-view-field-up", Button
                ).disabled,
            )

            assert app.selected_view_field is not None
            assert app.selected_view_field.name == "description"
            assert not app.query_one("#move-view-field-up", Button).disabled
            await pilot.click("#move-view-field-up")
            await pilot.pause()

            assert app.state.valid
            assert app.state.dirty
            assert app.view_structure is not None
            fields = {field.key: field for field in app.view_structure.fields}
            left = next(
                track
                for track in app.view_structure.tracks
                if track.key == "layout-left"
            )
            assert tuple(fields[key].name for key in left.fields) == (
                "line_number",
                "description",
                "product",
            )
            assert (
                "+      - [description, quantity]"
                in app.query_one("#source-preview", TextArea).text
            )

            await pilot.click("#undo-edit")
            await pilot.pause()
            assert not app.state.dirty

    asyncio.run(exercise())
    assert _source_state(INVOICING) == before


def test_textual_studio_swaps_adds_and_removes_view_fields_in_memory() -> None:
    before = _source_state(INVOICING)
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(150, 48)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.InvoiceLine.inline_edit")

            table = app.query_one("#view-field-table", DataTable)
            product_key = _view_field_key(app, "layout-left:product")
            table.move_cursor(row=list(app._view_field_rows).index(product_key))
            await _wait_until(
                pilot,
                lambda: not app.query_one(
                    "#move-view-field-right", Button
                ).disabled,
            )
            assert not app.query_one("#move-view-field-right", Button).disabled
            await pilot.click("#move-view-field-right")
            await pilot.pause()

            assert app.state.valid
            assert app.selected_view_field is not None
            assert app.selected_view_field.key == "layout-right:product"
            assert (
                "      - [quantity, product]"
                in app.query_one("#source-preview", TextArea).text
            )

            selector = app.query_one("#view-field-add-choice", Select)
            selector.value = "id"
            add_button = app.query_one("#add-view-field", Button)
            for _attempt in range(50):
                await pilot.pause()
                if not add_button.disabled:
                    break
            assert not add_button.disabled
            await pilot.click("#add-view-field")
            await pilot.pause()

            assert app.state.valid
            assert app.selected_view_field is not None
            assert app.selected_view_field.key == "columns:id"
            assert not app.query_one("#remove-view-field", Button).disabled
            assert (
                "      - [description, id]"
                in app.query_one("#source-preview", TextArea).text
            )

            await pilot.click("#remove-view-field")
            await pilot.pause()
            assert app.state.valid
            await pilot.click("#show-source")
            await pilot.pause()
            assert (
                "columns: [line_number, product, description, quantity, unit_price, total]"
                in app.query_one("#source-preview", TextArea).text
            )

            # `press_button`, not `pilot.click`: a button ignores a click while
            # its press animation is still running, so repeated clicks on one
            # button need the wait. See `textual_support.press_button`.
            await press_button(pilot, "#undo-edit")
            await press_button(pilot, "#undo-edit")
            await press_button(pilot, "#undo-edit")
            await pilot.pause()
            assert not app.state.dirty

    asyncio.run(exercise())
    assert _source_state(INVOICING) == before


def test_textual_studio_targets_and_manages_view_groups_in_memory() -> None:
    before = _source_state(INVOICING)
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(150, 52)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.Invoice.edit")

            assert app.view_structure is not None
            totals = next(
                group for group in app.view_structure.groups if group.label == "Totals"
            )
            add_selector = app.query_one("#view-field-add-choice", Select)
            group_selector = app.query_one("#view-field-group-choice", Select)
            add_selector.value = "id"
            group_selector.value = totals.key
            await _wait_until(
                pilot,
                lambda: not app.query_one("#add-view-field", Button).disabled,
            )
            assert not app.query_one("#add-view-field", Button).disabled

            await pilot.click("#add-view-field")
            await pilot.pause()

            assert app.state.valid
            assert app.selected_view_field is not None
            assert app.selected_view_field.name == "id"
            assert app.selected_view_field.source_group == "Totals"
            assert (
                "      - [total, id]" in app.query_one("#source-preview", TextArea).text
            )

            await pilot.click("#undo-edit")
            await pilot.pause()
            assert not app.state.dirty

            await pilot.click("#manage-view-groups")
            await _wait_until(
                pilot,
                lambda: isinstance(app.screen, StudioGroupsScreen)
                and len(app.screen.query("#studio-group-name")) == 1,
            )
            assert isinstance(app.screen, StudioGroupsScreen)
            groups_screen = app.screen
            groups_screen.query_one("#studio-group-name", Input).value = "Audit"
            await _wait_until(
                pilot,
                lambda: not groups_screen.query_one(
                    "#studio-group-create", Button
                ).disabled,
            )
            assert not groups_screen.query_one("#studio-group-create", Button).disabled
            await pilot.click("#studio-group-create")
            await _wait_until(
                pilot,
                lambda: not isinstance(app.screen, StudioGroupsScreen),
            )

            assert not isinstance(app.screen, StudioGroupsScreen)
            assert app.state.valid
            assert app.view_structure is not None
            audit = next(
                group for group in app.view_structure.groups if group.label == "Audit"
            )
            assert audit.can_remove

            await pilot.click("#manage-view-groups")
            await _wait_until(
                pilot,
                lambda: isinstance(app.screen, StudioGroupsScreen)
                and len(app.screen.query("#studio-group-select")) == 1,
            )
            groups_screen = app.screen
            assert isinstance(groups_screen, StudioGroupsScreen)
            groups_screen.query_one("#studio-group-select", Select).value = audit.key
            await pilot.pause()
            groups_screen.query_one("#studio-group-name", Input).value = "Review"
            await pilot.pause()
            await pilot.click("#studio-group-rename")
            await pilot.pause()

            assert app.view_structure is not None
            review = next(
                group for group in app.view_structure.groups if group.label == "Review"
            )
            await pilot.click("#manage-view-groups")
            await _wait_until(
                pilot,
                lambda: isinstance(app.screen, StudioGroupsScreen)
                and len(app.screen.query("#studio-group-select")) == 1,
            )
            groups_screen = app.screen
            assert isinstance(groups_screen, StudioGroupsScreen)
            groups_screen.query_one("#studio-group-select", Select).value = review.key
            await _wait_until(
                pilot,
                lambda: not groups_screen.query_one(
                    "#studio-group-up", Button
                ).disabled,
            )
            assert not groups_screen.query_one("#studio-group-up", Button).disabled
            await pilot.click("#studio-group-up")
            await pilot.pause()

            assert app.view_structure is not None
            review = next(
                group for group in app.view_structure.groups if group.label == "Review"
            )
            await pilot.click("#manage-view-groups")
            await _wait_until(
                pilot,
                lambda: isinstance(app.screen, StudioGroupsScreen)
                and len(app.screen.query("#studio-group-select")) == 1,
            )
            groups_screen = app.screen
            assert isinstance(groups_screen, StudioGroupsScreen)
            groups_screen.query_one("#studio-group-select", Select).value = review.key
            await _wait_until(
                pilot,
                lambda: not groups_screen.query_one(
                    "#studio-group-remove", Button
                ).disabled,
            )
            assert not groups_screen.query_one("#studio-group-remove", Button).disabled
            await pilot.click("#studio-group-remove")
            await _wait_until(
                pilot,
                lambda: not isinstance(app.screen, StudioGroupsScreen),
            )

            assert not isinstance(app.screen, StudioGroupsScreen)
            assert app.state.valid
            assert not app.state.dirty

    asyncio.run(exercise())
    assert _source_state(INVOICING) == before


def test_textual_studio_manages_tabs_and_action_order_in_memory() -> None:
    before = _source_state(INVOICING)
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(150, 52)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.Invoice.edit")

            assert not app.query_one("#manage-view-layout", Button).disabled
            await pilot.click("#manage-view-layout")
            await _wait_until(
                pilot,
                lambda: isinstance(app.screen, StudioLayoutScreen)
                and len(app.screen.query("#studio-layout-section")) == 1,
            )
            assert isinstance(app.screen, StudioLayoutScreen)
            layout = app.screen
            layout.query_one(
                "#studio-layout-section", Select
            ).value = "layout-section:2"
            await pilot.pause()
            layout.query_one("#studio-layout-tab", Input).value = "Summary"
            await _wait_until(
                pilot,
                lambda: not layout.query_one(
                    "#studio-layout-apply-tab", Button
                ).disabled,
            )
            assert not layout.query_one("#studio-layout-apply-tab", Button).disabled
            await pilot.click("#studio-layout-apply-tab")
            await pilot.pause()

            assert app.state.valid
            assert "    tab: Summary" in app.query_one("#source-preview", TextArea).text

            await pilot.click("#manage-view-layout")
            await _wait_until(
                pilot,
                lambda: isinstance(app.screen, StudioLayoutScreen)
                and len(app.screen.query("#studio-layout-action-bar")) == 1,
            )
            layout = app.screen
            assert isinstance(layout, StudioLayoutScreen)
            assert layout.query_one("#studio-layout-action-bar", Select).value == (
                "record"
            )
            assert (
                layout.query_one("#studio-layout-current-action", Select).value
                == "cancel"
            )
            assert not layout.query_one("#studio-layout-action-down", Button).disabled
            await pilot.click("#studio-layout-action-down")
            await pilot.pause()

            assert app.view_structure is not None
            assert app.view_structure.record_actions == ("save", "cancel", "post", "void")
            action_diff = app.query_one("#source-preview", TextArea).text
            assert "+  - save" in action_diff
            assert "+  - cancel" in action_diff
            assert "+  - post" in action_diff

            await press_button(pilot, "#undo-edit")
            await press_button(pilot, "#undo-edit")
            await pilot.pause()
            assert not app.state.dirty

    asyncio.run(exercise())
    assert _source_state(INVOICING) == before


def test_textual_studio_adds_a_related_list_through_the_layout_dialog(
    tmp_path: Path,
) -> None:
    """The dialog offers the customer's invoices as a list and writes one.

    The view picker holds the invoice browse, not an inline editor, and the
    section added carries no action bar -- the shape the compiler requires.
    """

    project = rewritten_project(
        tmp_path,
        (
            (
                "views/crm/customer-edit.yaml",
                "  - collection: invoices\n    view: sales.Invoice.browse\n",
                "",
            ),
        ),
    )
    app = StudioApp(StudioService(project))

    async def exercise() -> None:
        async with app.run_test(size=(150, 52)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "crm.Customer.edit")
            await press_button(pilot, "#manage-view-layout")
            await _wait_until(
                pilot,
                lambda: isinstance(app.screen, StudioLayoutScreen)
                and len(app.screen.query("#studio-layout-collection-view")) == 1,
            )
            layout = app.screen
            assert isinstance(layout, StudioLayoutScreen)
            layout.query_one("#studio-layout-collection", Select).value = "invoices"
            view = layout.query_one("#studio-layout-collection-view", Select)
            await _wait_until(
                pilot,
                lambda: view.value == "sales.Invoice.browse"
                and not layout.query_one(
                    "#studio-layout-add-collection", Button
                ).disabled,
            )
            await press_button(pilot, "#studio-layout-add-collection")
            await _wait_until(
                pilot, lambda: not isinstance(app.screen, StudioLayoutScreen)
            )

            assert app.state.valid
            diff = app.query_one("#source-preview", TextArea).text
            assert "+  - collection: invoices" in diff
            assert "+    view: sales.Invoice.browse" in diff
            assert "+    actions" not in diff

    asyncio.run(exercise())


def test_textual_studio_previews_selected_role_and_terminal_size() -> None:
    before = _source_state(INVOICING)
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(150, 52)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.Invoice.edit")

            assert not app.query_one("#preview-view", Button).disabled
            await pilot.click("#preview-view")
            await _wait_until(
                pilot,
                lambda: isinstance(app.screen, StudioPreviewScreen)
                and len(app.screen.query("#studio-preview-canvas")) == 1,
            )

            assert isinstance(app.screen, StudioPreviewScreen)
            preview = app.screen
            # The picker opens on the application's first role. This test is
            # about what a preview says, so it names the role it asks about
            # rather than depending on which one sorts first.
            preview.query_one("#studio-preview-role", Select).value = "auditor"
            await pilot.pause()
            assert preview.preview.role == "auditor"
            assert preview.preview.fit == "fits"
            canvas = preview.query_one("#studio-preview-canvas", TextArea)
            assert "sales.Invoice.edit · auditor · fits" in canvas.text
            assert "update:no" in canvas.text
            assert "post:off?" in canvas.text
            assert len(canvas.text.splitlines()[0]) == 100

            preview.query_one("#studio-preview-role", Select).value = "summary_viewer"
            preview.query_one("#studio-preview-size", Select).value = "80x24"
            await pilot.pause()

            assert preview.preview.role == "summary_viewer"
            assert preview.preview.fit == "constrained"
            assert "declared minimum of 100" in canvas.text
            assert "[P] Collection · Lines / Lines" in canvas.text
            assert len(canvas.text.splitlines()[0]) == 80

            preview.query_one("#studio-preview-role", Select).value = "sales_clerk"
            preview.query_one("#studio-preview-size", Select).value = "140x40"
            await pilot.pause()

            assert preview.preview.fit == "fits"
            assert "post:on?" in canvas.text
            assert len(canvas.text.splitlines()[0]) == 140
            await pilot.click("#studio-preview-close")
            await _wait_until(
                pilot,
                lambda: not isinstance(app.screen, StudioPreviewScreen),
            )
            assert not isinstance(app.screen, StudioPreviewScreen)
            assert not app.state.dirty

    asyncio.run(exercise())
    assert _source_state(INVOICING) == before


def test_textual_studio_keeps_lower_tools_reachable_on_compact_terminal() -> None:
    before = _source_state(INVOICING)
    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.Invoice.edit")

            details = app.query_one("#studio-details")
            source = app.query_one("#source-preview", TextArea)
            assert details.show_vertical_scrollbar
            assert details.max_scroll_y > 0
            assert source.region.height == 10

            details.scroll_end(animate=False)
            await pilot.pause()
            preview_button = app.query_one("#preview-view", Button)
            assert 0 <= preview_button.region.y < app.size.height
            assert 0 < source.region.bottom <= app.size.height

            await pilot.click("#preview-view")
            await _wait_until(
                pilot,
                lambda: isinstance(app.screen, StudioPreviewScreen)
                and len(app.screen.query("#studio-preview-canvas")) == 1,
            )
            assert isinstance(app.screen, StudioPreviewScreen)
            await pilot.press("escape")
            await _wait_until(
                pilot,
                lambda: not isinstance(app.screen, StudioPreviewScreen),
            )
            assert not isinstance(app.screen, StudioPreviewScreen)
            assert not app.state.dirty

    asyncio.run(exercise())
    assert _source_state(INVOICING) == before


def test_tide_studio_command_launches_the_visual_adapter(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    class StubApp:
        def __init__(self, service: StudioService) -> None:
            captured["workspace"] = service.workspace

        def run(self) -> None:
            captured["ran"] = True

    monkeypatch.setattr("tide.tui.StudioApp", StubApp)

    result = main(["studio", str(INVOICING)])

    assert result == 0
    assert captured["workspace"].application == "TIDE Invoicing"
    assert captured["ran"] is True


def _source_state(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in root.rglob("*")
        if path.is_file() and path.suffix.lower() in {".yaml", ".yml", ".py"}
    }


async def _select_invoice(pilot: Pilot[object], app: StudioApp) -> None:
    tree = app.query_one("#studio-tree", Tree)
    entity_group = tree.root.children[1]
    invoice_node = next(
        node for node in entity_group.children if node.label.plain == "sales.Invoice"
    )
    tree.select_node(invoice_node)
    expected_target = DesignerDocumentReference(kind="entity", name="sales.Invoice")
    await _wait_until(
        pilot,
        lambda: app.selected_target == expected_target
        and "models/sales/invoice.yaml"
        in str(app.query_one("#source-title", Static).content),
    )


async def _select_view(
    pilot: Pilot[object],
    app: StudioApp,
    name: str,
) -> None:
    tree = app.query_one("#studio-tree", Tree)
    view_group = tree.root.children[2]
    view_node = next(node for node in view_group.children if node.label.plain == name)
    tree.select_node(view_node)
    expected_target = DesignerDocumentReference(kind="view", name=name)
    panel = app.query_one("#view-structure", Horizontal)
    await _wait_until(
        pilot,
        lambda: app.selected_target == expected_target
        and app.view_structure is not None
        and panel.display,
    )


async def _wait_until(
    pilot: Pilot[object],
    condition: Callable[[], bool],
) -> None:
    await wait_until(pilot, condition, description="the expected Studio state")


def _property_key(app: StudioApp, path: tuple[str | int, ...]) -> str:
    return next(key for key, item in app._property_rows.items() if item.path == path)


def _view_field_key(app: StudioApp, field_key: str) -> str:
    return next(
        key for key, item in app._view_field_rows.items() if item.key == field_key
    )


def test_the_studio_preview_shows_the_sections_a_renderer_shows() -> None:
    """`sales.Invoice.edit` sets `compact_groups`, so every renderer merges its
    three scalar groups into one two-column header.

    Studio previewed the three groups as authored -- which is the source
    document, not the screen. A preview that shows a layout no renderer
    produces is worse than no preview, because it is believed.
    """

    from tide import compile_project
    from tide.presentation import form_layout_sections

    service = StudioService(INVOICING)
    preview = service.preview_view(
        DesignerDocumentReference(kind="view", name="sales.Invoice.edit"),
        role="sales_clerk",
        width=100,
        height=30,
    )

    model = compile_project(INVOICING)
    view = model.views["sales.Invoice.edit"]
    expected = [
        (section.kind, section.label)
        for section in form_layout_sections(view, model.entity(view.entity))
    ]

    assert [(section.kind, section.label) for section in preview.sections] == expected


def test_the_studio_preview_measures_content_only_when_every_width_is_declared() -> None:
    """`catalog.Product.lookup` declares a width for all three columns.

    That total is real, so the warning is too. `crm.Customer.browse` leaves one
    column to the terminal, and Studio no longer fills the gap with a guess.
    """

    service = StudioService(INVOICING)
    lookup = service.preview_view(
        DesignerDocumentReference(kind="view", name="catalog.Product.lookup"),
        role="sales_clerk",
        width=50,
        height=24,
    )

    assert lookup.content_width == 12 + 36 + 14 + 2 * 3 + 4
    assert any("horizontal scrolling" in warning for warning in lookup.warnings)


def test_a_row_highlight_after_teardown_does_not_crash_the_studio() -> None:
    """A queued message must survive the DOM it was queued against.

    `#view-field-group-choice` is composed statically and only ever hidden, so
    `NoMatches` on it can mean one thing: the query ran while the composed tree
    was not in the DOM. Moving the cursor posts `RowHighlighted`, and the
    handler that answers it queries widgets that teardown has already removed.

    Reproducing the timing that caught this on CI is not something a test can
    promise; reproducing the *state* is, and the state is what the handler has
    to tolerate.
    """

    app = StudioApp(StudioService(INVOICING))
    captured: dict[str, Any] = {}

    async def exercise() -> None:
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.InvoiceLine.inline_edit")
            table = app.query_one("#view-field-table", DataTable)
            key = _view_field_key(app, "layout-left:description")
            table.move_cursor(row=list(app._view_field_rows).index(key))
            await pilot.pause()
            captured["view_field_table"] = table
            captured["property_table"] = app.query_one("#property-table", DataTable)

    asyncio.run(exercise())

    for table in (captured["view_field_table"], captured["property_table"]):
        app.on_data_table_row_highlighted(
            DataTable.RowHighlighted(
                table,
                cursor_row=0,
                row_key=table.coordinate_to_cell_key((0, 0)).row_key,
            )
        )


def test_textual_studio_quits_but_not_over_an_open_yaml_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`q` is the only way out, and it is an async action.

    `App.action_quit` is a coroutine. Studio overrode it with a plain method,
    which worked because Textual awaits whatever an action returns -- but
    nothing here ever pressed `q`, so neither the override nor the guard that
    protects an in-progress YAML edit had any coverage at all.
    """

    app = StudioApp(StudioService(INVOICING))
    notifications: list[str] = []
    monkeypatch.setattr(
        app,
        "notify",
        lambda message, **_options: notifications.append(str(message)),
    )

    async def exercise() -> None:
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            app.action_edit_source()
            await pilot.pause()
            assert app._source_editing

            # Called rather than pressed: while the YAML edit is open the
            # TextArea has focus and types the `q` instead of triggering the
            # binding, so a keypress here would prove nothing about the guard.
            await app.action_quit()
            await pilot.pause()
            # `exit()` does not stop the app within one pause, so `is_running`
            # alone would pass with the guard deleted. What proves the guard
            # ran is that it said so, and that the edit is still open.
            assert notifications == [
                "Apply or cancel the expert YAML edit before closing Studio"
            ]
            assert app._source_editing
            assert app.is_running

            app.action_cancel_source_edit()
            await pilot.pause()
            assert not app._source_editing

            # Pressed, so the binding is covered too.
            await pilot.press("q")
            await wait_until(pilot, lambda: not app.is_running, description="Studio to close")
            assert not app.is_running

    asyncio.run(exercise())


# 80x24, 100x30 and 140x40 are the sizes this repository certifies. Every
# Studio test above runs at 120x36 or wider, which is why none of them saw
# what the two below assert.
CERTIFIED_TERMINAL_SIZES = ((80, 24), (100, 30), (140, 40))


@pytest.mark.parametrize(("columns", "rows"), CERTIFIED_TERMINAL_SIZES)
def test_the_view_field_table_fits_the_terminals_studio_is_certified_for(
    columns: int,
    rows: int,
) -> None:
    """The panel that reorders a view's fields has to show which field it is.

    It declared 79 columns of content against the 10 the layout gave it at
    100x30 -- a fixed 48-wide side panel beside a `1fr` table in a 63-wide
    details pane -- so all four rows of `catalog.Product.browse` rendered as
    the same truncated `Table c`. `Track` alone took 22 of those columns while
    repeating identically down each contiguous run, and was itself truncated:
    `Line editor · right column / Line details` is 41 characters.

    The data was right and the layout was not, which is the failure a pilot
    test at 140x44 cannot see.
    """

    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(columns, rows)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.InvoiceLine.inline_edit")
            table = app.query_one("#view-field-table", DataTable)

            labels = [str(column.label) for column in table.columns.values()]
            assert "Field" in labels, "the field name is the one column that must survive"
            assert table.virtual_size.width <= table.scrollable_content_region.width, (
                f"{labels} needs {table.virtual_size.width} columns and has "
                f"{table.scrollable_content_region.width}"
            )
            if columns >= 100:
                # Fitting is not the same as being worth reading. Side by side
                # at 100x30 the table fits two columns and stacked it fits
                # four, and both satisfy the assertion above -- so state the
                # floor, or the stacking this depends on can be removed with
                # every test still green.
                assert "Type" in labels, (
                    "reordering a field you cannot see the type of is guesswork"
                )
            if columns >= 140:
                assert "Origin" in labels, (
                    "provenance is the reason to read this table at all; the widest "
                    "certified terminal has room for it"
                )

    asyncio.run(exercise())


def test_the_view_field_table_refits_after_a_measurement_taken_before_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A width read before the panel is laid out must not become the answer.

    `_sync_view_field_columns` is scheduled with `call_after_refresh`, and a
    refresh is not a layout: the table can be displayed and still measure zero.
    `view_field_columns(0)` returns the one column that always survives, which
    the sync then compared against a table already holding exactly that and
    returned early -- so the width it never re-read stayed wrong for the life
    of the selection, and the person got a single `Field` column on a terminal
    with room for five.

    Seen as a flake first: the real test above failed about one run in five,
    at whichever size lost the race that time. Deterministic here because the
    first measurement is forced to zero rather than waited for.
    """

    app = StudioApp(StudioService(INVOICING))
    unlaid = {"remaining": 2}
    measure = StudioApp._view_field_table_width

    def before_layout(self: StudioApp) -> int:
        if unlaid["remaining"] > 0:
            unlaid["remaining"] -= 1
            return 0
        return measure(self)

    monkeypatch.setattr(StudioApp, "_view_field_table_width", before_layout)

    async def exercise() -> None:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.InvoiceLine.inline_edit")
            table = app.query_one("#view-field-table", DataTable)
            await _wait_until(
                pilot,
                lambda: len(table.columns) > 1,
            )

            labels = [str(column.label) for column in table.columns.values()]
            assert unlaid["remaining"] == 0, "the zero measurement was never taken"
            assert labels[:3] == ["Field", "#", "Type"], labels

    asyncio.run(exercise())


def test_the_view_field_table_refits_when_the_terminal_is_resized() -> None:
    """Narrowing the terminal must narrow the table's declared columns.

    The fit was scheduled from `App.on_resize` with `call_after_refresh`, and
    a refresh is not a layout: the callback measured the table at the width it
    had *before* the resize, found the columns it wanted already in place and
    returned. Zero was already treated as "not yet"; a stale positive width
    was taken for an answer, so shrinking a terminal left the table declaring
    four columns needing 47 cells inside 35 -- the same over-declared table
    the certified-size test exists to prevent, arrived at by resizing rather
    than by starting there.
    """

    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(150, 52)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.Invoice.edit")
            table = app.query_one("#view-field-table", DataTable)
            wide = [str(column.label) for column in table.columns.values()]
            assert "Origin" in wide, wide

            await pilot.resize_terminal(80, 24)
            await _wait_until(
                pilot,
                lambda: [str(column.label) for column in table.columns.values()] != wide,
            )

            labels = [str(column.label) for column in table.columns.values()]
            assert table.virtual_size.width <= table.scrollable_content_region.width, (
                f"{labels} needs {table.virtual_size.width} columns and has "
                f"{table.scrollable_content_region.width}"
            )
            assert "Field" in labels, "the field name is the one column that must survive"

    asyncio.run(exercise())


def test_a_late_column_fit_does_not_move_where_a_new_field_will_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-fitting the columns must not silently retarget the Add button.

    `_sync_view_field_columns` is scheduled with `call_after_refresh` and
    reschedules itself while the table measures zero, so the fit can land
    several refreshes after the panel is on screen. When it lands it
    repopulates the table, which re-highlights the field that was already
    highlighted -- and `_select_view_field` answered that by writing the
    highlighted field's own group into `#view-field-group-choice`, discarding
    the group the person had chosen to add into. The Add button stays enabled
    either way, so nothing shows the choice was taken back: the field simply
    arrives in a group nobody asked for.

    Seen as CI first. `test_textual_studio_targets_and_manages_view_groups...`
    failed on windows-latest with `assert 'Invoice' == 'Totals'` while passing
    everywhere else -- the loaded runner was one refresh slower than the test.
    Deterministic here because the fit is driven rather than waited for.
    """

    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(150, 52)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.Invoice.edit")

            assert app.view_structure is not None
            totals = next(
                group for group in app.view_structure.groups if group.label == "Totals"
            )
            table = app.query_one("#view-field-table", DataTable)
            group_selector = app.query_one("#view-field-group-choice", Select)
            app.query_one("#view-field-add-choice", Select).value = "id"
            group_selector.value = totals.key
            await _wait_until(
                pilot,
                lambda: not app.query_one("#add-view-field", Button).disabled,
            )

            # The terminal narrowed: the fit now wants fewer columns than the
            # table holds, which is the one condition that repopulates it.
            wide = [str(column.label) for column in table.columns.values()]
            monkeypatch.setattr(StudioApp, "_view_field_table_width", lambda self: 40)
            app._sync_view_field_columns()
            await pilot.pause()
            assert [
                str(column.label) for column in table.columns.values()
            ] != wide, "the re-fit did not repopulate, so nothing was proved"

            assert group_selector.value == totals.key, (
                "re-fitting the columns took back the chosen group"
            )
            await pilot.click("#add-view-field")
            await pilot.pause()
            assert app.selected_view_field is not None
            assert app.selected_view_field.name == "id"
            assert app.selected_view_field.source_group == "Totals"

    asyncio.run(exercise())


def test_highlighting_another_group_is_how_a_person_aims_the_add_button() -> None:
    """Moving the highlight retargets Add; a rebuild re-asserting it must not.

    The two halves of one rule, and only the first half was ever observed.
    Gating the retarget on the highlight having moved -- which is what stops a
    late column fit from taking a chosen group back -- would otherwise have
    been free to gate it away entirely with all 47 studio tests still green.
    """

    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(150, 52)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.Invoice.edit")

            assert app.view_structure is not None
            invoice = next(
                group for group in app.view_structure.groups if group.label == "Invoice"
            )
            totals = next(
                group for group in app.view_structure.groups if group.label == "Totals"
            )
            group_selector = app.query_one("#view-field-group-choice", Select)
            assert group_selector.value == invoice.key, (
                "a view opens aimed at the group of the field it highlights"
            )

            row = next(
                index
                for index, field in enumerate(app.view_structure.fields)
                if field.source_group == "Totals"
            )
            app.query_one("#view-field-table", DataTable).move_cursor(row=row)
            await _wait_until(pilot, lambda: group_selector.value == totals.key)
            assert group_selector.value == totals.key, (
                "highlighting a field in another group is a choice and must follow"
            )

    asyncio.run(exercise())


@pytest.mark.parametrize(("columns", "rows"), CERTIFIED_TERMINAL_SIZES)
def test_the_studio_toolbar_stays_on_screen_when_a_view_is_selected(
    columns: int,
    rows: int,
) -> None:
    """Diagnostics, Edit YAML and Save candidate exist only on this toolbar.

    Selecting a view reveals a 22-row structure panel inside a details pane
    that scrolls, which put the toolbar at y=40 -- below the fold of a 30-row
    terminal *and* of a 40-row one, because the pane's virtual height is a
    fixed 51 rows that does not depend on the terminal's. Scrolling reached
    it, and "scrollable compact layouts" is the documented answer for content;
    a toolbar is not content. `Diagnostics` and `Edit YAML` have no key
    binding, so the only route to them was discovering that a pane scrolls.
    """

    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(columns, rows)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.Invoice.edit")
            toolbar = app.query_one("#studio-toolbar", Horizontal)

            assert toolbar.region.width > 0
            assert toolbar.region.y + toolbar.region.height <= rows, (
                f"toolbar at y={toolbar.region.y} height={toolbar.region.height} "
                f"in a {rows}-row terminal"
            )

    asyncio.run(exercise())


def test_the_view_structure_title_names_the_track_of_the_selected_field() -> None:
    """`Track` leaves the row and becomes the heading beside the table.

    Move up, Move down and the two swaps all act within a track, so the track
    of the *selected* field is what a person needs while pressing them --
    which a per-row cell repeated down a contiguous run states four times and
    a heading states once. The heading it replaces was the constant string
    "Resolved TUI structure", which told nobody anything.
    """

    app = StudioApp(StudioService(INVOICING))

    async def exercise() -> None:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await _select_view(pilot, app, "sales.InvoiceLine.inline_edit")
            title = app.query_one("#view-structure-title", Static)
            table = app.query_one("#view-field-table", DataTable)

            table.move_cursor(row=list(app._view_field_rows).index(
                _view_field_key(app, "columns:quantity")
            ))
            await pilot.pause()
            assert "Table columns" in str(title.content)

            table.move_cursor(row=list(app._view_field_rows).index(
                _view_field_key(app, "layout-left:product")
            ))
            await pilot.pause()
            assert "Line editor · left column" in str(title.content)
            assert "Line details" in str(title.content)

    asyncio.run(exercise())


def test_view_field_columns_drop_the_least_useful_first() -> None:
    """Which columns fit is arithmetic, so it is tested as arithmetic.

    Driving a pilot at four widths to discover the same thing costs four
    Textual apps and tells you less: this says what the priority order *is*.
    """

    from tide.tui.studio.app import view_field_columns

    assert [column.label for column in view_field_columns(200)] == [
        "Field",
        "#",
        "Type",
        "Origin",
        "Label",
    ]
    assert [column.label for column in view_field_columns(34)] == ["Field", "#", "Type"]
    assert [column.label for column in view_field_columns(20)] == ["Field"]
    # Narrower than one column still yields one: a table with no columns shows
    # no rows, and "too narrow" is better expressed by truncation than by a
    # panel that silently empties.
    assert [column.label for column in view_field_columns(1)] == ["Field"]
