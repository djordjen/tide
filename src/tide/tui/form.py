"""Metadata-driven transactional record editing for the Textual adapter."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field as dataclass_field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Callable, Mapping
from uuid import UUID, uuid4

from textual import events, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Grid, Horizontal, Vertical
from textual.css.query import NoMatches
from textual.screen import Screen
from textual.validation import Regex
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    Label,
    Select,
    Static,
    TabbedContent,
    TabPane,
)

from tide.temporal import display_duration, display_time, parse_duration, parse_time
from tide.tui.header import TideHeader
from tide.labels import declared_values, value_caption, value_label
from tide.compiler.normalized import (
    ApplicationModel,
    NormalizedEntity,
    NormalizedField,
    ResolvedView,
    collection_is_associated,
    field_is_writable,
    line_field_is_editable,
    sets_off_change_rule,
)
from tide.compiler.expressions import expression_paths
from tide.data import QuerySpec
from tide.walks import state_expressions
from tide.presentation import (
    preview_computed_fields,
    action_label,
    action_state,
    field_is_immutable,
    line_locks,
    record_appearance,
    browse_columns,
    browse_page_size,
    field_label,
    FormLayoutSection,
    form_layout_sections,
    form_layout_tabs,
    record_display,
    record_label,
    view_field_hidden,
)
from tide.runtime import RequestContext, TideRuntimeError, ValidationFailed
from tide.runtime.errors import ValidationIssue
from tide.security import PROTECTED
from tide.services.remote_files import is_remote_file, remote_file_projection
from tide.tui.table import emphasized, list_cell_text, table_cell, table_label
from tide.services import ActionService, RecordsService
from tide.sessions import RecordConflict, RecordSession, SessionState, compare_record_conflict
from tide.tui.conflict import (
    ConflictChoice,
    ConflictReviewResult,
    ConflictReviewScreen,
)
from tide.tui.lookup import LookupField, LookupScreen
from tide.tui.parameters import ParametersScreen
from tide.tui.warnings import WarningsScreen


class DateInput(Input):
    """Compact local-date input with one-day keyboard stepping."""

    BINDINGS = [
        Binding("plus", "next_day", show=False, priority=True),
        Binding("minus", "previous_day", show=False, priority=True),
    ]

    def action_next_day(self) -> None:
        self._step(1)

    def action_previous_day(self) -> None:
        self._step(-1)

    def _step(self, days: int) -> None:
        current = _parse_date(self.value)
        if current is None:
            self.app.notify(
                "Enter a valid date before using + or -.",
                severity="warning",
            )
            return
        self.value = _format_date(current + timedelta(days=days))
        self.cursor_position = len(self.value)


class NumericMaskedInput(Input):
    """Numeric input that admits partial typing states and limits decimal places."""

    def __init__(
        self,
        *,
        value: str,
        mask: str,
        precision: int | None,
        scale: int | None,
        id: str,
        classes: str,
    ) -> None:
        match = re.fullmatch(r"0(?:([.,])(0+))?", mask)
        if match is None:  # Compiler validation makes this defensive only.
            raise ValueError(f"invalid numeric edit mask {mask!r}")
        self.decimal_separator = match.group(1)
        self.decimal_places = len(match.group(2) or "")
        integer_digits = (
            max(1, precision - int(scale or 0)) if precision is not None else None
        )
        integer_part = rf"\d{{0,{integer_digits}}}" if integer_digits else r"\d*"
        fractional_part = (
            rf"(?:{re.escape(self.decimal_separator)}\d{{0,{self.decimal_places}}})?"
            if self.decimal_separator is not None
            else ""
        )
        super().__init__(
            value=value,
            restrict=rf"-?{integer_part}{fractional_part}",
            max_length=(
                1
                + integer_digits
                + (1 + self.decimal_places if self.decimal_separator else 0)
                if integer_digits is not None
                else 0
            ),
            id=id,
            classes=classes,
        )

    def on_blur(self) -> None:
        raw = self.value.strip()
        if raw in {"", "-", ".", ",", "-.", "-,"}:
            return
        normalized = raw.replace(self.decimal_separator or ".", ".")
        try:
            value = Decimal(normalized)
        except InvalidOperation:
            return
        formatted = f"{value:.{self.decimal_places}f}"
        if self.decimal_separator == ",":
            formatted = formatted.replace(".", ",")
        self.value = formatted
        self.cursor_position = len(formatted)


class FormSelect(Select[Any]):
    """Select that reserves Enter for form traversal while collapsed."""

    BINDINGS = [
        Binding("enter", "focus_next_control", show=False),
        Binding("down,space,up", "show_overlay", "Show menu", show=False),
    ]

    def action_focus_next_control(self) -> None:
        self.screen.focus_next()


Editor = Input | Select[Any] | LookupField


@dataclass
class _CollectionPane:
    """Everything one collection owns on the record screen.

    The screen used to hold this state once, in eight singular attributes,
    which is exactly why a second declared collection could not be rendered.
    Every attribute here is per-collection by construction, and the widget ids
    carry the collection name so two panes can never collide.
    """

    name: str
    entity: NormalizedEntity
    inline_view: ResolvedView
    action_order: tuple[str, ...]
    line_fields: tuple[str, ...]
    editor_columns: tuple[tuple[str, ...], tuple[str, ...]]
    editor_fields: tuple[str, ...]
    lines: list[dict[str, Any]]
    protected: bool
    selected: int | None = None
    editors: dict[str, Editor] = dataclass_field(default_factory=dict)
    # The virtual calculated values of the stored lines, by line key: they
    # have no column, so the session's lines never carry them.
    calculated: dict[Any, dict[str, Any]] = dataclass_field(default_factory=dict)

    @property
    def table_id(self) -> str:
        return f"collection-records-{self.name}"

    @property
    def fields_id(self) -> str:
        return f"line-fields-{self.name}"

    def editor_id(self, field_name: str) -> str:
        return f"line-{self.name}--{field_name}"


@dataclass
class _RelatedPane:
    """An associated collection on the record screen: a list, not an editor.

    Its rows are another entity's records that name this one. They are never
    part of the session -- the screen does not load, draft or save them --
    and are read a page at a time through the target's own query with the
    related edge, so the service checks the owner as a direct read would and
    the target's row policies apply as to any list.
    """

    name: str
    label: str
    entity: NormalizedEntity
    columns: tuple[str, ...]
    page_size: int
    next_cursor: str | None = None
    loaded: int = 0
    loading: bool = False
    started: bool = False
    error: str | None = None

    @property
    def table_id(self) -> str:
        return f"related-records-{self.name}"

    @property
    def status_id(self) -> str:
        return f"related-status-{self.name}"


@dataclass(frozen=True, slots=True)
class ReopenRecordEdit:
    """Ask the owning application to rebuild a form from a fresh session."""

    session: RecordSession
    message: str


class RecordEditScreen(Screen[Any]):
    """Edit one record and every collection its form layout declares.

    Each collection owns a pane -- table, line editors, drafts -- and the one
    bar of line actions acts on whichever collection has the focus, following
    that collection's declared action order.
    """

    ENABLE_COMMAND_PALETTE = False

    CSS = """
    RecordEditScreen {
        layout: vertical;
        background: $surface;
    }

    #form-context {
        height: 2;
        padding: 0 2;
        color: $text-muted;
        content-align: left middle;
    }

    #form-body {
        height: 1fr;
        padding: 0 2;
        overflow-y: auto;
    }

    #form-tabs, #form-tabs TabPane {
        height: 1fr;
    }

    #form-tabs TabPane {
        padding: 0;
    }

    .section-title {
        height: 2;
        margin-top: 1;
        color: $accent;
        text-style: bold;
        content-align: left middle;
    }

    .record-fields, .line-fields {
        height: auto;
    }

    .field-column {
        grid-size: 2;
        grid-columns: 16 1fr;
        grid-gutter: 0 1;
        width: 1fr;
        height: auto;
    }

    .field-label {
        height: 1;
        content-align: right middle;
        color: $text;
    }

    .readonly-label {
        color: $text-muted;
        text-style: italic;
    }

    .editable-value {
        height: 1;
        border: none;
        border-left: thick $primary;
        padding: 0 1;
        background: $surface-lighten-2;
        color: $text;
    }

    .editable-value:focus {
        background: $primary;
        color: $text;
    }

    Select.editable-value > SelectCurrent {
        border: none;
        background: $surface-lighten-2;
    }

    Select.editable-value:focus > SelectCurrent {
        border: none;
        background: $primary;
    }

    LookupField.editable-value {
        content-align: left middle;
    }

    .readonly-value {
        height: 1;
        padding: 0 1;
        border: none;
        border-left: thick $surface-lighten-2;
        background: $surface-lighten-1;
        color: $text-muted;
        text-style: italic;
        content-align: left middle;
    }

    .collection-records {
        height: 1fr;
        min-height: 5;
        border: round $primary;
    }

    .line-fields {
        margin-top: 1;
    }

    .related-status {
        height: 1;
        color: $text-muted;
    }

    #form-actions {
        height: 3;
        padding: 0 2;
    }

    #line-actions, #record-actions {
        width: auto;
        height: 3;
    }

    #action-spacer {
        width: 1fr;
        height: 3;
    }

    #line-actions Button, #record-actions Button {
        min-width: 12;
    }

    #line-actions Button {
        margin-right: 1;
    }

    #record-actions Button {
        margin-left: 1;
    }

    #form-message {
        min-height: 1;
        height: auto;
        max-height: 3;
        padding: 0 2;
        color: $warning;
    }

    RecordEditScreen.compact-terminal #form-body,
    RecordEditScreen.compact-terminal #form-actions {
        padding-left: 1;
        padding-right: 1;
    }

    RecordEditScreen.compact-terminal .field-column {
        grid-columns: 12 1fr;
    }

    RecordEditScreen.compact-terminal #line-actions Button,
    RecordEditScreen.compact-terminal #record-actions Button {
        min-width: 9;
        margin-left: 0;
        margin-right: 0;
    }
    """

    BINDINGS = [
        Binding("ctrl+s", "save", "Save"),
        Binding("ctrl+p", "post", "Post"),
        Binding("ctrl+n", "add_line", "Add line"),
        Binding("ctrl+l", "apply_line", "Apply line"),
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self,
        model: ApplicationModel,
        records: RecordsService,
        actions: ActionService,
        context: RequestContext,
        view: ResolvedView,
        session: RecordSession,
        *,
        select_after_save: bool = False,
    ) -> None:
        super().__init__()
        self.model = model
        self.records = records
        self.actions = actions
        self.context = context
        self.view = view
        self.session = session
        self.select_after_save = select_after_save
        self.entity = model.entity(session.entity)
        self._projected: Mapping[str, Any] | None = None
        self._locks: dict[str, dict[Any, tuple[str, ...]]] | None = None
        self._judgements: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
        self._virtual_fields = tuple(
            name
            for name, field in self.entity.fields.items()
            if _is_virtual_calculated(field)
        )
        self._conditions_read_virtuals = bool(
            set(self._virtual_fields)
            & {
                path[0]
                for expression in state_expressions(self.entity)
                if expression
                for path in expression_paths(str(expression))
            }
        )
        # One resolution of the entity's appearance rules for this record: the
        # locks it declares reach `_field_is_editable` through the same helper
        # `immutable_when` does, and the fields it hides never compose.
        self.appearance = record_appearance(
            self.entity.metadata.get("appearance") or (),
            self._judged(session.original),
        )
        self.layout_sections = form_layout_sections(view, self.entity)
        self.scalar_fields = tuple(
            name
            for section in self.layout_sections
            if section.kind == "group"
            for name in section.fields
        )
        self.layout_tabs = form_layout_tabs(self.layout_sections)
        self.record_action_order = _record_action_order(view, self.entity)
        self.collections = _collection_panes(
            model,
            view,
            self.entity,
            self.layout_sections,
            session,
            editable_line_field=self._line_field_is_editable,
        )
        self._active_collection: str | None = next(iter(self.collections), None)
        self.related = _related_panes(
            model,
            self.entity,
            self.layout_sections,
            session,
            records,
            context,
        )
        # Reference caches are keyed by the target entity, not the field name:
        # two collections may both call a field `product`, and the option list
        # depends only on what it points at -- which also means one query
        # serves every field aimed at the same target.
        self._reference_options: dict[tuple[str, str], tuple[tuple[str, Any], ...]] = {}
        # What each dependent edge's options were asked with: a filter that
        # reads the record (`$this`) is asked again only when that changed.
        self._reference_asked: dict[tuple[str, str], tuple[tuple[str, Any], ...]] = {}
        self._refreshing_options = False
        # What the change rules last saw of each field that sets one off, by
        # (collection, field): a value a record or a line was loaded with,
        # or one the rules put there, is not a change of the person's.
        self._rule_seen: dict[tuple[str | None, str], Any] = {}
        self._reference_records: dict[str, dict[Any, dict[str, Any]]] = {}
        self._editors: dict[str, Editor] = {}
        self._pending_conflict: RecordConflict | None = None
        self._pending_conflict_draft: dict[str, Any] | None = None
        self._calculated = self._calculated_values()
        for pane in self.collections.values():
            pane.calculated = self._calculated_line_values(pane)
        self._load_reference_options()
        self.title = model.name
        entity_label = _record_label(self.entity)
        self.sub_title = (
            f"New {entity_label}" if session.is_new else f"Edit {entity_label}"
        )

    def check_action(
        self,
        action: str,
        parameters: tuple[object, ...],
    ) -> bool | None:
        if action == "post" and "post" not in self.entity.actions:
            return False
        if action == "post" and "post" not in self.record_action_order:
            return False
        if action == "save" and "save" not in self.record_action_order:
            return False
        if action == "cancel" and "cancel" not in self.record_action_order:
            return False
        pane = self._active_pane
        if action in {"add_line", "apply_line"} and pane is None:
            return False
        collection_action = {
            "add_line": "add",
            "apply_line": "apply",
        }.get(action)
        if (
            collection_action is not None
            and pane is not None
            and collection_action not in pane.action_order
        ):
            return False
        return super().check_action(action, parameters)

    @property
    def _active_pane(self) -> _CollectionPane | None:
        """The collection the one bar of line actions currently acts on."""

        if self._active_collection is None:
            return None
        return self.collections.get(self._active_collection)

    def compose(self) -> ComposeResult:
        yield TideHeader(show_clock=False)
        yield Static(
            f"{self.view.name}  ·  "
            f"{_record_title(self.entity, self.session.values) or 'New record'}",
            id="form-context",
        )
        with Vertical(id="form-body"):
            if self.layout_tabs:
                with TabbedContent(id="form-tabs"):
                    for tab_index, (label, sections) in enumerate(self.layout_tabs):
                        with TabPane(label, id=f"form-tab-{tab_index}"):
                            for section in sections:
                                if section.kind == "collection":
                                    yield from self._compose_collection_section(section)
                                else:
                                    if section.rows:
                                        yield from self._compose_record_fields(
                                            section.rows,
                                            title=section.label,
                                            widget_id=(
                                                f"record-fields-{section.index}"
                                            ),
                                        )
            else:
                for section in self.layout_sections:
                    if section.kind == "collection":
                        yield from self._compose_collection_section(section)
                    elif section.rows:
                        yield from self._compose_record_fields(
                            section.rows,
                            title=section.label,
                            widget_id=f"record-fields-{section.index}",
                        )

        yield Static("", id="form-message")
        with Horizontal(id="form-actions"):
            if self.collections:
                # One bar for every collection: the union of their declared
                # actions is composed once, and switching the active pane only
                # toggles visibility. Mounting buttons at runtime raced its own
                # remove_children and duplicated ids; a display flag cannot.
                with Horizontal(id="line-actions"):
                    for action_name in self._line_action_union():
                        yield _collection_action_button(action_name)
            yield Static("", id="action-spacer")
            with Horizontal(id="record-actions"):
                for action_name in self.record_action_order:
                    yield self._record_action_button(action_name)
        yield Footer()

    def _line_action_union(self) -> tuple[str, ...]:
        ordered: list[str] = []
        for pane in self.collections.values():
            for action_name in pane.action_order:
                if action_name not in ordered:
                    ordered.append(action_name)
        return tuple(ordered)

    def _compose_record_fields(
        self,
        rows: tuple[tuple[str, ...], ...],
        *,
        title: str,
        widget_id: str,
    ) -> ComposeResult:
        if not rows:
            return
        yield Static(title, classes="section-title")
        with Horizontal(id=widget_id, classes="record-fields"):
            for column_fields in _layout_columns(rows):
                with Grid(classes="field-column"):
                    for field_name in column_fields:
                        if field_name in self.appearance.hidden:
                            continue
                        field = self.entity.field(field_name)
                        editable = self._field_is_editable(
                            self.entity,
                            field,
                            self.session.original,
                        )
                        label_classes = (
                            "field-label" if editable else "field-label readonly-label"
                        )
                        yield Label(_field_label(field), classes=label_classes)
                        yield self._field_widget(
                            field,
                            self._calculated.get(
                                field_name, self.session.values.get(field_name)
                            ),
                            editable=editable,
                        )

    def _compose_collection_section(
        self,
        section: FormLayoutSection,
    ) -> ComposeResult:
        related = self.related.get(section.collection or "")
        if related is not None:
            # A list of records of their own: a table and a line saying how
            # much of it has arrived. No editors, no line actions.
            yield Static(related.label, classes="section-title")
            yield DataTable(
                id=related.table_id,
                classes="collection-records related-records",
            )
            yield Static("", id=related.status_id, classes="related-status")
            return
        pane = self.collections.get(section.collection or "")
        if pane is None:
            # A collection section without a resolvable inline view has no
            # editable shape to render; the layout simply moves on.
            return
        yield Static(
            _field_label(self.entity.field(pane.name)),
            classes="section-title",
        )
        yield DataTable(id=pane.table_id, classes="collection-records")
        with Horizontal(id=pane.fields_id, classes="line-fields"):
            for column_fields in pane.editor_columns:
                with Grid(classes="field-column"):
                    for field_name in column_fields:
                        field = pane.entity.field(field_name)
                        label_classes = (
                            "field-label"
                            if self._pane_is_editable(pane)
                            else "field-label readonly-label"
                        )
                        yield Label(_field_label(field), classes=label_classes)
                        yield self._line_widget(pane, field)

    def _record_action_button(self, action_name: str) -> Button:
        if action_name == "cancel":
            return Button("Cancel", id="cancel-form")
        if action_name == "save":
            return Button(
                "Save & Select" if self.select_after_save else "Save",
                id="save-form",
                variant="primary",
            )
        action = self.entity.actions[action_name]
        return Button(
            action_label(action_name, action),
            id=_record_action_button_id(action_name),
            variant="success" if action_name == "post" else "default",
        )

    def on_mount(self) -> None:
        self._sync_terminal_layout(self.app.size.width)
        for pane in self.collections.values():
            table = self.query_one(f"#{pane.table_id}", DataTable)
            for field_name in pane.line_fields:
                field = pane.entity.field(field_name)
                table.add_column(
                    table_label(field, _field_label(field), self.model.formats),
                    key=field_name,
                )
            table.cursor_type = "row"
            table.zebra_stripes = True
            self._refresh_lines(pane, select=0 if pane.lines else None)
        for related in self.related.values():
            table = self.query_one(f"#{related.table_id}", DataTable)
            for field_name in related.columns:
                field = related.entity.field(field_name)
                table.add_column(
                    table_label(field, _field_label(field), self.model.formats),
                    key=field_name,
                )
            table.cursor_type = "row"
            table.zebra_stripes = True
            self._request_related_page(related)
        self._update_actions()
        self._note_rule_values(None)
        first_editor = next(
            (editor for editor in self._editors.values() if not editor.disabled),
            None,
        )
        if first_editor is not None:
            first_editor.focus()

    def on_resize(self, event: events.Resize) -> None:
        self._sync_terminal_layout(event.size.width)

    def _sync_terminal_layout(self, width: int) -> None:
        self.set_class(width < 100, "compact-terminal")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        handlers = {
            "cancel-form": self.action_cancel,
            "save-form": self.action_save,
            "add-line": self.action_add_line,
            "apply-line": self.action_apply_line,
            "remove-line": self.action_remove_line,
        }
        button_id = event.button.id or ""
        handler = handlers.get(button_id)
        if handler is not None:
            handler()
            return
        action_name = next(
            (
                name
                for name in self.entity.actions
                if _record_action_button_id(name) == button_id
            ),
            None,
        )
        if action_name is not None:
            self._execute_record_action(action_name)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.has_class("editable-value"):
            event.stop()
            self.focus_next()

    def on_input_blurred(self, event: Input.Blurred) -> None:
        # A typed value is finished when the person leaves it: asking on
        # every keystroke would answer for numbers nobody meant.
        self._ask_change_rules(event.input.id)

    def on_lookup_field_open_requested(
        self,
        event: LookupField.OpenRequested,
    ) -> None:
        event.stop()
        self._open_lookup(event.lookup)

    def on_select_changed(self, event: Select.Changed) -> None:
        # A reference chosen may be what another picker's filter reads.
        if event.select.has_class("editable-value"):
            self._refresh_dependent_options()
            self._ask_change_rules(event.select.id)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        pane = self._pane_for_widget(event.data_table.id)
        if pane is None:
            return
        key = str(event.row_key.value)
        if not key.startswith("line-"):
            return
        self._activate_pane(pane.name)
        self._select_line(pane, int(key.removeprefix("line-")))

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        """Focus decides which collection the line actions act on.

        Selecting a row is not the only way in: an empty collection has no
        row to select, so focusing its table (or one of its editors) must be
        enough to aim `Add line` at it.
        """

        pane = self._pane_for_widget(event.widget.id)
        if pane is not None:
            self._activate_pane(pane.name)

    def _pane_for_widget(self, widget_id: str | None) -> _CollectionPane | None:
        value = widget_id or ""
        if value.startswith("collection-records-"):
            return self.collections.get(
                value.removeprefix("collection-records-")
            )
        if value.startswith("line-") and "--" in value:
            collection, _separator, _field = value.removeprefix(
                "line-"
            ).partition("--")
            return self.collections.get(collection)
        return None

    def _activate_pane(self, name: str) -> None:
        if name == self._active_collection or name not in self.collections:
            return
        self._active_collection = name
        self._update_actions()

    def action_save(self) -> None:
        buttons = list(self.query("#save-form"))
        if not buttons or buttons[0].disabled:
            return
        self._run_save(frozenset())

    def _run_save(self, acknowledged: frozenset[str]) -> None:
        if not self._collect_form():
            return
        try:
            stored = self.records.commit(
                self.session,
                self.context,
                acknowledged_warnings=acknowledged,
            )
        except ValidationFailed as error:
            self._offer_warnings(error, acknowledged, self._run_save)
            return
        except TideRuntimeError as error:
            if error.code == "stale_version" and not self.session.is_new:
                self._open_conflict_review()
                return
            self._show_error(error)
            return
        self._speak_notices(self.session.notices)
        self.notify("Record saved.", severity="information")
        self.dismiss(stored if self.select_after_save else True)

    def action_post(self) -> None:
        self._execute_record_action("post")

    def _execute_record_action(self, action_name: str) -> None:
        buttons = list(self.query(f"#{_record_action_button_id(action_name)}"))
        if not buttons or buttons[0].disabled:
            return
        declared = self.entity.actions[action_name].get("parameters") or {}
        question = self.entity.actions[action_name].get("confirm")
        # A required parameter opens the dialog and the dialog offers every
        # declared one; an optional-only action stays one click, its
        # parameters a programmatic door. A declared question opens it too,
        # alone when nothing is required. Same rule as the Web renderer.
        asks = any(
            definition.get("required") and definition.get("default") is None
            for definition in declared.values()
        )
        if asks or question:
            label = (
                self.entity.actions[action_name].get("label") or action_name
            )

            def proceed(payload: dict[str, Any] | None) -> None:
                if payload is not None:
                    self._run_record_action(action_name, payload)

            self.app.push_screen(
                ParametersScreen(
                    label,
                    declared if asks else {},
                    confirm_label=label,
                    question=question,
                ),
                proceed,
            )
            return
        self._run_record_action(action_name, {})

    def _run_record_action(
        self,
        action_name: str,
        payload: dict[str, Any],
        acknowledged: frozenset[str] = frozenset(),
    ) -> None:
        saved_before_post = False
        if not self._collect_form():
            return
        try:
            if self.session.changed_fields:
                self.records.commit(
                    self.session,
                    self.context,
                    acknowledged_warnings=acknowledged,
                )
                saved_before_post = True
            outcome = self.actions.execute(
                self.entity.name,
                action_name,
                self.session.identity,
                payload,
                self.context,
                idempotency_key=f"tui:{uuid4()}",
                expected_version=self.session.expected_version,
                acknowledged_warnings=acknowledged,
            )
        except ValidationFailed as error:
            self._recover_after_failed_post(saved_before_post)
            self._offer_warnings(
                error,
                acknowledged,
                lambda acked: self._run_record_action(
                    action_name, payload, acked
                ),
            )
            return
        except (TideRuntimeError, RuntimeError, ValueError) as error:
            self._show_error(error, prefix="Post failed")
            self._recover_after_failed_post(saved_before_post)
            return
        self.session.values = deepcopy(outcome.record)
        self._speak_notices(outcome.notices)
        label = self.entity.actions[action_name].get("label") or action_name
        self.notify(f"{label} completed.", severity="information")
        self.dismiss(True)

    def action_cancel(self) -> None:
        if self.session.state is SessionState.ACTIVE:
            self.records.rollback(self.session)
        self.dismiss(False)

    def action_add_line(self) -> None:
        pane = self._active_pane
        if pane is None or not self._pane_is_editable(pane):
            return
        try:
            # Through the owner: the save of this record is what adds the
            # line, so its grant decides, as it does for every other door.
            defaults = self.records.new_line_values(
                self.entity.name, pane.name, self.context
            )
        except TideRuntimeError as error:
            self._show_error(error)
            return
        if "line_number" in pane.entity.fields:
            # Numbering is a capability of the child entity, not an assumption
            # of the screen: a collection without the field gets no bogus key.
            defaults["line_number"] = (
                max(
                    (
                        int(line.get("line_number") or 0)
                        for line in pane.lines
                    ),
                    default=0,
                )
                + 1
            )
        inverse = self.entity.field(pane.name).metadata.get("inverse")
        if inverse:
            defaults[inverse] = self.session.identity
        pane.lines.append(defaults)
        self._refresh_lines(pane)
        self._select_line(pane, len(pane.lines) - 1)

    def action_apply_line(self) -> None:
        pane = self._active_pane
        if pane is None or pane.selected is None:
            return
        if not self._pane_is_editable(pane):
            return
        self._apply_pane_line(pane)
        self._refresh_lines(pane, select=pane.selected)
        self._set_message("Line applied locally; Save commits the record.")
        self._update_actions()

    def _apply_pane_line(self, pane: _CollectionPane) -> None:
        if pane.selected is None:
            return
        line = deepcopy(pane.lines[pane.selected])
        for field_name, editor in pane.editors.items():
            field = pane.entity.field(field_name)
            line[field_name] = _editor_value(field, editor)
        _preview_computed_fields(pane.entity, line)
        pane.lines[pane.selected] = line

    def action_remove_line(self) -> None:
        pane = self._active_pane
        if pane is None or pane.selected is None:
            return
        if not self._pane_is_editable(pane):
            return
        del pane.lines[pane.selected]
        next_index = min(pane.selected, len(pane.lines) - 1)
        pane.selected = None
        self._refresh_lines(pane, select=next_index if next_index >= 0 else None)
        self._clear_line_editors(pane)
        self._update_actions()

    def _field_widget(
        self,
        field: NormalizedField,
        value: Any,
        *,
        editable: bool,
    ) -> Editor | Static:
        if not editable:
            return Static(
                self._format_value(field, value),
                id=f"value-{field.name}",
                classes="readonly-value",
            )
        widget = self._editable_widget(
            field,
            value,
            widget_id=f"field-{field.name}",
            view=self.view,
        )
        self._editors[field.name] = widget
        return widget

    def _line_widget(self, pane: _CollectionPane, field: NormalizedField) -> Editor:
        widget = self._editable_widget(
            field,
            None,
            widget_id=pane.editor_id(field.name),
            view=pane.inline_view,
        )
        widget.disabled = not self._pane_is_editable(pane)
        pane.editors[field.name] = widget
        return widget

    def _editable_widget(
        self,
        field: NormalizedField,
        value: Any,
        *,
        widget_id: str,
        view: ResolvedView,
    ) -> Editor:
        field_type = field.metadata["type"]
        if field_type == "reference":
            if self._reference_editor(field.name, view) == "lookup":
                return LookupField(
                    value=value,
                    display=self._reference_display(field, value),
                    id=widget_id,
                    classes="editable-value",
                )
            owner = view.entity or self.entity.name
            options = self._reference_options.get((owner, field.name), ())
            if value is not None and all(
                option_value != value for _label, option_value in options
            ):
                # The stored key stays offerable whatever excluded it -- the
                # lookup filter, the 500-row window, or a row TIDE did not
                # write -- because Textual's Select refuses a value outside
                # its option list by taking the whole screen down.
                options = (*options, (self._reference_display(field, value), value))
            return FormSelect(
                options,
                value=value if value is not None else Select.NULL,
                allow_blank=True,
                id=widget_id,
                classes="editable-value",
                compact=True,
            )
        captioned = declared_values(field.metadata)
        if captioned:
            # A captioned field keeps its stored type -- an integer code stays
            # an integer -- and only offers the codes it declares, which is the
            # same contract the service boundary enforces behind this.
            return FormSelect(
                tuple((caption, code) for code, caption in captioned),
                value=value if value is not None else Select.NULL,
                allow_blank=not field.metadata.get("required", False),
                id=widget_id,
                classes="editable-value",
                compact=True,
            )
        if field_type == "choice":
            options = tuple(
                (value_label(choice), choice)
                for choice in field.metadata.get("choices", ())
            )
            return FormSelect(
                options,
                value=value if value is not None else Select.NULL,
                allow_blank=True,
                id=widget_id,
                classes="editable-value",
                compact=True,
            )
        if field_type == "boolean":
            return FormSelect(
                (("Yes", True), ("No", False)),
                value=value if value is not None else Select.NULL,
                allow_blank=not field.metadata.get("required", False),
                id=widget_id,
                classes="editable-value",
                compact=True,
            )
        edit_mask = field.metadata.get("edit_mask")
        if isinstance(edit_mask, str):
            editor = NumericMaskedInput(
                value=_input_text(field, value),
                mask=edit_mask,
                precision=field.metadata.get("precision"),
                scale=field.metadata.get("scale"),
                id=widget_id,
                classes="editable-value",
            )
        else:
            validators = (
                Regex(
                    str(edit_mask["regex"]),
                    failure_description=f"{_field_label(field)} has an invalid format",
                )
                if isinstance(edit_mask, Mapping)
                else None
            )
            input_type = DateInput if field_type == "date" else Input
            editor = input_type(
                value=_input_text(field, value),
                validators=validators,
                validate_on=("blur", "submitted"),
                valid_empty=not field.metadata.get("required", False),
                max_length=int(field.metadata.get("length") or 0),
                id=widget_id,
                classes="editable-value",
            )
        if field_type == "date":
            editor.tooltip = "DD.MM.YYYY; use + or - to change one day"
        return editor

    def _collect_form(self) -> bool:
        for pane in self.collections.values():
            if pane.selected is not None and self._pane_is_editable(pane):
                # Unapplied edits in any collection's editors are committed,
                # not just the one the focus happens to be in.
                self._apply_pane_line(pane)
        for field_name, editor in self._editors.items():
            field = self.entity.field(field_name)
            self.session.set(field_name, _editor_value(field, editor))
        for pane in self.collections.values():
            if self._pane_is_editable(pane):
                self.session.set(pane.name, deepcopy(pane.lines))
        return True

    def _select_line(self, pane: _CollectionPane, index: int) -> None:
        if index < 0 or index >= len(pane.lines):
            return
        pane.selected = index
        line = pane.lines[index]
        # A stored line's own locks close their fields on this row only;
        # its neighbours, and a line not saved yet, stay open.
        locked = (
            self._line_locks()
            .get(pane.name, {})
            .get(line.get(_primary_key(pane.entity)), ())
        )
        editable = self._pane_is_editable(pane)
        for field_name, editor in pane.editors.items():
            value = line.get(field_name)
            self._set_editor_value(
                pane.entity.field(field_name),
                editor,
                value,
            )
            editor.disabled = not editable or field_name in locked
        self._note_rule_values(pane)
        self._refresh_dependent_options()
        self._update_actions()

    def _line_locks(self) -> dict[str, dict[Any, tuple[str, ...]]]:
        """The fields each stored line's own locks hold, worked out once.

        Judged over the record as read, with the rows the locks walk to,
        as REST judges it -- so the terminal closes what the browser does.
        """

        if self._locks is None:
            guarded = any(
                line_field.metadata.get("immutable_when")
                for pane in self.collections.values()
                for line_field in pane.entity.fields.values()
            )
            if self.session.is_new or not guarded:
                self._locks = {}
            else:
                (state,) = self.records.state_values(
                    self.entity.name, (self._projected_record(),), self.context
                )
                self._locks = line_locks(self.model.entities, self.entity, state)
        return self._locks

    def _refresh_lines(
        self,
        pane: _CollectionPane,
        *,
        select: int | None = None,
    ) -> None:
        table = self.query_one(f"#{pane.table_id}", DataTable)
        table.clear()
        for index, line in enumerate(pane.lines):
            table.add_row(
                *(
                    table_cell(
                        pane.entity.field(field_name),
                        self._format_value(
                            pane.entity.field(field_name),
                            self._line_value(pane, line, field_name),
                        ),
                        self.model.formats,
                    )
                    for field_name in pane.line_fields
                ),
                key=f"line-{index}",
            )
        if select is not None and pane.lines:
            table.move_cursor(row=select, column=0)
            self._select_line(pane, select)

    def _request_related_page(self, pane: _RelatedPane) -> None:
        """Ask for the list's next page, once, unless there is none."""

        if (
            pane.loading
            or pane.error is not None
            or (pane.started and pane.next_cursor is None)
        ):
            return
        pane.loading = True
        self._update_related_status(pane)
        self._load_related_page(pane, pane.next_cursor)

    @work(group="related-page", exit_on_error=False)
    async def _load_related_page(
        self,
        pane: _RelatedPane,
        cursor: str | None,
    ) -> None:
        query = QuerySpec(
            limit=pane.page_size,
            cursor=cursor,
            related=(self.entity.name, pane.name, self.session.identity),
        )
        try:
            page, rows = await asyncio.to_thread(self._related_rows, pane, query)
        except Exception as error:
            pane.loading = False
            pane.error = str(error)
            self._update_related_status(pane)
            return
        pane.loading = False
        if page.next_cursor is not None and page.next_cursor == cursor:
            pane.error = "the server repeated the current continuation cursor"
            self._update_related_status(pane)
            return
        try:
            table = self.query_one(f"#{pane.table_id}", DataTable)
        except NoMatches:
            # The screen closed while the page was in flight.
            return
        for key, cells in rows:
            table.add_row(*cells, key=key)
        pane.loaded += len(rows)
        pane.started = True
        pane.next_cursor = page.next_cursor
        self._update_related_status(pane)

    def _related_rows(
        self,
        pane: _RelatedPane,
        query: QuerySpec,
    ) -> tuple[Any, tuple[tuple[str, tuple[Any, ...]], ...]]:
        """One page, drawn the way the browse draws its rows."""

        page = self.records.query_page(pane.entity.name, query, self.context)
        primary_key = _primary_key(pane.entity)
        rules = pane.entity.metadata.get("appearance") or ()
        names = page.references.entries

        def named(target_entity: str, identity: Any) -> str:
            # The page already names what its references point at; only a
            # reference it left unnamed costs a read of its own.
            name = names.get((target_entity, identity))
            return (
                name
                if name is not None
                else self._reference_title(target_entity, identity)
            )

        rows = []
        states = self.records.state_values(
            pane.entity.name, page.records, self.context
        )
        for offset, (record, state) in enumerate(zip(page.records, states)):
            appearance = record_appearance(rules, state)
            cells = []
            for field_name in pane.columns:
                field = pane.entity.field(field_name)
                cells.append(
                    emphasized(
                        table_cell(
                            field,
                            list_cell_text(field, record, named),
                            self.model.formats,
                        ),
                        appearance.fields.get(field_name) or appearance.record,
                    )
                )
            key = (
                str(record[primary_key])
                if primary_key in record
                else f"row-{pane.loaded + offset}"
            )
            rows.append((key, tuple(cells)))
        return page, tuple(rows)

    def _update_related_status(self, pane: _RelatedPane) -> None:
        try:
            status = self.query_one(f"#{pane.status_id}", Static)
        except NoMatches:
            return
        noun = "record" if pane.loaded == 1 else "records"
        if pane.loading:
            text = "Loading more records…" if pane.loaded else "Loading records…"
        elif pane.error is not None:
            text = f"Loading failed: {pane.error}"
        elif pane.loaded == 0:
            text = f"No {pane.label}"
        elif pane.next_cursor is not None:
            text = f"{pane.loaded} {noun} loaded  ·  Scroll for more"
        else:
            text = f"{pane.loaded} {noun} loaded  ·  All available records loaded"
        status.update(text)

    def on_data_table_row_highlighted(
        self,
        event: DataTable.RowHighlighted,
    ) -> None:
        # A related list pages as the cursor reaches its last loaded row --
        # by arrow, PageDown or Ctrl+End alike (End scrolls sideways).
        pane = next(
            (
                related
                for related in self.related.values()
                if related.table_id == event.data_table.id
            ),
            None,
        )
        if pane is None:
            return
        if event.cursor_row >= event.data_table.row_count - 1:
            self._request_related_page(pane)

    def _clear_line_editors(self, pane: _CollectionPane) -> None:
        for editor in pane.editors.values():
            if isinstance(editor, Select):
                editor.value = Select.NULL
            elif isinstance(editor, LookupField):
                editor.set_selection(None, "")
            else:
                editor.value = ""

    def _reference_fields(
        self,
    ) -> list[tuple[str, NormalizedField, ResolvedView, _CollectionPane | None]]:
        """Every reference edited on this screen, with the pane it is a line of."""

        fields: list[
            tuple[str, NormalizedField, ResolvedView, _CollectionPane | None]
        ] = [
            (self.entity.name, self.entity.field(name), self.view, None)
            for name in self.scalar_fields
        ]
        for pane in self.collections.values():
            fields.extend(
                (pane.entity.name, pane.entity.field(name), pane.inline_view, pane)
                for name in pane.editor_fields
            )
        return [
            item
            for item in fields
            if item[1].metadata["type"] == "reference" and item[1].target_entity
        ]

    def _load_reference_options(self) -> None:
        for owner_name, field, view, pane in self._reference_fields():
            # Options are cached per edge, not per target: two references to
            # one entity may narrow differently, and the edge is what the
            # service resolves the declared lookup filter from.
            edge = (owner_name, field.name)
            if edge in self._reference_options:
                continue
            if self._reference_editor(field.name, view) == "lookup":
                continue
            options = self._query_options(edge, field, pane)
            if options is not None:
                self._reference_options[edge] = options

    def _query_options(
        self,
        edge: tuple[str, str],
        field: NormalizedField,
        pane: _CollectionPane | None,
    ) -> tuple[tuple[str, Any], ...] | None:
        assert field.target_entity is not None
        this = self._this_values(field, pane)
        try:
            page = self.records.query_page(
                field.target_entity,
                QuerySpec(limit=500, lookup_source=edge, lookup_this=this),
                self.context,
            )
        except (TideRuntimeError, ValueError):
            return None
        self._reference_asked[edge] = this
        target = self.model.entity(field.target_entity)
        key = _primary_key(target)
        known = self._reference_records.setdefault(field.target_entity, {})
        for record in page.records:
            known.setdefault(record[key], record)
        return tuple(
            (_record_title(target, record), record[key]) for record in page.records
        )

    def _this_values(
        self, field: NormalizedField, pane: _CollectionPane | None
    ) -> tuple[tuple[str, Any], ...]:
        """What a picker hands over of the record its filter reads.

        The record's own value of each ``$this`` path's first field -- the
        server walks on from there -- except that a line's path through its
        owner reads the owner as this form holds it, unsaved edits
        included, so a new course's seats are offered by the type chosen.
        """

        paths = tuple(field.metadata.get("lookup_this") or ())
        if not paths:
            return ()
        inverse = (
            self.entity.field(pane.name).metadata.get("inverse")
            if pane is not None
            else None
        )
        handed: dict[str, Any] = {}
        for path in paths:
            parts = path.split(".")
            if pane is not None and parts[0] == inverse and len(parts) > 1:
                handed[".".join(parts[:2])] = self._form_value(parts[1])
            elif pane is not None:
                handed[parts[0]] = self._line_value_in_hand(pane, parts[0])
            else:
                handed[parts[0]] = self._form_value(parts[0])
        return tuple(sorted(handed.items()))

    def _form_value(self, name: str) -> Any:
        editor = self._editors.get(name)
        if editor is not None:
            return _editor_value(self.entity.field(name), editor)
        return self.session.values.get(name)

    def _line_value_in_hand(self, pane: _CollectionPane, name: str) -> Any:
        if pane.selected is None:
            return None
        editor = pane.editors.get(name)
        if editor is not None:
            return _editor_value(pane.entity.field(name), editor)
        return pane.lines[pane.selected].get(name)

    def _refresh_dependent_options(self) -> None:
        """Ask again the choices that read the record, where it changed.

        The value in an editor is kept offerable even when it no longer
        fits: the save is what refuses it, and a Select refuses a value
        outside its options by taking the screen down.
        """

        if self._refreshing_options:
            return
        self._refreshing_options = True
        try:
            for owner_name, field, view, pane in self._reference_fields():
                if not field.metadata.get("lookup_this"):
                    continue
                if self._reference_editor(field.name, view) == "lookup":
                    continue
                editors = self._editors if pane is None else pane.editors
                editor = editors.get(field.name)
                if not isinstance(editor, Select):
                    continue
                edge = (owner_name, field.name)
                if self._reference_asked.get(edge) == self._this_values(field, pane):
                    continue
                options = self._query_options(edge, field, pane)
                if options is None:
                    continue
                self._reference_options[edge] = options
                value = _editor_value(field, editor)
                if value is not None and all(
                    offered != value for _label, offered in options
                ):
                    options = (
                        *options,
                        (self._reference_display(field, value), value),
                    )
                editor.set_options(options)
                editor.value = value if value is not None else Select.NULL
        finally:
            self._refreshing_options = False

    def _open_lookup(self, editor: LookupField) -> None:
        prefix, collection, field_name = _editor_identity(editor.id)
        pane = self.collections.get(collection or "") if prefix == "line" else None
        if prefix == "line" and pane is None:
            return
        if pane is not None:
            self._activate_pane(pane.name)
            if pane.selected is None:
                self._set_message(
                    "Add or select a line before choosing a lookup value."
                )
                return
        entity = self.entity if pane is None else pane.entity
        view = self.view if pane is None else pane.inline_view
        field = entity.field(field_name)
        lookup_name = self._reference_lookup_view(field, view)
        if lookup_name is None or lookup_name not in self.model.views:
            self._set_message(
                f"No lookup view is configured for {_field_label(field)}."
            )
            return

        self.app.push_screen(
            LookupScreen(
                self.model,
                self.records,
                self.actions,
                self.context,
                self.model.views[lookup_name],
                create_view=self._reference_create_view(field.name, view),
                source=(entity.name, field.name),
                this=self._this_values(field, pane),
            ),
            lambda result: self._lookup_selected(editor, field, pane, result),
        )

    def _lookup_selected(
        self,
        editor: LookupField,
        field: NormalizedField,
        pane: _CollectionPane | None,
        selected: dict[str, Any] | None,
    ) -> None:
        if selected is None or field.target_entity is None:
            return
        if pane is not None and pane.selected is None:
            return
        target = self.model.entity(field.target_entity)
        identity = selected[_primary_key(target)]
        if identity is PROTECTED:
            self._set_message("That record cannot be chosen: its key is not readable.")
            return
        editor.set_selection(identity, _record_title(target, selected))
        self._ask_change_rules(editor.id)
        self._refresh_dependent_options()
        self._set_message(f"{_record_title(target, selected)} selected.")

    def _note_rule_values(self, pane: _CollectionPane | None) -> None:
        """Take what the editors hold now as what the change rules have seen."""

        entity = self.entity if pane is None else pane.entity
        editors = self._editors if pane is None else pane.editors
        for name, editor in editors.items():
            if sets_off_change_rule(entity, name):
                self._rule_seen[(None if pane is None else pane.name, name)] = (
                    _editor_value(entity.field(name), editor)
                )

    def _ask_change_rules(self, widget_id: str | None) -> None:
        """Ask the server what else changes, now a field a rule watches did.

        Only the editors' values travel, beside the record's key: the server
        lays them over the stored record -- or over what a new one starts
        with -- and answers the fields its rules set, which land in their
        editors. The save works the same rules out again, so a field the
        form does not show is the save's to fill.
        """

        prefix, collection, field_name = _editor_identity(widget_id)
        pane = self.collections.get(collection or "") if prefix == "line" else None
        if prefix not in {"field", "line"} or (prefix == "line" and pane is None):
            return
        if pane is not None and pane.selected is None:
            return
        entity = self.entity if pane is None else pane.entity
        editors = self._editors if pane is None else pane.editors
        editor = editors.get(field_name)
        if editor is None or not sets_off_change_rule(entity, field_name):
            return
        field = entity.field(field_name)
        value = _editor_value(field, editor)
        key = (None if pane is None else pane.name, field_name)
        # Opening the record and selecting a line note every watched field,
        # so what was loaded -- or what the rules set -- is never a change.
        if key in self._rule_seen and self._rule_seen[key] == value:
            return
        self._rule_seen[key] = value
        if not _parsed(field, value):
            return
        line: dict[str, Any] | None = None
        if pane is not None and pane.selected is not None:
            line = _editor_draft(pane.entity, pane.editors)
            line_key = _primary_key(pane.entity)
            stored_key = pane.lines[pane.selected].get(line_key)
            if stored_key is not None:
                line[line_key] = stored_key
        try:
            changed = self.records.preview_change(
                self.entity.name,
                field_name,
                _editor_draft(self.entity, self._editors),
                self.context,
                identity=None if self.session.is_new else self.session.identity,
                collection=None if pane is None else pane.name,
                line=line,
            )
        except TideRuntimeError as error:
            self._show_error(error, prefix="Working out the change failed")
            return
        for name, new_value in changed.items():
            target_editor = editors.get(name)
            if target_editor is None:
                continue
            if sets_off_change_rule(entity, name):
                self._rule_seen[(key[0], name)] = new_value
            self._set_editor_value(entity.field(name), target_editor, new_value)
        if changed:
            self._refresh_dependent_options()

    def _set_editor_value(
        self,
        field: NormalizedField,
        editor: Editor,
        value: Any,
        *,
        display: str | None = None,
    ) -> None:
        if isinstance(editor, Select):
            editor.value = value if value is not None else Select.NULL
        elif isinstance(editor, LookupField):
            editor.set_selection(
                value,
                display
                if display is not None
                else self._reference_display(field, value),
            )
        else:
            editor.value = _input_text(field, value)

    def _reference_editor(self, field_name: str, view: ResolvedView) -> str:
        configuration = self._reference_configuration(field_name, view)
        return str(configuration.get("editor", "select"))

    def _reference_lookup_view(
        self,
        field: NormalizedField,
        view: ResolvedView,
    ) -> str | None:
        configuration = self._reference_configuration(field.name, view)
        value = configuration.get("lookup_view", field.metadata.get("lookup_view"))
        return str(value) if value else None

    def _reference_create_view(
        self,
        field_name: str,
        view: ResolvedView,
    ) -> ResolvedView | None:
        configuration = self._reference_configuration(field_name, view)
        if configuration.get("allow_create") is not True:
            return None
        create_name = configuration.get("create_view")
        return self.model.views.get(str(create_name)) if create_name else None

    def _reference_configuration(
        self,
        field_name: str,
        view: ResolvedView,
    ) -> Mapping[str, Any]:
        configuration = view.data.get("fields", {}).get(field_name, {})
        return configuration if isinstance(configuration, Mapping) else {}

    def _reference_display(self, field: NormalizedField, value: Any) -> str:
        if value is None or value is PROTECTED or not field.target_entity:
            return ""
        related = self._reference_records.get(field.target_entity, {}).get(value)
        if related is None:
            try:
                related = self.records.get(field.target_entity, value, self.context)
            except TideRuntimeError:
                return "Protected"
            self._reference_records.setdefault(field.target_entity, {})[value] = (
                related
            )
        return _record_title(self.model.entity(field.target_entity), related)

    def _field_is_editable(
        self,
        entity: NormalizedEntity,
        field: NormalizedField,
        original: Mapping[str, Any],
    ) -> bool:
        metadata = field.metadata
        # The one spelling of what a caller may set -- the REST inputs, the
        # web's `writable` and the service's mass-assignment gate read it
        # too. A copy here once forgot computed fields and gave them editors.
        if not field_is_writable(field, "create" if self.session.is_new else "update"):
            return False
        if metadata["type"] == "file":
            # The terminal reads documents and does not move them: choosing
            # a file to upload wants a file picker, and typing an attachment
            # key into a text box is not the same feature wearing a smaller
            # coat. It shows what is attached and leaves changing it to a
            # surface that can offer the choice.
            return False
        if not self.records.security.can_write_field(
            entity.name,
            field.name,
            self.context,
        ):
            return False
        return not _field_is_immutable(
            field,
            self._judged(original) if entity is self.entity else original,
            self.appearance,
        )

    def _judged(self, values: Mapping[str, Any]) -> Mapping[str, Any]:
        """``values`` as this record's conditions read them, worked out once.

        A session holds what is stored. The locks, the appearance and the
        actions read what a read shows -- the virtual calculated fields --
        and the rows they walk to, read as this principal reads them:
        what REST judges the record by, so the form offers what the
        browser offers.
        """

        for held, judged in self._judgements:
            if held is values:
                return judged
        judged = self._condition_values(values)
        self._judgements.append((values, judged))
        return judged

    def _condition_values(self, values: Mapping[str, Any]) -> Mapping[str, Any]:
        base = dict(values)
        if self._conditions_read_virtuals and not self.session.is_new:
            projected = self._projected_record()
            for name in self._virtual_fields:
                base.setdefault(name, projected.get(name))
        (judged,) = self.records.state_values(
            self.entity.name, (base,), self.context
        )
        return judged

    def _calculated_values(self) -> dict[str, Any]:
        """Return the virtual calculated values this form shows.

        A session holds what is stored -- what a commit writes and what its
        audit compares against -- and a virtual calculated field has no
        column, so a session opened in-process carries none. One opened over
        REST does, because GET projects them. The projected record is read
        once, and only when the session lacks a value the form shows.
        """

        if self.session.is_new:
            return {}
        missing = [
            name
            for name in self.scalar_fields
            if _is_virtual_calculated(self.entity.field(name))
            and name not in self.session.values
        ]
        if not missing:
            return {}
        projected = self._projected_record()
        return {name: projected.get(name) for name in missing}

    def _calculated_line_values(
        self, pane: _CollectionPane
    ) -> dict[Any, dict[str, Any]]:
        """Return the virtual calculated values of a pane's stored lines.

        The same gap as the record's own, one level down: the grid shows a
        column the stored lines do not hold. They come from the one projected
        read, keyed by line, and stay out of the lines themselves -- what Save
        sends. A line added or changed here shows the server's answer for it
        until Save, as the record's calculated fields do.
        """

        if self.session.is_new or pane.protected:
            return {}
        missing = [
            name
            for name in pane.line_fields
            if _is_virtual_calculated(pane.entity.field(name))
            and any(name not in line for line in pane.lines)
        ]
        if not missing:
            return {}
        lines = self._projected_record().get(pane.name)
        if not isinstance(lines, (list, tuple)):
            return {}
        key = _primary_key(pane.entity)
        return {
            line[key]: {name: line.get(name) for name in missing}
            for line in lines
            if isinstance(line, Mapping) and line.get(key) not in {None, PROTECTED}
        }

    def _projected_record(self) -> Mapping[str, Any]:
        """Read the record as its surfaces show it, once per form."""

        if self._projected is None:
            self._projected = self.records.get(
                self.entity.name, self.session.identity, self.context
            )
        return self._projected

    def _line_value(
        self, pane: _CollectionPane, line: Mapping[str, Any], field_name: str
    ) -> Any:
        if field_name in line:
            return line[field_name]
        return pane.calculated.get(line.get(_primary_key(pane.entity)), {}).get(
            field_name
        )

    def _line_field_is_editable(
        self,
        entity: NormalizedEntity,
        field: NormalizedField,
        inverse: str | None,
    ) -> bool:
        # The rule the web's line editors read, then the field policies for
        # this principal -- the record form checks the same two.
        if not line_field_is_editable(field, inverse=inverse):
            return False
        if field.metadata["type"] == "file":
            # As on the record form: the terminal moves no documents.
            return False
        security = self.records.security
        return security.can_read_field(
            entity.name, field.name, self.context
        ) and security.can_write_field(entity.name, field.name, self.context)

    def _pane_is_editable(self, pane: _CollectionPane | None) -> bool:
        if pane is None or pane.protected:
            return False
        return self._field_is_editable(
            self.entity,
            self.entity.field(pane.name),
            self.session.original,
        )

    def _reference_title(self, target_entity: str, identity: Any) -> str:
        """Name the record a reference points at, reading it if need be."""

        related = self._reference_records.get(target_entity, {}).get(identity)
        if related is not None:
            return _record_title(self.model.entity(target_entity), related)
        try:
            related = self.records.get(target_entity, identity, self.context)
        except TideRuntimeError:
            return "Protected"
        return _record_title(self.model.entity(target_entity), related)

    def _format_value(self, field: NormalizedField, value: Any) -> str:
        if value is PROTECTED:
            return "Protected"
        if value is None:
            return ""
        if field.metadata["type"] == "reference" and field.target_entity:
            return self._reference_title(field.target_entity, value)
        if is_remote_file(field):
            # Described by the record itself, where this is its own field;
            # a line in a collection is shown as holding one.
            described = (
                remote_file_projection(field, self.session.values)
                if self.entity.fields.get(field.name) is field
                else None
            )
            return str(described["filename"]) if described else "Attached"
        if field.metadata["type"] == "file":
            # The name, never the key: a 36-character uuid on the screen
            # teaches whoever reads it that the key is the thing, and it is
            # not -- it is where the framework put the document.
            attachments = getattr(self.records, "attachments", None)
            projection = (
                attachments.projections_for([value]).get(str(value))
                if attachments is not None
                else None
            )
            return str(projection["filename"]) if projection else "Attached"
        if isinstance(value, datetime):
            return value.astimezone().strftime("%d.%m.%Y %H:%M")
        if isinstance(value, date):
            return value.strftime("%d.%m.%Y")
        if isinstance(value, time):
            return display_time(value)
        if isinstance(value, timedelta):
            return display_duration(value)
        if isinstance(value, Decimal) and field.metadata.get("format") == "money":
            return f"{value:,.2f}"
        caption = value_caption(field.metadata, value)
        if caption is not None:
            return caption
        if field.metadata["type"] == "choice":
            return value_label(value)
        return str(value)

    def _action_values(self) -> dict[str, Any]:
        """Return the draft an action condition is evaluated against."""

        values = deepcopy(self.session.values)
        for pane in self.collections.values():
            values[pane.name] = deepcopy(pane.lines)
        return values

    def _update_actions(self) -> None:
        editable = bool(self._editors) or any(
            self._pane_is_editable(pane) for pane in self.collections.values()
        )
        save_buttons = list(self.query("#save-form"))
        if save_buttons:
            save_buttons[0].disabled = not editable
        draft: Mapping[str, Any] | None = None
        for action_name, action in self.entity.actions.items():
            action_buttons = list(
                self.query(f"#{_record_action_button_id(action_name)}")
            )
            if not action_buttons:
                continue
            can_execute = self.records.security.can_execute_action(
                action,
                self.context,
            )
            if draft is None:
                draft = self._condition_values(self._action_values())
            state = _action_state(action, draft)
            action_buttons[0].disabled = not (can_execute and state.enabled)
            action_buttons[0].display = state.visible
        pane = self._active_pane
        if pane is not None:
            pane_editable = self._pane_is_editable(pane)
            for action_name in self._line_action_union():
                buttons = list(
                    self.query(f"#{_collection_action_button_id(action_name)}")
                )
                if not buttons:
                    continue
                # The bar holds every collection's actions; only the active
                # pane's declared ones are shown, in its stead.
                buttons[0].display = action_name in pane.action_order
                buttons[0].disabled = not pane_editable or (
                    action_name in {"apply", "remove"} and pane.selected is None
                )

    def _offer_warnings(
        self,
        error: ValidationFailed,
        acknowledged: frozenset[str],
        retry: "Callable[[frozenset[str]], None]",
    ) -> None:
        """Weigh a warning-only refusal; anything harder is shown as ever.

        Confirming reruns the same door with every raised warning
        acknowledged on top of what this attempt already carried -- an
        action's pre-save and its own commit can each gate, so the set
        accumulates across the retries.
        """

        issues = error.issues
        if not issues or any(issue.severity != "warning" for issue in issues):
            self._show_validation(error)
            return
        combined = acknowledged | {issue.rule for issue in issues}

        def decided(confirmed: bool | None) -> None:
            if confirmed:
                retry(combined)

        self.app.push_screen(
            WarningsScreen(tuple(issue.message for issue in issues)),
            decided,
        )

    def _speak_notices(self, notices: tuple[ValidationIssue, ...]) -> None:
        # Only the info severities: the person just confirmed the warnings,
        # and reading them back would be the dialog repeating itself.
        for notice in notices:
            if notice.severity == "info":
                self.notify(notice.message, severity="information")

    def _show_validation(self, error: ValidationFailed) -> None:
        messages = "; ".join(issue.message for issue in error.issues)
        self._set_message(f"Validation failed: {messages}")

    def _show_error(self, error: Exception, *, prefix: str = "Unable to save") -> None:
        self._set_message(f"{prefix}: {error}")

    def _open_conflict_review(self) -> None:
        try:
            current = self.records.get(
                self.entity.name,
                self.session.identity,
                self.context,
            )
        except TideRuntimeError as error:
            self._show_error(error, prefix="Unable to inspect the current record")
            return
        draft = deepcopy(self.session.values)
        conflict = compare_record_conflict(
            self.session.original,
            current,
            draft,
            fields=(
                field_name
                for field_name in (*self.scalar_fields, *self.collections)
                if self._field_is_editable(
                    self.entity,
                    self.entity.field(field_name),
                    self.session.original,
                )
            ),
        )
        self._pending_conflict = conflict
        self._pending_conflict_draft = draft
        self.app.push_screen(
            ConflictReviewScreen(
                conflict,
                field_label=lambda name: _field_label(self.entity.field(name)),
                format_value=self._format_conflict_value,
            ),
            self._conflict_review_closed,
        )

    def _conflict_review_closed(self, result: ConflictReviewResult | None) -> None:
        draft = self._pending_conflict_draft
        self._pending_conflict = None
        self._pending_conflict_draft = None
        if result is None or result.choice is ConflictChoice.KEEP_EDITING:
            self._set_message(
                "Your draft remains open and unsaved. Reload or rebase before saving."
            )
            return
        try:
            fresh = self.records.begin_edit(
                self.entity.name,
                self.session.identity,
                self.context,
            )
        except TideRuntimeError as error:
            self._show_error(error, prefix="Unable to reload the current record")
            return
        if (
            result.choice is ConflictChoice.REBASE
            and result.resolution is not None
            and draft is not None
        ):
            retained: list[str] = []
            dropped: list[str] = []
            for field_name in result.resolution.draft_fields:
                field = self.entity.field(field_name)
                if self._field_is_editable(self.entity, field, fresh.original):
                    fresh.set(field_name, deepcopy(draft.get(field_name)))
                    retained.append(field_name)
                else:
                    dropped.append(field_name)
            if retained:
                message = (
                    "Current data reloaded; non-conflicting draft fields were "
                    "retained. Review and save again."
                )
            else:
                message = "Current data reloaded; no draft fields could be retained."
            if dropped:
                message += (
                    " Workflow rules now lock: "
                    + ", ".join(_field_label(self.entity.field(name)) for name in dropped)
                    + "."
                )
        else:
            message = "Current data reloaded; the stale draft was discarded."
        self.dismiss(ReopenRecordEdit(fresh, message))

    def _format_conflict_value(self, field_name: str, value: object) -> str:
        if isinstance(value, (list, tuple)):
            suffix = "item" if len(value) == 1 else "items"
            return f"{len(value)} {suffix}"
        if isinstance(value, Mapping):
            return "Record"
        return self._format_value(self.entity.field(field_name), value)

    def _set_message(self, message: str) -> None:
        self.query_one("#form-message", Static).update(message)

    def _recover_after_failed_post(self, saved: bool) -> None:
        if not saved:
            return
        try:
            self.session = self.records.begin_edit(
                self.entity.name,
                self.session.identity,
                self.context,
            )
        except TideRuntimeError:
            return



_action_state = action_state
_field_is_immutable = field_is_immutable

def _field_is_hidden(view: ResolvedView, name: str) -> bool:
    return view_field_hidden(view, name)


def _record_action_order(
    view: ResolvedView,
    entity: NormalizedEntity,
) -> tuple[str, ...]:
    configured = tuple(str(name) for name in view.data.get("actions", ()))
    if configured:
        return configured
    return ("cancel", "save", *entity.actions)


def _collection_action_order(
    view: ResolvedView,
    collection_name: str | None,
) -> tuple[str, ...]:
    if collection_name is None:
        return ()
    for section in view.data.get("layout", ()):
        if not isinstance(section, Mapping):
            continue
        if str(section.get("collection")) != collection_name:
            continue
        configured = tuple(str(name) for name in section.get("actions", ()))
        return configured or ("add", "apply", "remove")
    return ("add", "apply", "remove")


def _record_action_button_id(action_name: str) -> str:
    if action_name == "post":
        return "post-record"
    return "record-action-" + action_name.replace("_", "-")


def _collection_action_button_id(action_name: str) -> str:
    return {
        "add": "add-line",
        "apply": "apply-line",
        "remove": "remove-line",
    }[action_name]


def _collection_action_button(action_name: str) -> Button:
    label, variant = {
        "add": ("Add line", "default"),
        "apply": ("Apply line", "primary"),
        "remove": ("Remove line", "warning"),
    }[action_name]
    return Button(
        label,
        id=_collection_action_button_id(action_name),
        variant=variant,
    )


def _inline_editor_columns(
    view: ResolvedView,
    entity: NormalizedEntity,
    table_fields: tuple[str, ...],
    editable: Callable[[NormalizedField], bool],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    candidates = tuple(
        name
        for name in table_fields
        if name in entity.fields
        and editable(entity.field(name))
        and not view.data.get("fields", {}).get(name, {}).get("hidden", False)
    )
    rows: list[tuple[str, ...]] = []
    for section in form_layout_sections(view, entity):
        if section.kind != "group":
            continue
        for layout_row in section.rows:
            row = tuple(name for name in layout_row if name in candidates)
            if row:
                rows.append(row)
    if not rows:
        return _field_columns(candidates)
    return (
        tuple(row[0] for row in rows),
        tuple(row[1] for row in rows if len(row) > 1),
    )


def _is_virtual_calculated(field: NormalizedField) -> bool:
    computed = field.metadata.get("computed") or {}
    return computed.get("materialization") == "virtual"


def _field_columns(
    field_names: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Keep the visual rows while composing focusable fields column-first."""

    return field_names[::2], field_names[1::2]


def _layout_columns(
    rows: tuple[tuple[str, ...], ...],
) -> tuple[tuple[str, ...], ...]:
    """Transpose semantic visual rows into column-first widget containers."""

    column_count = max((len(row) for row in rows), default=0)
    return tuple(
        tuple(row[index] for row in rows if len(row) > index)
        for index in range(column_count)
    )


def _editor_identity(widget_id: str | None) -> tuple[str, str | None, str]:
    """Split an editor id into (prefix, collection, field).

    Record editors are `field-{name}`; line editors are
    `line-{collection}--{name}`, with the double dash as the separator a
    snake_case field name can never contain.
    """

    value = widget_id or ""
    if value.startswith("field-"):
        return "field", None, value.removeprefix("field-")
    if value.startswith("line-"):
        collection, separator, field_name = value.removeprefix("line-").partition(
            "--"
        )
        if separator and collection and field_name:
            return "line", collection, field_name
    raise ValueError(f"unknown form editor id {value!r}")


def _collection_panes(
    model: ApplicationModel,
    view: ResolvedView,
    entity: NormalizedEntity,
    sections: tuple[FormLayoutSection, ...],
    session: RecordSession,
    *,
    editable_line_field: Callable[
        [NormalizedEntity, NormalizedField, str | None], bool
    ],
) -> dict[str, _CollectionPane]:
    """Resolve one pane per collection section that names an inline view.

    A section without a resolvable `inline_edit` view is skipped -- the rule
    that used to apply to everything after the first collection now applies
    uniformly, and only to declarations that genuinely cannot be edited.
    ``editable_line_field`` is the screen's, because a line's editors depend
    on who is editing, not only on the model.
    """

    panes: dict[str, _CollectionPane] = {}
    for section in sections:
        name = section.collection
        if section.kind != "collection" or not name or name in panes:
            continue
        if not section.inline_view:
            continue
        inline = model.views.get(section.inline_view)
        if inline is None or inline.kind != "inline_edit":
            continue
        target_name = entity.field(name).target_entity
        if target_name is None:
            continue
        target = model.entity(target_name)
        line_fields = browse_columns(inline, target)
        inverse = entity.field(name).metadata.get("inverse")
        editor_columns = _inline_editor_columns(
            inline,
            target,
            line_fields,
            lambda field, target=target, inverse=inverse: editable_line_field(
                target, field, inverse
            ),
        )
        source_lines = session.values.get(name, [])
        panes[name] = _CollectionPane(
            name=name,
            entity=target,
            inline_view=inline,
            action_order=_collection_action_order(view, name),
            line_fields=line_fields,
            editor_columns=editor_columns,
            editor_fields=tuple(
                field_name
                for column in editor_columns
                for field_name in column
            ),
            lines=(
                deepcopy(list(source_lines))
                if isinstance(source_lines, (list, tuple))
                else []
            ),
            protected=source_lines is PROTECTED,
        )
    return panes


def _related_panes(
    model: ApplicationModel,
    entity: NormalizedEntity,
    sections: tuple[FormLayoutSection, ...],
    session: RecordSession,
    records: RecordsService,
    context: RequestContext,
) -> dict[str, _RelatedPane]:
    """Resolve one list per section over an associated collection.

    The compiler has already insisted such a section names a browse of the
    collection's target. What is left is whether there is anything to list
    and whether this principal may ask: a record not yet saved has no
    identity to name, and the related edge is refused without the
    collection field's read or the target's list -- so the screen offers no
    list exactly where the web's manifest withholds one.
    """

    panes: dict[str, _RelatedPane] = {}
    if session.is_new:
        return panes
    security = records.security
    for section in sections:
        name = section.collection
        if section.kind != "collection" or not name or name in panes:
            continue
        field = entity.field(name)
        if not collection_is_associated(field) or field.target_entity is None:
            continue
        browse = model.views.get(section.inline_view or "")
        if (
            browse is None
            or browse.kind != "browse"
            or browse.entity != field.target_entity
        ):
            continue
        target = model.entity(field.target_entity)
        if not security.can_read_field(
            entity.name, name, context
        ) or not security.can_access_entity(target, "list", context):
            continue
        inverse = field.metadata.get("inverse")
        # The browse's columns this principal may read, less the one that
        # names the record the list is shown inside.
        columns = tuple(
            column
            for column in browse_columns(browse, target)
            if column != inverse
            and security.can_read_field(target.name, column, context)
        )
        if not columns:
            continue
        panes[name] = _RelatedPane(
            name=name,
            label=_field_label(field),
            entity=target,
            columns=columns,
            page_size=browse_page_size(browse),
        )
    return panes


def select_form_view(
    model: ApplicationModel,
    entity_name: str,
) -> ResolvedView | None:
    return next(
        (
            view
            for view in model.views.values()
            if view.kind == "form" and view.entity == entity_name
        ),
        None,
    )


def _editor_value(field: NormalizedField, editor: Editor) -> Any:
    if isinstance(editor, Select):
        return None if editor.value is Select.NULL else editor.value
    if isinstance(editor, LookupField):
        return editor.value
    return parse_editor_text(field, editor.value)


_TYPED_FIELDS = frozenset(
    {"date", "datetime", "time", "duration", "integer", "decimal", "uuid"}
)


def _parsed(field: NormalizedField, value: Any) -> bool:
    """Whether a typed editor's value means something yet.

    A value that does not parse stays the text it was; the save names it,
    and nothing is worked out from it before then.
    """

    return not (isinstance(value, str) and field.metadata["type"] in _TYPED_FIELDS)


def _editor_draft(
    entity: NormalizedEntity, editors: Mapping[str, Editor]
) -> dict[str, Any]:
    """What a form's editors hold, as far as it parses."""

    draft: dict[str, Any] = {}
    for name, editor in editors.items():
        field = entity.field(name)
        value = _editor_value(field, editor)
        if _parsed(field, value):
            draft[name] = value
    return draft


def parse_editor_text(field: NormalizedField, raw: str) -> Any:
    """Best-effort typed parse of a text editor's value.

    The one spelling of "what does this typed string mean for this field",
    shared by the record form and the mass-update dialog. A value that does
    not parse stays a string so the owning service refuses it with a
    field-addressable issue instead of the terminal guessing.
    """

    text = raw.strip()
    if text == "" and not field.metadata.get("required"):
        return None
    field_type = field.metadata["type"]
    try:
        if field_type == "date":
            parsed = _parse_date(text)
            return parsed if parsed is not None else text
        if field_type == "datetime":
            return datetime.fromisoformat(text)
        if field_type == "time":
            return parse_time(text)
        if field_type == "duration":
            return parse_duration(text)
        if field_type == "integer":
            return int(text)
        if field_type == "decimal":
            return Decimal(text.replace(",", "."))
        if field_type == "uuid":
            return UUID(text)
    except ValueError:
        return text
    except InvalidOperation:
        return text
    return text


_preview_computed_fields = preview_computed_fields


def _input_text(field: NormalizedField, value: Any) -> str:
    if value is None or value is PROTECTED:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return (
            _format_date(value)
            if field.metadata.get("format") == "local_date"
            else value.isoformat()
        )
    if isinstance(value, time):
        return display_time(value)
    if isinstance(value, timedelta):
        return display_duration(value)
    return str(value)


def _parse_date(value: str) -> date | None:
    candidate = value.strip()
    for parser in (
        date.fromisoformat,
        lambda source: datetime.strptime(source, "%d.%m.%Y").date(),
        lambda source: datetime.strptime(source, "%d/%m/%Y").date(),
    ):
        try:
            return parser(candidate)
        except ValueError:
            continue
    return None


def _format_date(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def _primary_key(entity: NormalizedEntity) -> str:
    return entity.primary_key.name


_field_label = field_label
_record_label = record_label
_record_title = record_display
