"""Renderer-neutral helpers for compiled browse-view query metadata."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Literal, Mapping

from tide.compiler.expressions import EVALUATION_ERRORS, evaluate_expression
from tide.labels import humanize as _humanize
from tide.compiler.normalized import (
    collection_is_owned,
    ApplicationModel,
    NavigationGroup,
    NavigationItem,
    NormalizedEntity,
    NormalizedField,
    ResolvedView,
)
from tide.appearance import (
    EMPHASIS_VALUES as EMPHASIS_VALUES,
    GuardedConditionValues,
    RecordAppearance as RecordAppearance,
    record_appearance as record_appearance,
)
from tide.display import (
    display_fields as display_fields,
    display_value as display_value,
    record_display as record_display,
)


@dataclass(frozen=True, slots=True)
class BrowseNamedFilter:
    """One named filter a compiled browse view declares.

    Only what a renderer shows. The criteria is an expression the records
    service applies when a query names the filter; no renderer reads it.
    """

    name: str
    label: str


@dataclass(frozen=True, slots=True)
class FormLayoutSection:
    """One portable form section resolved for every presentation adapter."""

    index: int
    kind: Literal["group", "collection"]
    label: str
    rows: tuple[tuple[str, ...], ...] = ()
    collection: str | None = None
    inline_view: str | None = None
    actions: tuple[str, ...] = ()
    tab: str | None = None
    align: str | None = None
    configuration: Mapping[str, Any] | None = None

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(name for row in self.rows for name in row)


def application_navigation(
    model: ApplicationModel,
    accessible_views: Iterable[str] | None = None,
    *,
    include_views: Iterable[str] = (),
) -> tuple[NavigationGroup, ...]:
    """Resolve capability-filtered application navigation for every renderer.

    Security remains the caller's responsibility: adapters pass only browse
    views for which the current principal has list capability.
    """

    browse_names = tuple(
        view.name for view in model.views.values() if view.kind == "browse"
    )
    allowed = (
        set(browse_names)
        if accessible_views is None
        else set(accessible_views) & set(browse_names)
    )
    if model.navigation:
        groups = [
            NavigationGroup(
                label=group.label,
                items=tuple(item for item in group.items if item.view in allowed),
            )
            for group in model.navigation
        ]
        groups = [group for group in groups if group.items]
    else:
        groups = [
            NavigationGroup(
                label="Application",
                items=tuple(
                    NavigationItem(
                        view=name,
                        label=model.entity(model.views[name].entity).label,
                    )
                    for name in browse_names
                    if name in allowed
                ),
            )
        ]
        groups = [group for group in groups if group.items]

    included = {item.view for group in groups for item in group.items}
    extras = tuple(
        NavigationItem(
            view=name,
            label=model.entity(model.views[name].entity).label,
        )
        for name in include_views
        if name in allowed and name not in included
    )
    if extras:
        other_index = next(
            (
                index
                for index, group in enumerate(groups)
                if group.label.casefold() == "other"
            ),
            None,
        )
        if other_index is None:
            groups.append(NavigationGroup(label="Other", items=extras))
        else:
            group = groups[other_index]
            groups[other_index] = NavigationGroup(
                label=group.label,
                items=(*group.items, *extras),
            )
    return tuple(groups)


def form_layout_sections(
    view: ResolvedView,
    entity: NormalizedEntity,
) -> tuple[FormLayoutSection, ...]:
    """Resolve the semantic form layout shared by TUI, Qt, and future Web UI."""

    sections: list[FormLayoutSection] = []
    for index, raw in enumerate(view.data.get("layout", ())):
        if not isinstance(raw, Mapping):
            continue
        tab = str(raw["tab"]) if raw.get("tab") else None
        collection = raw.get("collection")
        if collection:
            name = str(collection)
            if (
                name in entity.fields
                and entity.field(name).metadata["type"] == "collection"
                and not view_field_hidden(view, name)
            ):
                sections.append(
                    FormLayoutSection(
                        index=index,
                        kind="collection",
                        label=field_label(entity.field(name)),
                        collection=name,
                        inline_view=(
                            str(raw["view"]) if raw.get("view") else None
                        ),
                        actions=tuple(str(item) for item in raw.get("actions", ())),
                        tab=tab,
                        configuration=raw,
                    )
                )
            continue

        rows = tuple(
            tuple(
                name
                for item in row
                if (name := str(item)) in entity.fields
                and entity.field(name).metadata["type"] != "collection"
                and not view_field_hidden(view, name)
            )
            for row in raw.get("rows", ())
        )
        visible_rows = tuple(row for row in rows if row)
        if visible_rows:
            sections.append(
                FormLayoutSection(
                    index=index,
                    kind="group",
                    label=str(raw.get("group") or entity.label),
                    rows=visible_rows,
                    tab=tab,
                    align=str(raw["align"]) if raw.get("align") else None,
                    configuration=raw,
                )
            )
    settings = view.data.get("settings", {})
    if (
        isinstance(settings, Mapping)
        and settings.get("compact_groups") is True
    ):
        return _compact_form_groups(tuple(sections))
    return tuple(sections)


def form_layout_tabs(
    sections: tuple[FormLayoutSection, ...],
) -> tuple[tuple[str, tuple[FormLayoutSection, ...]], ...]:
    """Group portable sections into ordered tabs when any tab is declared."""

    if not any(section.tab for section in sections):
        return ()
    grouped: dict[str, list[FormLayoutSection]] = {}
    for section in sections:
        grouped.setdefault(section.tab or "General", []).append(section)
    return tuple((label, tuple(items)) for label, items in grouped.items())


def view_field_hidden(view: ResolvedView, name: str) -> bool:
    """Return the shared compiled visibility flag for one view field."""

    fields = view.data.get("fields", {})
    configuration = fields.get(name) if isinstance(fields, Mapping) else None
    return bool(
        isinstance(configuration, Mapping)
        and configuration.get("hidden", False)
    )


def browse_page_size(view: ResolvedView) -> int:
    """How many rows one page of a browse asks for.

    The view's own setting, which the compiler always fills: the browse
    itself and every related list drawn from it page alike, so a list of a
    customer's invoices pages as the invoice list does.
    """

    return int(view.data.get("settings", {}).get("page_size", 50))


def browse_columns(
    view: ResolvedView,
    entity: NormalizedEntity,
) -> tuple[str, ...]:
    """Return the portable visible column order for a compiled browse view."""

    configured = tuple(str(name) for name in view.data.get("columns", ()))
    columns = configured or tuple(
        name
        for name, field in entity.fields.items()
        if field.metadata["type"] != "collection"
    )
    unknown = tuple(name for name in columns if name not in entity.fields)
    if unknown:
        raise ValueError(
            "browse view contains unknown columns: " + ", ".join(unknown)
        )
    return tuple(
        name for name in columns if not view_field_hidden(view, name)
    )


def preview_computed_fields(
    entity: NormalizedEntity,
    values: dict[str, Any],
) -> None:
    """Fill in stored computed fields so an editor can show them live.

    This mirrors what the service does on commit, with one deliberate
    difference: a value it cannot evaluate becomes ``None`` rather than an
    error. A preview runs while the user is still typing, so a half-entered row
    is ordinary; the commit remains the authority that rejects it.

    A dependency cycle is not tolerated. The compiler rejects those, so meeting
    one means the model is not what it claims to be, and quietly stopping would
    present a partly computed row as a finished one.
    """

    remaining = {
        name
        for name, field in entity.fields.items()
        if field.metadata.get("computed", {}).get("materialization") == "stored"
    }
    while remaining:
        progressed = False
        for field_name in tuple(remaining):
            field = entity.field(field_name)
            local_dependencies = {
                dependency.split(".", 1)[0] for dependency in field.dependencies
            }
            if local_dependencies & remaining:
                continue
            try:
                values[field_name] = evaluate_expression(
                    field.metadata["computed"]["expression"],
                    values,
                )
            except EVALUATION_ERRORS:
                values[field_name] = None
            remaining.remove(field_name)
            progressed = True
        if not progressed:
            raise RuntimeError(
                f"computed dependency cycle in {entity.name}: "
                + ", ".join(sorted(remaining))
            )


def field_label(field: NormalizedField) -> str:
    """Return the portable field label used by presentation adapters."""

    return str(field.metadata.get("label") or _humanize(field.name))


def action_label(name: str, action: Mapping[str, Any]) -> str:
    """Return the portable label for one metadata action."""

    return str(action.get("label") or _humanize(name))


def record_label(entity: NormalizedEntity, plural: str | None = None) -> str:
    """Return the label that names a single record of ``entity``.

    Entity labels are plural because they name a list, and every screen that
    names one record -- a lookup title, a delete confirmation, an inline row
    editor -- needs the singular. Seven layers each guessed it by stripping a
    trailing "s", which reads "Addres" for an entity labelled "Address" and
    leaves a non-English label plural.

    ``record_label`` in the entity metadata is the answer for any model whose
    wording the fallback below cannot reach. The fallback stays a guess, and
    is deliberately limited to the English endings it can get right.

    ``plural`` names the wording to singularise when a screen already calls
    the collection something of its own: an invoice form labels its lines
    "Lines", so its rows are a "Line" and not an "Invoice Line". A declared
    ``record_label`` still wins -- it is the one wording the author stated.
    """

    declared = entity.metadata.get("record_label")
    if declared:
        return str(declared)
    label = plural or entity.label
    if label.endswith("ies"):
        return f"{label[:-3]}y"
    if label.endswith("ss") or not label.endswith("s"):
        return label
    return label.removesuffix("s") or label


@dataclass(frozen=True, slots=True)
class ActionState:
    """Whether a renderer may show one metadata action, and offer it."""

    visible: bool
    enabled: bool


def action_state(
    action: Mapping[str, Any],
    values: Mapping[str, Any],
) -> ActionState:
    """Resolve one action's visibility and enablement against a record.

    An action is enabled only while it is visible. The two conditions routinely
    disagree -- ``visible_when: status == 'draft'`` beside ``enabled_when:
    total > 0`` -- and the Textual adapter evaluated them independently, so a
    posted invoice's hidden Post button still counted as enabled.

    A condition that cannot be evaluated hides the action. This is presentation
    predicting what the service will allow: predicting "yes" offers a button the
    commit refuses, while predicting "no" merely withholds one it would have
    accepted. Nothing here authorizes anything -- the service re-checks
    ``enabled_when`` when the action runs. A missing value is not such a
    case: ``total > 0`` over no total is unknown, which is not a yes, and
    the action shows disabled.
    """

    guarded = GuardedConditionValues(values)
    try:
        visible_when = action.get("visible_when")
        visible = not visible_when or bool(
            evaluate_expression(str(visible_when), guarded)
        )
        enabled_when = action.get("enabled_when")
        enabled = visible and (
            not enabled_when
            or bool(evaluate_expression(str(enabled_when), guarded))
        )
    except EVALUATION_ERRORS:
        return ActionState(visible=False, enabled=False)
    return ActionState(visible=visible, enabled=enabled)


def line_locks(
    entities: Mapping[str, NormalizedEntity],
    entity: NormalizedEntity,
    state: Mapping[str, Any],
) -> dict[str, dict[Any, tuple[str, ...]]]:
    """The fields each stored line's own ``immutable_when`` locks.

    By collection, then by line key, in declaration order; a line
    locking nothing is absent. ``state`` is the record judged as its
    locks read it -- each line holding its owner, the rows its locks
    walk to laid -- so the commit, REST and both line editors give one
    answer. A line not stored yet has no key and no stored value to
    keep, and is not here: what closes a collection to new lines is
    the owner's own lock on it.
    """

    locks: dict[str, dict[Any, tuple[str, ...]]] = {}
    for name, field in entity.fields.items():
        if not (collection_is_owned(field) and field.target_entity):
            continue
        target = entities[str(field.target_entity)]
        guarded = [
            line_field
            for line_field in target.fields.values()
            if line_field.metadata.get("immutable_when")
        ]
        lines = state.get(name)
        if not guarded or not isinstance(lines, (list, tuple)):
            continue
        key = target.primary_key.name
        by_line: dict[Any, tuple[str, ...]] = {}
        for line in lines:
            if not isinstance(line, Mapping) or line.get(key) is None:
                continue
            locked = tuple(
                line_field.name
                for line_field in guarded
                if field_is_immutable(line_field, line)
            )
            if locked:
                by_line[line[key]] = locked
        if by_line:
            locks[name] = by_line
    return locks


def field_is_immutable(
    field: NormalizedField,
    values: Mapping[str, Any],
    appearance: RecordAppearance | None = None,
) -> bool:
    """Return whether this field is currently locked, and by what.

    Two declarations answer this, and they answer it here together rather
    than in two places a renderer could learn one of: ``immutable_when`` on
    the field, and an ``appearance`` rule that disables it. Pass the record's
    already-resolved verdict; every caller has one, and re-evaluating the
    rules per field would be the same answer computed n times.

    A condition that cannot be evaluated locks the field, for the reason
    ``action_state`` hides an action: the service decides, and withholding an
    allowed edit is better than offering one the commit rejects. A condition
    over a missing value can be evaluated -- it is unknown, which is not
    true -- and does not lock; the commit asks the same evaluator.
    """

    if appearance is not None and (
        appearance.locks_record or field.name in appearance.locked
    ):
        return True
    condition = field.metadata.get("immutable_when")
    if not condition:
        return False
    try:
        return bool(
            evaluate_expression(str(condition), GuardedConditionValues(values))
        )
    except EVALUATION_ERRORS:
        return True


def field_alignment(
    field: NormalizedField,
    formats: Mapping[str, Mapping[str, Any]],
    format_name: Any = None,
) -> Literal["left", "center", "right"]:
    """Return explicit format alignment or the shared type-based default.

    ``format_name`` overrides the field's own format, which reports need when a
    column names one. An explicitly configured ``left`` is a decision and wins
    over the numeric default: the reporting fork could not express that, because
    it defaulted an absent ``align`` to ``left`` and then treated ``left`` as
    absent, so a deliberately left-aligned number was silently pushed right.
    """

    configured = formats.get(str(format_name or field.metadata.get("format")), {}).get(
        "align"
    )
    if configured in {"left", "center", "right"}:
        return configured
    return "right" if field.metadata["type"] in {"integer", "decimal"} else "left"


def browse_search_field(
    view: ResolvedView,
    entity: NormalizedEntity,
) -> str | None:
    """Return the first configured field supported by incremental search."""

    configured = tuple(str(name) for name in view.data.get("search", ()))
    return next(
        (
            name
            for name in configured
            if name in entity.fields
            and entity.field(name).metadata["type"] in {"string", "choice"}
            and not entity.field(name).metadata.get("computed")
        ),
        None,
    )


def browse_sortable_fields(
    columns: tuple[str, ...],
    entity: NormalizedEntity,
) -> tuple[str, ...]:
    """Return displayed fields that the structured query contract can sort.

    A file field is not one of them: its stored value is an attachment key,
    so ordering by it orders by a random uuid while looking like ordering by
    the document.
    """

    return tuple(
        name
        for name in columns
        if entity.field(name).metadata["type"] not in {"collection", "reference", "file"}
        and _is_queryable(entity.field(name))
    )


def _is_queryable(field: NormalizedField) -> bool:
    """Whether a field has something a query can ask a database about.

    A stored field does, and so does a calculated field the compiler
    marked queryable -- one value worked out from one row. Any other
    virtual expression exists only once a record is read.
    """

    computed = field.metadata.get("computed")
    return not (
        computed
        and computed.get("materialization") == "virtual"
        and field.metadata.get("queryable") is None
    )


def browse_filterable_fields(
    columns: tuple[str, ...],
    entity: NormalizedEntity,
) -> tuple[str, ...]:
    """Return displayed fields a per-column value filter can constrain.

    The sortable rule plus references: a reference filters by identity and
    enumerates beside its display names, while a collection is navigation
    and a calculated field that reads a collection is a value on the
    record, not a question for a query. A file field
    is excluded for the reason it cannot be sorted: enumerating it would
    offer a funnel of attachment keys.
    """

    return tuple(
        name
        for name in columns
        if entity.field(name).metadata["type"] not in {"collection", "file"}
        and _is_queryable(entity.field(name))
    )


def browse_named_filters(
    view: ResolvedView,
) -> dict[str, BrowseNamedFilter]:
    """Every named filter a browse view declares, for a renderer's control."""

    result: dict[str, BrowseNamedFilter] = {}
    for name, filter_data in view.data.get("filters", {}).items():
        if not isinstance(filter_data.get("criteria"), str):
            continue
        identifier = str(name)
        result[identifier] = BrowseNamedFilter(
            name=identifier,
            label=str(filter_data.get("label") or _humanize(identifier)),
        )
    return result


def _compact_form_groups(
    sections: tuple[FormLayoutSection, ...],
) -> tuple[FormLayoutSection, ...]:
    """Merge all scalar groups into one portable two-column header."""

    groups = tuple(section for section in sections if section.kind == "group")
    if not groups:
        return sections
    first = groups[0]
    fields = tuple(name for group in groups for name in group.fields)
    compact = FormLayoutSection(
        index=first.index,
        kind="group",
        label=first.label,
        rows=tuple(
            tuple(fields[index : index + 2])
            for index in range(0, len(fields), 2)
        ),
        tab=first.tab,
        configuration=first.configuration,
    )
    result: list[FormLayoutSection] = []
    emitted = False
    for section in sections:
        if section.kind == "collection":
            result.append(section)
            continue
        if not emitted:
            result.append(compact)
            emitted = True
    return tuple(result)
