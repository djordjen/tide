"""Shared semantic alignment for Textual data tables."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Callable, Mapping

from rich.text import Text

from tide.compiler.normalized import NormalizedField
from tide.labels import value_caption, value_label
from tide.presentation import field_alignment
from tide.security import PROTECTED
from tide.services.remote_files import is_remote_file, remote_file_projection
from tide.temporal import display_duration, display_time


def list_cell_text(
    field: NormalizedField,
    record: Mapping[str, Any],
    reference_display: Callable[[str, Any], str],
) -> str:
    """What a list shows for one field of one row.

    The browse and a record screen's related list are lists of the same
    records, so one function decides what a cell says and the two cannot
    drift. ``reference_display`` names what a reference points at; each list
    supplies its own, since where those names come from is the list's own
    business.
    """

    value = record.get(field.name)
    if value is PROTECTED:
        return "Protected"
    if value is None:
        return ""
    if field.metadata["type"] == "reference" and field.target_entity:
        return reference_display(field.target_entity, value)
    if is_remote_file(field):
        # The name, never the key: the row says what the file is called.
        described = remote_file_projection(field, record)
        return str(described["filename"]) if described else ""
    if isinstance(value, datetime):
        return value.astimezone().strftime("%d.%m.%Y %H:%M")
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    if isinstance(value, time):
        return display_time(value)
    if isinstance(value, timedelta):
        return display_duration(value)
    if isinstance(value, Decimal):
        if field.metadata.get("format") == "money":
            return f"{value:,.2f}"
        return str(value)
    if isinstance(value, bool):
        return "Yes" if value else "No"
    caption = value_caption(field.metadata, value)
    if caption is not None:
        return caption
    if field.metadata["type"] == "choice":
        return value_label(value)
    return str(value)


def table_cell(
    field: NormalizedField,
    value: str,
    formats: Mapping[str, Mapping[str, Any]],
) -> str | Text:
    """Return a cell aligned the way every other renderer aligns it.

    ``formats`` is required rather than defaulted. This module used to justify
    on the field type alone and ignore a format's explicit ``align``, and a
    default would leave that same mistake one forgotten argument away.
    """

    alignment = field_alignment(field, formats)
    if alignment == "left":
        return value
    return Text(value, justify=alignment, no_wrap=True)


def table_label(
    field: NormalizedField,
    value: str,
    formats: Mapping[str, Mapping[str, Any]],
) -> Text:
    """Return a column label aligned with the values beneath it."""

    return Text(value, justify=field_alignment(field, formats), no_wrap=True)


EMPHASIS_STYLES: Mapping[str, str] = {
    "info": "cyan",
    "success": "green",
    "warning": "yellow",
    "danger": "red",
    "muted": "dim",
}
"""What an `appearance:` emphasis is, in the only palette a terminal has.

The browser draws the same verdict as a left edge and a wash. Neither is the
author's to choose, which is the point of naming the meaning rather than the
colour: a hex value that suits a light theme has nothing to say here.
"""


def emphasized(cell: str | Text, emphasis: str | None) -> str | Text:
    """Return the cell wearing the style an appearance rule asked for.

    An emphasis this terminal has no style for is left alone rather than
    rendered as nothing, the same way the browser drops one it cannot draw.
    """

    style = EMPHASIS_STYLES.get(emphasis or "")
    if not style:
        return cell
    text = cell.copy() if isinstance(cell, Text) else Text(cell, no_wrap=True)
    text.stylize(style)
    return text
