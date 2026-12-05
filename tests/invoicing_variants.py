"""Copies of the reference invoicing app with declarations a test needs.

Each variant is written as YAML and compiled, never patched into a compiled
model: an author can write every one of them, so what a test finds with it
is something a person can meet.
"""

from __future__ import annotations

from pathlib import Path
import shutil

INVOICING = Path(__file__).parents[1] / "applications" / "invoicing"


def line_rules_project(tmp_path: Path) -> Path:
    """Invoice lines that exercise the rules for editing a line.

    A supervisor-only price (a field policy the sales clerk lacks), the
    line's own key and its owning invoice listed in the inline view, and a
    calculated `amount` with no column -- declared with `total`'s
    expression, so the two must always agree.
    """

    project = Path(shutil.copytree(INVOICING, tmp_path / "invoicing"))
    line_model = project / "models" / "sales" / "invoice_line.yaml"
    inline_view = project / "views" / "sales" / "invoice-line-inline-edit.yaml"
    policies = project / "security" / "policies.yaml"
    rewrites = (
        (
            line_model,
            "# A child rule:",
            "  amount:\n"
            "    type: decimal\n"
            "    precision: 12\n"
            "    scale: 2\n"
            "    format: money\n"
            "    computed:\n"
            '      expression: "round(quantity * unit_price, 2)"\n'
            "      materialization: virtual\n"
            "\n"
            "# A child rule:",
        ),
        (
            inline_view,
            "columns: [line_number, product, description, quantity, unit_price, total]",
            "columns: [line_number, product, description, quantity, unit_price, total,"
            " amount, id, invoice]",
        ),
        (
            inline_view,
            "      - [description]\n",
            "      - [description]\n      - [id, invoice]\n",
        ),
        (
            policies,
            "  - entity: sales.Invoice\n    field: posted_by\n",
            "  - entity: sales.InvoiceLine\n"
            "    field: unit_price\n"
            "    write: sales.invoice.audit\n"
            "\n"
            "  - entity: sales.Invoice\n    field: posted_by\n",
        ),
    )
    for path, anchor, replacement in rewrites:
        source = path.read_text(encoding="utf-8")
        # A silent no-op would re-test the checked-in app and call it proof.
        assert source.count(anchor) == 1, f"rewrite anchor missing: {anchor!r}"
        path.write_text(source.replace(anchor, replacement), encoding="utf-8")
    return project
