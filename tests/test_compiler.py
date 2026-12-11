from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import shutil

import pytest

from tide import CompilationFailed, compile_project
from tide.compiler.source import load_yaml_document
from tide.presentation import application_navigation

ROOT = Path(__file__).parents[1]
INVOICING = ROOT / "applications" / "invoicing"


def test_invoicing_fixture_compiles_to_immutable_model() -> None:
    model = compile_project(INVOICING)

    assert model.schema_version == "0.1"
    assert model.database == {"mode": "managed"}
    assert set(model.entities) == {
        "catalog.Product",
        "crm.Customer",
        "sales.Invoice",
        "sales.InvoiceLine",
    }
    assert len(model.views) == 9
    assert [
        (group.label, [(item.view, item.label) for item in group.items])
        for group in model.navigation
    ] == [
        ("Sales", [("sales.Invoice.browse", "Invoices")]),
        (
            "Master Data",
            [
                ("crm.Customer.browse", "Customers"),
                ("catalog.Product.browse", "Products"),
            ],
        ),
    ]
    assert set(model.presets) == {"master_detail", "standard_browse", "standard_form"}
    assert model.formats["money"]["decimal_places"] == 2
    assert "sales.invoice.post" in model.permissions
    assert "sales.invoice.write" not in model.roles["auditor"]
    assert model.entity("sales.Invoice").metadata["permissions"]["audit"] == (
        "sales.invoice.audit"
    )
    assert model.entity("crm.Customer").metadata["permissions"]["audit"] == (
        "crm.customer.audit"
    )
    assert model.entity("sales.Invoice").field("invoice_date").metadata["audit"] == (
        "values"
    )
    assert model.entity("sales.Invoice").field("version").metadata["audit"] == "none"
    assert model.entity("sales.Invoice").field("total").dependencies == ("lines.total",)
    assert model.entity("sales.Invoice").field("version").metadata["concurrency_token"]
    assert model.entity("sales.Invoice").field("status").metadata["write"] == "action_only"
    assert (
        model.entity("sales.Invoice").field("invoice_date").metadata["default_factory"]
        == "today"
    )
    product_reference = model.entity("sales.InvoiceLine").field("product")
    assert product_reference.metadata["lookup_view"] == "catalog.Product.lookup"
    assert product_reference.metadata["on_select"]["assign"]["unit_price"] == {
        "from": "unit_price",
        "overwrite": "always",
    }
    assert model.entity("sales.InvoiceLine").field("quantity").metadata[
        "edit_mask"
    ] == "0.000"
    assert model.entity("catalog.Product").field("code").metadata["edit_mask"] == {
        "regex": "[A-Z][A-Z0-9-]{0,29}"
    }
    assert model.reports["sales.invoice"]["bands"]["record_header"][0]["field"] == (
        "number"
    )
    assert model.reports["sales.summary"]["kind"] == "summary"
    assert model.reports["sales.summary"]["aggregates"][1] == {
        "name": "sales_total",
        "function": "sum",
        "field": "total",
        "label": "Sales total",
        "format": "money",
    }
    assert model.diagnostics == ()
    resolved = model.views["sales.Invoice.edit"]
    assert resolved.data["settings"]["label_width"] == 18
    assert resolved.origins["settings.label_width"].layer == "application defaults"
    assert resolved.origins["settings.show_action_bar"].layer == "preset:standard_form"
    assert resolved.origins["surfaces.tui.minimum_width"].layer == "view overlay"
    assert resolved.data["fields"]["customer"] == {
        "editor": "lookup",
        "lookup_view": "crm.Customer.lookup",
        "allow_create": True,
        "create_view": "crm.Customer.edit",
    }
    assert resolved.data["actions"] == ("cancel", "save", "post", "void")
    assert resolved.data["layout"][1]["actions"] == (
        "add",
        "apply",
        "remove",
    )
    lookup = model.views["catalog.Product.lookup"]
    assert lookup.kind == "lookup"
    assert lookup.data["columns"] == ("code", "name", "unit_price")
    inline = model.views["sales.InvoiceLine.inline_edit"]
    assert inline.data["fields"]["product"]["editor"] == "lookup"
    assert inline.data["fields"]["product"]["allow_create"] is True
    assert inline.data["fields"]["product"]["create_view"] == (
        "catalog.Product.edit"
    )
    assert inline.data["layout"][0]["rows"] == (
        ("line_number", "unit_price"),
        ("product", "quantity"),
        ("description",),
    )

    with pytest.raises(TypeError):
        model.entities["other.Entity"] = model.entity("sales.Invoice")  # type: ignore[index]
    with pytest.raises(TypeError):
        model.views["sales.Invoice.edit"]["fields"] = {}  # type: ignore[index]


def test_application_navigation_filters_capabilities_without_losing_groups() -> None:
    model = compile_project(INVOICING)

    navigation = application_navigation(
        model,
        ("sales.Invoice.browse", "catalog.Product.browse"),
    )

    assert [
        (group.label, tuple(item.view for item in group.items))
        for group in navigation
    ] == [
        ("Sales", ("sales.Invoice.browse",)),
        ("Master Data", ("catalog.Product.browse",)),
    ]
    assert model.as_dict()["navigation"][0]["items"][0] == {
        "view": "sales.Invoice.browse",
        "label": "Invoices",
    }

    deep_link_navigation = application_navigation(
        replace(model, navigation=(model.navigation[0],)),
        ("sales.Invoice.browse", "catalog.Product.browse"),
        include_views=("catalog.Product.browse",),
    )
    assert deep_link_navigation[-1].label == "Other"
    assert deep_link_navigation[-1].items[0].view == "catalog.Product.browse"

    generated_navigation = application_navigation(
        replace(model, navigation=()),
        ("crm.Customer.browse",),
    )
    assert generated_navigation[0].label == "Application"
    assert generated_navigation[0].items[0].view == "crm.Customer.browse"


def test_navigation_metadata_is_compiler_validated(tmp_path: Path) -> None:
    project = tmp_path / "invalid-navigation"
    shutil.copytree(INVOICING, project)
    defaults = project / "presentation" / "defaults.yaml"
    defaults.write_text(
        "\n".join(
            [
                "navigation:",
                "  - label: ' '",
                "    items:",
                "      - view: sales.Invoice.edit",
                "      - view: missing.Entity.browse",
                "  - label: Master Data",
                "    items:",
                "      - view: crm.Customer.browse",
                "      - view: crm.Customer.browse",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    navigation_diagnostics = [
        diagnostic
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "TIDE249"
    ]
    messages = {diagnostic.message for diagnostic in navigation_diagnostics}
    assert "navigation view 'sales.Invoice.edit' must be a browse view" in messages
    assert "unknown navigation view 'missing.Entity.browse'" in messages
    assert "navigation view 'crm.Customer.browse' is listed more than once" in messages
    assert any("group labels must be non-empty" in message for message in messages)
    assert all(diagnostic.path[0] == "navigation" for diagnostic in navigation_diagnostics)


def test_strict_yaml_does_not_coerce_legacy_boolean_words(tmp_path: Path) -> None:
    source = tmp_path / "strict.yaml"
    source.write_text("value: on\nboolean: true\n", encoding="utf-8")

    document = load_yaml_document(source)

    assert document.data == {"value": "on", "boolean": True}


@pytest.mark.parametrize(
    ("fixture", "code"),
    [
        ("duplicate-key", "TIDE005"),
        ("unknown-property", "TIDE102"),
        ("unknown-field-type", "TIDE103"),
        ("permissionless-action", "TIDE226"),
        ("legacy-mapping", "TIDE228"),
        ("unknown-reference", "TIDE205"),
        ("unsafe-expression", "TIDE302"),
        ("computed-cycle", "TIDE214"),
        ("type-mismatch", "TIDE307"),
        ("missing-handler", "TIDE223"),
    ],
)
def test_invalid_fixtures_produce_stable_diagnostics(fixture: str, code: str) -> None:
    with pytest.raises(CompilationFailed) as caught:
        compile_project(ROOT / "tests" / "fixtures" / "invalid" / fixture)

    diagnostic_codes = {diagnostic.code for diagnostic in caught.value.diagnostics}
    assert code in diagnostic_codes
    assert all(diagnostic.location.line >= 1 for diagnostic in caught.value.diagnostics)


def test_explicitly_unrestricted_action_compiles_without_a_warning() -> None:
    model = compile_project(ROOT / "tests" / "fixtures" / "warning" / "permissionless-action")

    action = model.entity("demo.Thing").actions["touch"]
    assert action["unrestricted"] is True
    assert model.diagnostics == ()


def test_row_policy_may_name_the_current_principal() -> None:
    """`$principal` is part of the policy vocabulary, not an unknown field."""

    project = ROOT / "tests" / "fixtures" / "valid" / "principal-policy"

    model = compile_project(project)

    assert model.diagnostics == ()
    assert [policy["criteria"] for policy in model.row_policies] == [
        "owner == $principal"
    ]


def test_row_policy_rejects_a_parameter_the_runtime_does_not_bind(tmp_path) -> None:
    """Only the declared bindings are accepted; a typo must not reach runtime."""

    project = tmp_path / "unknown-parameter"
    shutil.copytree(ROOT / "tests" / "fixtures" / "valid" / "principal-policy", project)
    policies = project / "security" / "policies.yaml"
    policies.write_text(
        policies.read_text(encoding="utf-8").replace("$principal", "$prinicpal"),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    assert any(
        diagnostic.code == "TIDE304" for diagnostic in caught.value.diagnostics
    )


def test_legacy_database_mapping_is_explicit_and_normalized() -> None:
    project = ROOT / "tests" / "fixtures" / "valid" / "legacy-database"

    model = compile_project(project)

    assert model.database == {"mode": "legacy"}
    customer = model.entity("legacy.Customer")
    assert customer.metadata["storage"] == {
        "table": "CUSTOMER_MASTER",
        "schema": "erp",
    }
    assert customer.field("id").metadata["column"] == "CUSTOMER_NO"
    assert customer.field("name").metadata["column"] == "DISPLAY_NAME"
    assert customer.field("account_manager").metadata["storage"] == "OWNER_EMPLOYEE_NO"
    assert customer.field("account_manager").target_entity == "legacy.Employee"


def test_legacy_database_requires_explicit_physical_field_mappings() -> None:
    project = ROOT / "tests" / "fixtures" / "invalid" / "legacy-mapping"

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    diagnostics = {diagnostic.code: diagnostic for diagnostic in caught.value.diagnostics}
    assert "TIDE228" in diagnostics
    assert "TIDE229" in diagnostics
    assert diagnostics["TIDE229"].path == ("fields", "id", "column")


def test_action_permission_and_unrestricted_access_are_mutually_exclusive(
    tmp_path: Path,
) -> None:
    project = tmp_path / "conflicting-action-access"
    models = project / "models"
    models.mkdir(parents=True)
    (project / "tide.yaml").write_text(
        '\n'.join(
            [
                'schema_version: "0.1"',
                'application: {name: Conflicting Action Access, version: 0.1.0}',
                'model: {paths: [models]}',
            ]
        ),
        encoding="utf-8",
    )
    (project / "handlers.py").write_text(
        "def touch(record, context, payload):\n    return record\n",
        encoding="utf-8",
    )
    (models / "entity.yaml").write_text(
        '\n'.join(
            [
                'entity: demo.Thing',
                'fields: {id: {type: integer, primary_key: true}}',
                'actions:',
                '  touch:',
                '    label: Touch',
                '    permission: demo.thing.touch',
                '    unrestricted: true',
                '    execute: handlers.touch',
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    assert "TIDE227" in {diagnostic.code for diagnostic in caught.value.diagnostics}


def test_today_default_factory_is_typed_and_exclusive(tmp_path: Path) -> None:
    project = tmp_path / "invalid-default-factory"
    models = project / "models"
    models.mkdir(parents=True)
    (project / "tide.yaml").write_text(
        '\n'.join(
            [
                'schema_version: "0.1"',
                'application: {name: Invalid Defaults, version: 0.1.0}',
                'model: {paths: [models]}',
            ]
        ),
        encoding="utf-8",
    )
    (models / "entity.yaml").write_text(
        '\n'.join(
            [
                'entity: demo.Thing',
                'fields:',
                '  id: {type: integer, primary_key: true}',
                '  name: {type: string, default_factory: today}',
                '  occurred_on:',
                '    type: date',
                '    default: "2026-07-15"',
                '    default_factory: today',
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    codes = {diagnostic.code for diagnostic in caught.value.diagnostics}
    assert {"TIDE217", "TIDE218"} <= codes


def test_lookup_editor_and_selection_assignments_are_validated(tmp_path: Path) -> None:
    project = tmp_path / "invalid-lookup"
    models = project / "models"
    views = project / "views"
    models.mkdir(parents=True)
    views.mkdir()
    (project / "tide.yaml").write_text(
        '\n'.join(
            [
                'schema_version: "0.1"',
                'application: {name: Invalid Lookup, version: 0.1.0}',
                'model: {paths: [models]}',
                'views: {paths: [views]}',
            ]
        ),
        encoding="utf-8",
    )
    (models / "product.yaml").write_text(
        '\n'.join(
            [
                'entity: demo.Product',
                'fields:',
                '  id: {type: integer, primary_key: true}',
                '  name: {type: string}',
                '  unit_price: {type: decimal}',
            ]
        ),
        encoding="utf-8",
    )
    (models / "line.yaml").write_text(
        '\n'.join(
            [
                'entity: demo.Line',
                'fields:',
                '  id: {type: integer, primary_key: true}',
                '  quantity: {type: decimal}',
                '  unit_price: {type: decimal}',
                '  product:',
                '    type: reference',
                '    target: demo.Product',
                '    lookup_view: demo.Product.browse',
                '    on_select:',
                '      assign:',
                '        unit_price: {from: name}',
            ]
        ),
        encoding="utf-8",
    )
    (views / "product.yaml").write_text(
        '\n'.join(
            [
                'view: demo.Product.browse',
                'entity: demo.Product',
                'kind: browse',
                'columns: [name]',
            ]
        ),
        encoding="utf-8",
    )
    (views / "line.yaml").write_text(
        '\n'.join(
            [
                'view: demo.Line.inline_edit',
                'entity: demo.Line',
                'kind: inline_edit',
                'columns: [product, quantity, unit_price]',
                'layout:',
                '  - rows:',
                '      - [product, product, unit_price]',
                'fields:',
                '  product: {editor: grid, allow_create: true}',
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    codes = {diagnostic.code for diagnostic in caught.value.diagnostics}
    assert {"TIDE219", "TIDE238", "TIDE239", "TIDE241", "TIDE242"} <= codes
    layout_messages = {
        diagnostic.message
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "TIDE241"
    }
    assert {
        "inline editor rows support at most two fields",
        "inline editor layout repeats fields: product",
        "inline editor layout omits editable fields: quantity",
    } <= layout_messages


def test_edit_masks_are_compiler_validated(tmp_path: Path) -> None:
    project = tmp_path / "invalid-masks"
    models = project / "models"
    models.mkdir(parents=True)
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Invalid Masks, version: 0.1.0}",
                "model: {paths: [models]}",
            ]
        ),
        encoding="utf-8",
    )
    (models / "thing.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Thing",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                '  amount: {type: decimal, precision: 6, scale: 2, edit_mask: "0.000"}',
                '  count: {type: integer, edit_mask: "0.00"}',
                '  name: {type: string, edit_mask: {regex: "["}}',
                '  occurred_on: {type: date, edit_mask: "0.00"}',
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    mask_messages = {
        diagnostic.message
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "TIDE243"
    }
    assert any("scale is 2" in message for message in mask_messages)
    assert "integer edit masks cannot contain fractional digits" in mask_messages
    assert any("invalid edit-mask regular expression" in message for message in mask_messages)
    assert any("typed edit masks" in message for message in mask_messages)


def test_view_tabs_collections_and_action_bars_are_compiler_validated(
    tmp_path: Path,
) -> None:
    project = tmp_path / "invalid-view-presentation"
    models = project / "models"
    views = project / "views"
    models.mkdir(parents=True)
    views.mkdir()
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Invalid Presentation, version: 0.1.0}",
                "model: {paths: [models]}",
                "views: {paths: [views]}",
            ]
        ),
        encoding="utf-8",
    )
    (models / "root.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Root",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                # Owned: these are the rules for rows the record holds. An
                # associated collection's section is test_related_sections.
                "  lines: {type: collection, target: demo.Line, inverse: root, "
                "cascade: [create, update]}",
            ]
        ),
        encoding="utf-8",
    )
    (models / "line.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Line",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  root: {type: reference, target: demo.Root}",
            ]
        ),
        encoding="utf-8",
    )
    (views / "root.yaml").write_text(
        "\n".join(
            [
                "view: demo.Root.edit",
                "entity: demo.Root",
                "kind: form",
                "actions: [save, save, dance]",
                "layout:",
                '  - {group: Root, tab: "", rows: [[id]]}',
                "  - collection: lines",
                "    view: demo.Line.browse",
                "    actions: [add, add, dance]",
            ]
        ),
        encoding="utf-8",
    )
    (views / "line.yaml").write_text(
        "\n".join(
            [
                "view: demo.Line.browse",
                "entity: demo.Line",
                "kind: browse",
                "columns: [id]",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    messages = {
        diagnostic.message
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "TIDE244"
    }
    assert any("layout tab must be" in message for message in messages)
    assert "view action bar repeats actions: save" in messages
    assert "view action bar contains unknown actions: dance" in messages
    assert "collection action bar repeats actions: add" in messages
    assert "collection action bar contains unknown actions: dance" in messages
    assert any("must be an inline_edit view" in message for message in messages)


def test_browse_summaries_compile_onto_the_resolved_view(tmp_path: Path) -> None:
    project = tmp_path / "summarized"
    models = project / "models"
    views = project / "views"
    models.mkdir(parents=True)
    views.mkdir()
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Summarized, version: 0.1.0}",
                "model: {paths: [models]}",
                "views: {paths: [views]}",
            ]
        ),
        encoding="utf-8",
    )
    (models / "item.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Item",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  name: {type: string}",
                "  price: {type: decimal, precision: 10, scale: 2}",
                "  quantity: {type: integer}",
                "  stocked_on: {type: date}",
            ]
        ),
        encoding="utf-8",
    )
    (views / "browse.yaml").write_text(
        "\n".join(
            [
                "view: demo.Item.browse",
                "entity: demo.Item",
                "kind: browse",
                "columns: [name, price, quantity, stocked_on]",
                "summaries:",
                "  name: count",
                "  price: sum",
                "  quantity: avg",
                "  stocked_on: max",
            ]
        ),
        encoding="utf-8",
    )

    model = compile_project(project)

    view = model.views["demo.Item.browse"]
    assert view.data["summaries"] == {
        "name": "count",
        "price": "sum",
        "quantity": "avg",
        "stocked_on": "max",
    }
    assert view.origins["summaries.price"].layer == "view overlay"


def test_browse_summaries_are_compiler_validated(tmp_path: Path) -> None:
    project = tmp_path / "invalid-summaries"
    models = project / "models"
    views = project / "views"
    models.mkdir(parents=True)
    views.mkdir()
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Invalid Summaries, version: 0.1.0}",
                "model: {paths: [models]}",
                "views: {paths: [views]}",
            ]
        ),
        encoding="utf-8",
    )
    (models / "root.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Root",
                "fields:",
                "  id: {type: integer, primary_key: true}",
            ]
        ),
        encoding="utf-8",
    )
    (models / "thing.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Thing",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  name: {type: string}",
                "  price: {type: decimal, precision: 10, scale: 2}",
                "  happened_on: {type: date}",
                "  flag: {type: boolean}",
                "  root: {type: reference, target: demo.Root}",
                "  derived: {type: decimal, computed: {expression: price}}",
                "  shout: {type: string, computed: {expression: \"name + '!'\"}}",
            ]
        ),
        encoding="utf-8",
    )
    (views / "no-columns.yaml").write_text(
        "\n".join(
            [
                "view: demo.Thing.no_columns",
                "entity: demo.Thing",
                "kind: browse",
                "summaries: {price: sum}",
            ]
        ),
        encoding="utf-8",
    )
    (views / "not-shown.yaml").write_text(
        "\n".join(
            [
                "view: demo.Thing.not_shown",
                "entity: demo.Thing",
                "kind: browse",
                "columns: [name]",
                "summaries: {price: sum}",
            ]
        ),
        encoding="utf-8",
    )
    (views / "form.yaml").write_text(
        "\n".join(
            [
                "view: demo.Thing.edit",
                "entity: demo.Thing",
                "kind: form",
                "layout:",
                "  - {group: Thing, rows: [[name]]}",
                "summaries: {name: count}",
            ]
        ),
        encoding="utf-8",
    )
    (views / "wrong-types.yaml").write_text(
        "\n".join(
            [
                "view: demo.Thing.wrong_types",
                "entity: demo.Thing",
                "kind: browse",
                "columns: [name, happened_on, flag, root, derived, shout]",
                "summaries:",
                "  name: sum",
                "  happened_on: avg",
                "  flag: min",
                "  root: max",
                "  derived: count",
                "  shout: count",
            ]
        ),
        encoding="utf-8",
    )
    (views / "unknown-field.yaml").write_text(
        "\n".join(
            [
                "view: demo.Thing.unknown_field",
                "entity: demo.Thing",
                "kind: browse",
                "columns: [name]",
                "summaries: {ghost: count}",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    placement = {
        diagnostic.message
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "TIDE283"
    }
    assert "summaries require columns in the same view" in placement
    assert "summary column 'price' is not among the view's columns" in placement
    assert "summaries are a browse-view declaration" in placement
    legality = {
        diagnostic.message
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "TIDE284"
    }
    assert "sum requires a numeric column; 'name' is string" in legality
    assert "avg requires a numeric column; 'happened_on' is date" in legality
    assert "min requires an orderable column; 'flag' is boolean" in legality
    assert "max requires an orderable column; 'root' is reference" in legality
    # A calculation a query can compute is summarized like a column; one
    # it cannot is refused, saying why.
    assert not any("derived" in message for message in legality)
    assert any(
        message.startswith(
            "column 'shout' is calculated as \"name + '!'\", which a "
            "query cannot compute"
        )
        for message in legality
    ), legality
    assert any(
        diagnostic.code == "TIDE215" and "ghost" in diagnostic.message
        for diagnostic in caught.value.diagnostics
    )


def test_browse_edit_mode_resolves_with_provenance(tmp_path: Path) -> None:
    project = tmp_path / "edit-modes"
    models = project / "models"
    views = project / "views"
    models.mkdir(parents=True)
    views.mkdir()
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Edit Modes, version: 0.1.0}",
                "model: {paths: [models]}",
                "views: {paths: [views]}",
            ]
        ),
        encoding="utf-8",
    )
    (models / "item.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Item",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  name: {type: string}",
            ]
        ),
        encoding="utf-8",
    )
    (views / "browse.yaml").write_text(
        "\n".join(
            [
                "view: demo.Item.browse",
                "entity: demo.Item",
                "kind: browse",
                "columns: [name]",
            ]
        ),
        encoding="utf-8",
    )
    (views / "quick.yaml").write_text(
        "\n".join(
            [
                "view: demo.Item.quick",
                "entity: demo.Item",
                "kind: browse",
                "columns: [name]",
                "settings: {edit: inline}",
            ]
        ),
        encoding="utf-8",
    )

    model = compile_project(project)

    plain = model.views["demo.Item.browse"]
    assert plain.data["settings"]["edit"] == "form"
    assert plain.origins["settings.edit"].layer == "framework defaults"
    quick = model.views["demo.Item.quick"]
    assert quick.data["settings"]["edit"] == "inline"
    assert quick.origins["settings.edit"].layer == "view overlay"


def test_browse_edit_mode_is_a_closed_set_wherever_it_is_declared(
    tmp_path: Path,
) -> None:
    project = tmp_path / "invalid-edit-modes"
    models = project / "models"
    views = project / "views"
    presentation = project / "presentation"
    models.mkdir(parents=True)
    views.mkdir()
    presentation.mkdir()
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Invalid Edit Modes, version: 0.1.0}",
                "model: {paths: [models]}",
                "views: {paths: [views]}",
                "presentation:",
                "  defaults: presentation/defaults.yaml",
                "  presets: [presentation/presets.yaml]",
            ]
        ),
        encoding="utf-8",
    )
    (presentation / "defaults.yaml").write_text(
        "\n".join(
            [
                "browse:",
                "  edit: banana",
            ]
        ),
        encoding="utf-8",
    )
    (presentation / "presets.yaml").write_text(
        "\n".join(
            [
                "presets:",
                "  quick_browse:",
                "    kind: browse",
                "    settings: {edit: cell}",
            ]
        ),
        encoding="utf-8",
    )
    (models / "item.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Item",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  name: {type: string}",
                "presentation:",
                "  browse: {edit: grid}",
            ]
        ),
        encoding="utf-8",
    )
    (views / "browse.yaml").write_text(
        "\n".join(
            [
                "view: demo.Item.browse",
                "entity: demo.Item",
                "kind: browse",
                "columns: [name]",
                "settings: {edit: rows}",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    offenders = [
        diagnostic.message
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "TIDE285"
    ]
    # All four places a browse setting can be declared answer with the
    # same refusal: application defaults, a preset, an entity's
    # presentation block, and the view itself.
    assert sorted(offenders) == sorted(
        [
            "unknown browse edit mode 'banana'; expected 'form' or 'inline'",
            "unknown browse edit mode 'cell'; expected 'form' or 'inline'",
            "unknown browse edit mode 'grid'; expected 'form' or 'inline'",
            "unknown browse edit mode 'rows'; expected 'form' or 'inline'",
        ]
    )


def test_summary_functions_come_from_the_closed_set(tmp_path: Path) -> None:
    project = tmp_path / "unknown-summary-function"
    models = project / "models"
    views = project / "views"
    models.mkdir(parents=True)
    views.mkdir()
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Unknown Function, version: 0.1.0}",
                "model: {paths: [models]}",
                "views: {paths: [views]}",
            ]
        ),
        encoding="utf-8",
    )
    (models / "item.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Item",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  price: {type: decimal, precision: 10, scale: 2}",
            ]
        ),
        encoding="utf-8",
    )
    (views / "browse.yaml").write_text(
        "\n".join(
            [
                "view: demo.Item.browse",
                "entity: demo.Item",
                "kind: browse",
                "columns: [price]",
                "summaries: {price: total}",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    assert any(
        diagnostic.code == "TIDE103" and diagnostic.path == ("summaries", "price")
        for diagnostic in caught.value.diagnostics
    )


def test_summary_function_legality_covers_the_closed_set() -> None:
    from typing import get_args

    from tide.model.source import (
        SUMMARIZABLE_FIELD_TYPES,
        SUMMARY_FUNCTIONS,
        FieldType,
    )

    assert set(SUMMARIZABLE_FIELD_TYPES) == set(SUMMARY_FUNCTIONS)
    field_types = set(get_args(FieldType))
    for allowed in SUMMARIZABLE_FIELD_TYPES.values():
        assert allowed <= field_types
    assert "collection" not in SUMMARIZABLE_FIELD_TYPES["count"]


def test_record_report_contract_is_compiler_validated(tmp_path: Path) -> None:
    project = tmp_path / "invalid-report"
    (project / "models").mkdir(parents=True)
    (project / "reports").mkdir()
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Invalid Report, version: 0.1.0}",
                "model: {paths: [models]}",
                "reports: {paths: [reports]}",
            ]
        ),
        encoding="utf-8",
    )
    (project / "models" / "root.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Root",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  name: {type: string}",
                "  lines: {type: collection, target: demo.Line, inverse: root}",
            ]
        ),
        encoding="utf-8",
    )
    (project / "models" / "line.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Line",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  root: {type: reference, target: demo.Root, storage: root_id, inverse: lines}",
            ]
        ),
        encoding="utf-8",
    )
    (project / "reports" / "broken.yaml").write_text(
        "\n".join(
            [
                "report: demo.broken",
                "title: Broken",
                "entity: demo.Root",
                "parameters:",
                "  identity: {type: integer, required: false}",
                'query: {criteria: "name == $identity"}',
                "bands:",
                "  record_header:",
                "    - {field: missing, format: missing_format}",
                "    - {field: lines}",
                "  detail: {source: name, columns: [missing]}",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    codes = {diagnostic.code for diagnostic in caught.value.diagnostics}
    assert {"TIDE252", "TIDE253", "TIDE254", "TIDE255", "TIDE256"} <= codes


def test_summary_report_contract_is_compiler_validated(tmp_path: Path) -> None:
    project = tmp_path / "invalid-summary"
    (project / "models").mkdir(parents=True)
    (project / "reports").mkdir()
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Invalid Summary, version: 0.1.0}",
                "model: {paths: [models]}",
                "reports: {paths: [reports]}",
            ]
        ),
        encoding="utf-8",
    )
    (project / "models" / "item.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Item",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  name: {type: string}",
                "  amount: {type: decimal, precision: 12, scale: 2}",
            ]
        ),
        encoding="utf-8",
    )
    (project / "reports" / "broken.yaml").write_text(
        "\n".join(
            [
                "report: demo.summary",
                "title: Broken Summary",
                "entity: demo.Item",
                "kind: summary",
                "unrestricted: true",
                "query:",
                '  criteria: "name == \'A\' or name == \'B\'"',
                "  sort: [missing]",
                "group_by: [{field: missing}]",
                "aggregates:",
                "  - {name: invalid_total, function: sum, field: name}",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    codes = {diagnostic.code for diagnostic in caught.value.diagnostics}
    assert {"TIDE254", "TIDE257"} <= codes


def test_report_parameter_names_must_be_plain_identifiers(
    tmp_path: Path,
) -> None:
    """The same TIDE292 gate action parameters have, for the same reason:
    each name becomes a field on the generated MCP tool arguments model.
    Unchecked, a dashed name compiled cleanly and crashed `tide serve` at
    MCP startup inside pydantic's create_model."""

    project = tmp_path / "dashed-parameter"
    (project / "models").mkdir(parents=True)
    (project / "reports").mkdir()
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Dashed Parameter, version: 0.1.0}",
                "model: {paths: [models]}",
                "reports: {paths: [reports]}",
            ]
        ),
        encoding="utf-8",
    )
    (project / "models" / "item.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Item",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  amount: {type: decimal, precision: 12, scale: 2}",
            ]
        ),
        encoding="utf-8",
    )
    (project / "reports" / "totals.yaml").write_text(
        "\n".join(
            [
                "report: demo.totals",
                "title: Totals",
                "entity: demo.Item",
                "kind: summary",
                "unrestricted: true",
                "parameters:",
                "  from-date: {type: date}",
                "aggregates:",
                "  - {name: total_amount, function: sum, field: amount}",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    diagnostics = {
        diagnostic.code: diagnostic.message
        for diagnostic in caught.value.diagnostics
    }
    # The dashed name is the report's only sin, so the gate must fire alone.
    assert set(diagnostics) == {"TIDE292"}
    assert "'from-date'" in diagnostics["TIDE292"]


def test_grouped_listing_columns_are_compiler_validated(tmp_path: Path) -> None:
    """`columns:` must name real scalar fields, and only a summary may have it."""

    project = tmp_path / "invalid-listing"
    (project / "models").mkdir(parents=True)
    (project / "reports").mkdir()
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Invalid Listing, version: 0.1.0}",
                "model: {paths: [models]}",
                "reports: {paths: [reports]}",
            ]
        ),
        encoding="utf-8",
    )
    (project / "models" / "root.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Root",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  name: {type: string}",
                "  amount: {type: decimal, precision: 12, scale: 2}",
                "  lines: {type: collection, target: demo.Line, inverse: root}",
            ]
        ),
        encoding="utf-8",
    )
    (project / "models" / "line.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Line",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  root: {type: reference, target: demo.Root, storage: root_id, inverse: lines}",
            ]
        ),
        encoding="utf-8",
    )
    (project / "reports" / "listing.yaml").write_text(
        "\n".join(
            [
                "report: demo.listing",
                "title: Broken Listing",
                "entity: demo.Root",
                "kind: summary",
                "unrestricted: true",
                "group_by: [{field: name}]",
                "columns: [missing, lines]",
                "aggregates:",
                "  - {name: amount_total, function: sum, field: amount}",
            ]
        ),
        encoding="utf-8",
    )
    (project / "reports" / "record.yaml").write_text(
        "\n".join(
            [
                "report: demo.record",
                "title: Record With Columns",
                "entity: demo.Root",
                "unrestricted: true",
                "parameters:",
                "  identity: {type: integer, required: true}",
                'query: {criteria: "id == $identity"}',
                "columns: [name]",
                "bands:",
                "  detail: {source: lines, columns: [id]}",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    codes = {diagnostic.code for diagnostic in caught.value.diagnostics}
    messages = " | ".join(
        diagnostic.message for diagnostic in caught.value.diagnostics
    )
    assert "TIDE254" in codes, "an unknown listing column must be named"
    assert "TIDE255" in codes, "a collection cannot be a listing column"
    assert "record reports do not accept summary fields" in messages


def test_project_discovery_cannot_escape_project_root(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "tide.yaml").write_text(
        '\n'.join(
            [
                'schema_version: "0.1"',
                'application: {name: Confined, version: 0.1.0}',
                'model: {paths: [../outside]}',
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    assert {diagnostic.code for diagnostic in caught.value.diagnostics} == {"TIDE012"}


def _framework_permission_project(tmp_path: Path, *permissions: str) -> Path:
    project = tmp_path / "framework-permissions"
    models = project / "models"
    security = project / "security"
    models.mkdir(parents=True)
    security.mkdir()
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Framework Permissions, version: 0.1.0}",
                "model: {paths: [models]}",
                "security: {paths: [security]}",
            ]
        ),
        encoding="utf-8",
    )
    (models / "item.yaml").write_text(
        "\n".join(
            [
                "entity: demo.Item",
                "fields:",
                "  id: {type: integer, primary_key: true}",
                "  name: {type: string}",
            ]
        ),
        encoding="utf-8",
    )
    (security / "policies.yaml").write_text(
        "\n".join(
            [
                "permissions:",
                *[f"  - {permission}" for permission in permissions],
                "roles:",
                "  administrator:",
                "    grants:",
                *[f"      - {permission}" for permission in permissions],
            ]
        ),
        encoding="utf-8",
    )
    return project


def test_the_framework_permission_namespace_is_reserved(tmp_path: Path) -> None:
    """`tide.` names capabilities the framework itself answers for.

    An application declares and grants them like any other permission, so the
    one role expansion still decides everything -- but it may not invent one,
    because a permission nothing checks reads as a granted capability and is
    silence.
    """

    project = _framework_permission_project(
        tmp_path,
        "tide.users.administer",
        "tide.users.delete",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    offenders = [
        diagnostic.message
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "TIDE286"
    ]
    assert offenders == [
        "unknown framework permission 'tide.users.delete'; "
        "'tide.' is reserved and names 'tide.records.export', "
        "'tide.users.administer'"
    ]


def test_the_framework_permission_the_framework_defines_compiles(
    tmp_path: Path,
) -> None:
    project = _framework_permission_project(tmp_path, "tide.users.administer")

    model = compile_project(project)

    assert model.roles["administrator"] == ("tide.users.administer",)


def _file_field_project(
    tmp_path: Path,
    *fields: str,
    mode: str = "managed",
) -> Path:
    """An entity whose fields are written here, for the file-field rules.

    Built rather than copied from invoicing: these tests are about what the
    compiler refuses, and a refusal proved against a fixture that also has
    to keep compiling for everything else is a fixture nobody can edit.
    """

    project = tmp_path / "files"
    models = project / "models"
    models.mkdir(parents=True)
    (project / "tide.yaml").write_text(
        "\n".join(
            [
                'schema_version: "0.1"',
                "application: {name: Files, version: 0.1.0}",
                f"database: {{mode: {mode}}}",
                "model: {paths: [models]}",
            ]
        ),
        encoding="utf-8",
    )
    storage = "storage: {table: notes}" if mode == "legacy" else None
    (models / "note.yaml").write_text(
        "\n".join(
            [
                "entity: docs.Note",
                *([storage] if storage else []),
                "fields:",
                "  id: {type: integer, primary_key: true}",
                *[f"  {field}" for field in fields],
            ]
        ),
        encoding="utf-8",
    )
    return project


def _codes(error: CompilationFailed) -> set[str]:
    return {diagnostic.code for diagnostic in error.diagnostics}


def test_a_file_field_compiles_with_its_declared_bounds(tmp_path: Path) -> None:
    project = _file_field_project(
        tmp_path,
        "scan: {type: file, max_size: 10mb, accept: [pdf, png]}",
    )

    model = compile_project(project)

    field = model.entity("docs.Note").field("scan")
    assert field.metadata["type"] == "file"
    assert field.metadata["max_size"] == "10mb"
    # Field metadata dumps in python mode, so a declared sequence stays a
    # tuple here -- entity metadata is the one that becomes JSON lists.
    assert field.metadata["accept"] == ("pdf", "png")


def test_a_file_field_must_declare_how_large_a_file_may_be(tmp_path: Path) -> None:
    """The author states a bound, inside the bound the framework states.

    Without one there is no answer to how much a single request may spend,
    and a default chosen here would be a limit nobody in the application
    knows about.
    """

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_file_field_project(tmp_path, "scan: {type: file}"))

    assert "TIDE287" in _codes(caught.value)


def test_a_file_field_may_not_ask_for_more_than_the_ceiling(tmp_path: Path) -> None:
    with pytest.raises(CompilationFailed) as caught:
        compile_project(
            _file_field_project(tmp_path, "scan: {type: file, max_size: 200mb}")
        )

    assert "TIDE288" in _codes(caught.value)


@pytest.mark.parametrize(
    "declaration",
    [
        "unique: true",
        "primary_key: true",
        "concurrency_token: true",
        "choices: [a, b]",
        "target: docs.Note",
        "default: something",
        "edit_mask: {regex: '.+'}",
        "computed: {expression: 'id'}",
    ],
)
def test_a_file_field_refuses_what_it_cannot_mean(
    tmp_path: Path,
    declaration: str,
) -> None:
    """Each of these decides something about a value the field does not hold.

    The field holds a key into the attachment store; comparing it, defaulting
    it or masking it would be deciding about the key rather than the file, and
    a declaration that compiles and does nothing reads as a working one.
    """

    with pytest.raises(CompilationFailed) as caught:
        compile_project(
            _file_field_project(
                tmp_path,
                f"scan: {{type: file, max_size: 1mb, {declaration}}}",
            )
        )

    assert "TIDE289" in _codes(caught.value)


def test_a_legacy_database_refuses_file_fields(tmp_path: Path) -> None:
    """No-DDL means the column could not be created there anyway.

    Refused at compile time, where the author is, rather than at the first
    upload against a database TIDE does not own.
    """

    with pytest.raises(CompilationFailed) as caught:
        compile_project(
            _file_field_project(
                tmp_path,
                "scan: {type: file, max_size: 1mb, column: scan_guid}",
                mode="legacy",
            )
        )

    assert "TIDE290" in _codes(caught.value)


def test_size_and_accept_belong_to_file_fields_alone(tmp_path: Path) -> None:
    with pytest.raises(CompilationFailed) as caught:
        compile_project(
            _file_field_project(tmp_path, "name: {type: string, max_size: 1mb}")
        )

    assert "TIDE291" in _codes(caught.value)


def test_lookup_filter_is_validated_against_the_target(tmp_path: Path) -> None:
    project = tmp_path / "invalid-lookup-filter"
    models = project / "models"
    models.mkdir(parents=True)
    (project / "tide.yaml").write_text(
        '\n'.join(
            [
                'schema_version: "0.1"',
                'application: {name: Invalid Lookup Filter, version: 0.1.0}',
                'model: {paths: [models]}',
            ]
        ),
        encoding="utf-8",
    )
    (models / "product.yaml").write_text(
        '\n'.join(
            [
                'entity: demo.Product',
                'fields:',
                '  id: {type: integer, primary_key: true}',
                '  name: {type: string}',
                '  active: {type: boolean}',
            ]
        ),
        encoding="utf-8",
    )
    (models / "line.yaml").write_text(
        '\n'.join(
            [
                'entity: demo.Line',
                'fields:',
                '  id: {type: integer, primary_key: true}',
                # Not a reference: the declaration itself is refused.
                '  note: {type: string, lookup_filter: "active == true"}',
                # The expression is a claim about the TARGET entity, so an
                # owner-side field name must not resolve.
                '  product:',
                '    type: reference',
                '    target: demo.Product',
                '    lookup_filter: "retired == true"',
                # Static criteria: parameters are refused at compile time.
                '  backup:',
                '    type: reference',
                '    target: demo.Product',
                '    lookup_filter: "$role == \'clerk\'"',
                # A criterion is a boolean question, not a projection.
                '  alternate:',
                '    type: reference',
                '    target: demo.Product',
                '    lookup_filter: "name"',
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(CompilationFailed) as caught:
        compile_project(project)

    assert {"TIDE293", "TIDE303", "TIDE304", "TIDE307"} <= _codes(caught.value)


def test_lookup_filter_compiles_onto_the_reference_metadata(tmp_path: Path) -> None:
    project = tmp_path / "valid-lookup-filter"
    models = project / "models"
    models.mkdir(parents=True)
    (project / "tide.yaml").write_text(
        '\n'.join(
            [
                'schema_version: "0.1"',
                'application: {name: Valid Lookup Filter, version: 0.1.0}',
                'model: {paths: [models]}',
            ]
        ),
        encoding="utf-8",
    )
    (models / "product.yaml").write_text(
        '\n'.join(
            [
                'entity: demo.Product',
                'fields:',
                '  id: {type: integer, primary_key: true}',
                '  name: {type: string}',
                '  active: {type: boolean}',
            ]
        ),
        encoding="utf-8",
    )
    (models / "line.yaml").write_text(
        '\n'.join(
            [
                'entity: demo.Line',
                'fields:',
                '  id: {type: integer, primary_key: true}',
                '  product:',
                '    type: reference',
                '    target: demo.Product',
                '    lookup_filter: "active == true"',
            ]
        ),
        encoding="utf-8",
    )

    model = compile_project(project)

    field = model.entity("demo.Line").field("product")
    assert field.metadata["lookup_filter"] == "active == true"
