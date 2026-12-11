"""Copies of the reference invoicing app with declarations a test needs.

Each variant is written as YAML and compiled, never patched into a compiled
model: an author can write every one of them, so what a test finds with it
is something a person can meet.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
import shutil

from tide.runtime import load_application_module
from tide.services import ActionService, RecordsService

INVOICING = Path(__file__).parents[1] / "applications" / "invoicing"

Rewrite = tuple[str, str, str]
"""(path inside the project, anchor, replacement)."""


def rewritten_project(tmp_path: Path, rewrites: Iterable[Rewrite]) -> Path:
    """Copy invoicing and apply each rewrite, in order, exactly once.

    A rewrite whose anchor is missing or repeated fails the test that asked
    for it: a silent no-op would re-test the checked-in app and call it
    proof.
    """

    project = Path(
        shutil.copytree(
            INVOICING,
            tmp_path / "invoicing",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    )
    for relative, anchor, replacement in rewrites:
        path = project / relative
        source = path.read_text(encoding="utf-8")
        assert source.count(anchor) == 1, (
            f"rewrite anchor in {relative} found {source.count(anchor)} times: "
            f"{anchor!r}"
        )
        path.write_text(source.replace(anchor, replacement), encoding="utf-8")
    return project


def with_runtime(records: RecordsService) -> RecordsService:
    """Register what the project's own ``runtime.py`` registers.

    A test that builds its own service and saves an invoice needs the save
    hook every invoice save calls, so it runs the application's own
    registration rather than a copy of it. From the project the model was
    compiled from -- a variant runs its own copy -- and without the startup
    check, so a variant may declare what its test registers itself; a
    test's own registrations, made after this, win.
    """

    module = load_application_module(records.model.project_root / "runtime.py")
    module.configure_runtime(records, ActionService(records.model, records))
    return records


def line_rules_project(tmp_path: Path) -> Path:
    """Invoice lines that exercise the rules for editing a line.

    A supervisor-only price (a field policy the sales clerk lacks), the
    line's own key and its owning invoice listed in the inline view, and a
    calculated `amount` with no column -- declared with `total`'s
    expression, so the two must always agree.
    """

    inline_view = "views/sales/invoice-line-inline-edit.yaml"
    return rewritten_project(
        tmp_path,
        (
            (
                "models/sales/invoice_line.yaml",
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
                "security/policies.yaml",
                "  - entity: sales.Invoice\n    field: posted_by\n",
                "  - entity: sales.InvoiceLine\n"
                "    field: unit_price\n"
                "    write: sales.invoice.audit\n"
                "\n"
                "  - entity: sales.Invoice\n    field: posted_by\n",
            ),
        ),
    )
