"""Secured renderer-neutral presentation projection for remote UI clients."""

from __future__ import annotations

from typing import Any, Callable, Mapping
from urllib.parse import quote

from tide.services.records import MASS_UPDATE_TARGET_LIMIT

from tide.api.contracts import (
    TideBrowseMassUpdate,
    TideBrowsePresentation,
    TideBrowseSelectionAction,
    TideFormPresentation,
    TidePresentationColumn,
    TideValueLabel,
    TidePresentationFormAction,
    TidePresentationFormCollection,
    TidePresentationFormField,
    TidePresentationFormGroup,
    TidePresentationFormat,
    TidePresentationManifest,
    TidePresentationNamedFilter,
    TidePresentationNavigationGroup,
    TidePresentationNavigationItem,
    TideLookupSource,
    TidePresentationLookup,
    TidePresentationReference,
    TidePresentationReport,
    TideParameter,
    TideSessionInfo,
    TideSummaryInput,
)
from tide.api.openapi import RestExposure
from tide.labels import declared_values, humanize
from tide.model.source import RESERVED_ACTION_NAMES, parse_size_literal
from tide.compiler.normalized import (
    ApplicationModel,
    NormalizedEntity,
    NormalizedField,
    ResolvedView,
    collection_is_associated,
    line_field_is_editable,
    sets_off_change_rule,
)
from tide.presentation import (
    FormLayoutSection,
    application_navigation,
    action_label,
    browse_columns,
    browse_filterable_fields,
    browse_named_filters,
    browse_page_size,
    browse_search_field,
    browse_sortable_fields,
    display_fields,
    field_alignment,
    field_label,
    form_layout_sections,
    record_label,
)

_record_label = record_label


def report_export_formats(
    *,
    pdf: bool,
    spreadsheet: bool,
) -> tuple[str, ...]:
    """Which report downloads this process could actually produce.

    Never offer a download the server would refuse -- the same rule browse
    export follows. This defaulted to every format unconditionally, so a
    server without `reportlab` presented a PDF button that answered 503.

    CSV and HTML need nothing and are always there.
    """

    formats = ["csv", "html"]
    if pdf:
        formats.append("pdf")
    if spreadsheet:
        formats.append("xlsx")
    return tuple(formats)


def build_presentation_manifest(
    model: ApplicationModel,
    session: TideSessionInfo,
    exposures: Mapping[str, RestExposure],
    *,
    base_path: str,
    export_formats: tuple[str, ...] = (),
    report_formats: tuple[str, ...] = ("csv", "html"),
    path_readable: Callable[[str, str], bool] | None = None,
    filter_usable: Callable[[str, str], bool] | None = None,
) -> TidePresentationManifest:
    """Build the safe presentation subset available to one principal.

    ``filter_usable`` answers whether a query naming (view, filter) would be
    accepted for this principal -- the records service's own resolver, so a
    filter is never offered that the server would then refuse.

    ``path_readable`` answers, for (entity, field), whether this principal
    may read everything a calculated field reaches through a reference.
    The session's capability lists cannot: they describe REST-exposed
    entities, and a walk may cross one that is not exposed at all.
    """

    accessible_columns: dict[str, tuple[str, ...]] = {}
    for view in model.views.values():
        if view.kind != "browse":
            continue
        exposure = exposures.get(view.entity)
        capabilities = session.entities.get(view.entity)
        if (
            exposure is None
            or capabilities is None
            or "list" not in exposure.operations
            or "list" not in capabilities.operations
        ):
            continue
        entity = model.entity(view.entity)
        readable = frozenset(capabilities.readable_fields)
        identity_field = _primary_key(entity)
        columns = tuple(
            name
            for name in browse_columns(view, entity)
            if name in readable
        )
        if identity_field in readable and columns:
            accessible_columns[view.name] = columns

    resolved_navigation = application_navigation(
        model,
        tuple(accessible_columns),
    )
    views: dict[str, TideBrowsePresentation] = {}
    forms: dict[str, TideFormPresentation] = {}
    navigation: list[TidePresentationNavigationGroup] = []
    for group in resolved_navigation:
        items: list[TidePresentationNavigationItem] = []
        for item in group.items:
            view = model.views[item.view]
            entity = model.entity(view.entity)
            exposure = exposures[entity.name]
            root_path = f"{base_path.rstrip('/')}/{exposure.path}"
            capabilities = session.entities[entity.name]
            field_names = accessible_columns[view.name]
            readable = frozenset(capabilities.readable_fields)
            # The offer behind the column chooser: every readable field
            # that can be a column at all, in declaration order. A
            # collection is navigation, not a cell.
            arrangeable = tuple(
                name
                for name, field in entity.fields.items()
                if name in readable
                and str(field.metadata["type"]) != "collection"
            )
            form = _form_contract(
                model,
                entity,
                session,
                exposures,
                view=None,
                base_path=base_path,
                path_readable=path_readable,
            )
            if form is not None:
                forms[form.view] = form
            configured_search = browse_search_field(view, entity)
            search_field = (
                configured_search
                if configured_search in readable
                else None
            )
            filters = {
                name: named_filter
                for name, named_filter in browse_named_filters(view).items()
                if filter_usable is None or filter_usable(view.name, name)
            }
            views[view.name] = TideBrowsePresentation(
                view=view.name,
                entity=entity.name,
                label=item.label,
                resource_path=root_path,
                query_path=f"{root_path}/_query",
                identity_field=_primary_key(entity),
                columns=tuple(
                    _column_contract(
                        entity,
                        field_name,
                        model,
                        session,
                        exposures,
                        base_path=base_path,
                    )
                    for field_name in field_names
                ),
                available_columns=tuple(
                    _column_contract(
                        entity,
                        field_name,
                        model,
                        session,
                        exposures,
                        base_path=base_path,
                    )
                    for field_name in arrangeable
                ),
                search_field=search_field,
                search_label=(
                    field_label(entity.field(search_field))
                    if search_field is not None
                    else None
                ),
                named_filters=tuple(
                    TidePresentationNamedFilter(
                        name=named_filter.name,
                        label=named_filter.label,
                    )
                    for named_filter in filters.values()
                ),
                # Widened from the displayed columns to the whole offer:
                # an arrangement may sort and funnel what it shows. The
                # field-type rules still decide, and the service still
                # refuses what it always refused.
                # A path field is offered only where the service would
                # answer it: a grid must never offer a sort the server
                # would refuse.
                sortable_fields=tuple(
                    name
                    for name in browse_sortable_fields(arrangeable, entity)
                    if _path_askable(entity, name, path_readable)
                ),
                filterable_fields=tuple(
                    name
                    for name in browse_filterable_fields(arrangeable, entity)
                    if _path_askable(entity, name, path_readable)
                ),
                # Offered as a sort is: one the service would refuse
                # refuses the whole page it rides on.
                summaries=tuple(
                    TideSummaryInput(field=name, function=str(function))
                    for name, function in (
                        view.data.get("summaries") or {}
                    ).items()
                    if name in field_names
                    and _path_askable(entity, name, path_readable)
                ),
                edit=str(
                    view.data.get("settings", {}).get("edit", "form")
                ),
                # The same for every view: the capability is the
                # framework's, not one entity's, and a view only
                # reaches here when `list` already allowed it.
                export_formats=tuple(export_formats),
                page_size=browse_page_size(view),
                operations=capabilities.operations,
                detail_view=form.view if form is not None else None,
                # Present only where this server generates the door and
                # this principal may update -- one signal for both the
                # old-server and the no-permission absences.
                mass_update=(
                    TideBrowseMassUpdate(
                        path=f"{root_path}/_mass-update",
                        version_field=(
                            entity.version_field.name
                            if entity.version_field is not None
                            else None
                        ),
                        limit=MASS_UPDATE_TARGET_LIMIT,
                    )
                    if "update" in exposure.operations
                    and "update" in capabilities.operations
                    else None
                ),
                # Every action the entity offers over a selection that this
                # principal may run and this server routes: the declaration
                # is the one place that says so, so every browse of the
                # entity offers it.
                selection_actions=tuple(
                    TideBrowseSelectionAction(
                        name=action_name,
                        label=action_label(action_name, action),
                        path=f"{root_path}/_actions/{quote(action_name, safe='')}",
                        idempotent=bool(action.get("idempotent")),
                        confirm=action.get("confirm"),
                        parameters=parameter_descriptors(
                            action.get("parameters", {})
                        ),
                        version_field=(
                            entity.version_field.name
                            if entity.version_field is not None
                            else None
                        ),
                        limit=MASS_UPDATE_TARGET_LIMIT,
                    )
                    for action_name, action in entity.actions.items()
                    if action.get("selection", "single") == "multiple"
                    and action.get("expose", {}).get("rest") is True
                    and action_name in capabilities.actions
                ),
            )
            items.append(
                TidePresentationNavigationItem(
                    view=view.name,
                    entity=entity.name,
                    label=item.label,
                )
            )
        navigation.append(
            TidePresentationNavigationGroup(
                label=group.label,
                items=tuple(items),
            )
        )

    pending_forms = {
        lookup.create_view
        for form in forms.values()
        for lookup in _form_lookups(form)
        if lookup.create_view is not None
        and lookup.create_view not in forms
    }
    while pending_forms:
        view_name = pending_forms.pop()
        candidate = model.views.get(view_name)
        if candidate is None:
            continue
        form = _form_contract(
            model,
            model.entity(candidate.entity),
            session,
            exposures,
            view=candidate,
            base_path=base_path,
            path_readable=path_readable,
        )
        if form is None:
            continue
        forms[form.view] = form
        pending_forms.update(
            lookup.create_view
            for lookup in _form_lookups(form)
            if lookup.create_view is not None
            and lookup.create_view not in forms
        )
    accessible_entities = {view.entity for view in views.values()}
    reports = {
        name: TidePresentationReport(
            name=name,
            title=str(report.get("title") or name),
            kind=str(report.get("kind", "record")),
            entity=str(report["entity"]),
            resource_path=(
                f"{base_path.rstrip('/')}/_tide/reports/"
                f"{quote(name, safe='')}"
            ),
            export_formats=tuple(report_formats),
            parameters=_report_parameters(report),
        )
        for name, report in model.reports.items()
        if name in session.reports
        and report.get("expose", {}).get("rest") is True
        and str(report["entity"]) in accessible_entities
    }
    return TidePresentationManifest(
        application=model.name,
        application_version=model.version,
        schema_version=model.schema_version,
        principal=session.principal,
        navigation=tuple(navigation),
        views=views,
        forms=forms,
        reports=reports,
    )


def parameter_descriptors(
    definitions: Mapping[str, Mapping[str, Any]],
) -> tuple[TideParameter, ...]:
    """What a renderer asks the user for, for reports and actions alike.

    The wire `required` flag means "the caller must supply this": a
    declared default satisfies the owning service on its own, so that
    parameter is offered as optional.
    """

    return tuple(
        TideParameter(
            name=name,
            label=humanize(name),
            type=str(definition.get("type", "string")),
            required=bool(
                definition.get("required")
                and definition.get("default") is None
            ),
        )
        for name, definition in definitions.items()
    )


def _report_parameters(
    report: Mapping[str, Any],
) -> tuple[TideParameter, ...]:
    """A record report binds its identity from the URL; only summaries collect."""

    if report.get("kind", "record") != "summary":
        return ()
    return parameter_descriptors(report.get("parameters", {}))


def _form_contract(
    model: ApplicationModel,
    entity: NormalizedEntity,
    session: TideSessionInfo,
    exposures: Mapping[str, RestExposure],
    *,
    view: ResolvedView | None,
    base_path: str,
    path_readable: Callable[[str, str], bool] | None = None,
) -> TideFormPresentation | None:
    capabilities = session.entities.get(entity.name)
    exposure = exposures.get(entity.name)
    if (
        capabilities is None
        or exposure is None
        or "get" not in capabilities.operations
        or "get" not in exposure.operations
    ):
        return None
    view = view or next(
        (
            candidate
            for candidate in model.views.values()
            if candidate.kind == "form" and candidate.entity == entity.name
        ),
        None,
    )
    if (
        view is None
        or view.kind != "form"
        or view.entity != entity.name
    ):
        return None

    readable = frozenset(capabilities.readable_fields)
    fields: dict[str, TidePresentationFormField] = {}
    sections: list[
        TidePresentationFormGroup | TidePresentationFormCollection
    ] = []
    for section in form_layout_sections(view, entity):
        if section.kind == "group":
            rows = tuple(
                tuple(
                    name
                    for name in row
                    if name in readable
                    and entity.field(name).metadata["type"] != "collection"
                )
                for row in section.rows
            )
            rows = tuple(row for row in rows if row)
            if not rows:
                continue
            for name in (name for row in rows for name in row):
                fields[name] = _form_field_contract(
                    entity,
                    name,
                    model,
                    session,
                    exposures,
                    view=view,
                    writable=name in capabilities.writable_fields,
                    base_path=base_path,
                )
            sections.append(
                TidePresentationFormGroup(
                    label=section.label,
                    rows=rows,
                    tab=section.tab,
                )
            )
            continue

        collection_name = section.collection
        if collection_name is None or collection_name not in readable:
            continue
        field = entity.field(collection_name)
        if collection_is_associated(field):
            related = _related_section_contract(
                model,
                field,
                section,
                session,
                exposures,
                base_path=base_path,
                path_readable=path_readable,
            )
            if related is not None:
                sections.append(related)
            continue
        inline = (
            model.views.get(section.inline_view)
            if section.inline_view is not None
            else None
        )
        if (
            field.target_entity is None
            or inline is None
            or inline.kind != "inline_edit"
            or inline.entity != field.target_entity
        ):
            continue
        target = model.entity(field.target_entity)
        target_capabilities = session.entities.get(target.name)
        if target_capabilities is None:
            continue
        target_readable = frozenset(target_capabilities.readable_fields)
        column_names = tuple(
            name
            for name in browse_columns(inline, target)
            if name in target_readable
        )
        if not column_names:
            continue
        inverse = field.metadata.get("inverse")
        target_writable = frozenset(target_capabilities.writable_fields)
        editor_names = frozenset(
            name
            for name in target_readable & target_writable
            if name in target.fields
            and line_field_is_editable(target.field(name), inverse=inverse)
        )
        editor_fields: dict[str, TidePresentationFormField] = {}
        editor_groups: list[TidePresentationFormGroup] = []
        for editor_section in form_layout_sections(inline, target):
            if editor_section.kind != "group":
                continue
            rows = tuple(
                tuple(name for name in row if name in editor_names)
                for row in editor_section.rows
            )
            rows = tuple(row for row in rows if row)
            if not rows:
                continue
            for name in (name for row in rows for name in row):
                editor_fields[name] = _form_field_contract(
                    target,
                    name,
                    model,
                    session,
                    exposures,
                    view=inline,
                    writable=True,
                    base_path=base_path,
                )
            editor_groups.append(
                TidePresentationFormGroup(
                    label=editor_section.label,
                    rows=rows,
                    tab=editor_section.tab,
                )
            )
        if not editor_groups:
            fallback = tuple(
                name for name in column_names if name in editor_names
            )
            if fallback:
                for name in fallback:
                    editor_fields[name] = _form_field_contract(
                        target,
                        name,
                        model,
                        session,
                        exposures,
                        view=inline,
                        writable=True,
                        base_path=base_path,
                    )
                editor_groups.append(
                    TidePresentationFormGroup(
                        label=target.label,
                        rows=tuple((name,) for name in fallback),
                    )
                )
        draft_operations = tuple(
            operation
            for operation in target_capabilities.draft_operations
            if operation in field.metadata.get("cascade", ())
        )
        writable = bool(
            collection_name in capabilities.writable_fields
            and _primary_key(target) in target_readable
            and editor_fields
            and draft_operations
        )
        actions = tuple(
            action
            for action in section.actions
            if action in {"add", "apply", "remove"}
        ) or ("add", "apply", "remove")
        sections.append(
            TidePresentationFormCollection(
                name=collection_name,
                label=field_label(field),
                record_label=_record_label(target, field_label(field)),
                entity=target.name,
                view=inline.name,
                identity_field=(
                    _primary_key(target)
                    if _primary_key(target) in target_readable
                    else None
                ),
                sequence_field=_sequence_field(field, target, editor_fields),
                columns=tuple(
                    _column_contract(
                        target,
                        name,
                        model,
                        session,
                        exposures,
                        base_path=base_path,
                    )
                    for name in column_names
                ),
                fields=editor_fields if writable else {},
                groups=tuple(editor_groups) if writable else (),
                actions=actions if writable else (),
                draft_operations=draft_operations if writable else (),
                writable=writable,
                tab=section.tab,
                owner_field=_owner_field_read(field, target, editor_fields),
            )
        )

    if not sections or not fields:
        return None
    return TideFormPresentation(
        view=view.name,
        entity=entity.name,
        label=_record_label(entity),
        display_template=_safe_display_template(entity, readable),
        fields=fields,
        sections=tuple(sections),
        actions=tuple(
            TidePresentationFormAction(
                name=action_name,
                label=action_label(action_name, entity.actions[action_name]),
                idempotent=bool(
                    entity.actions[action_name].get("idempotent")
                ),
                parameters=parameter_descriptors(
                    entity.actions[action_name].get("parameters", {})
                ),
                confirm=entity.actions[action_name].get("confirm"),
            )
            for action_name in (
                str(name)
                for name in view.data.get(
                    "actions",
                    (*sorted(RESERVED_ACTION_NAMES), *entity.actions),
                )
            )
            if action_name not in RESERVED_ACTION_NAMES
            and action_name in entity.actions
            and action_name in capabilities.actions
            and entity.actions[action_name].get("expose", {}).get("rest")
            is True
        ),
    )


def _related_section_contract(
    model: ApplicationModel,
    field: NormalizedField,
    section: FormLayoutSection,
    session: TideSessionInfo,
    exposures: Mapping[str, RestExposure],
    *,
    base_path: str,
    path_readable: Callable[[str, str], bool] | None = None,
) -> TidePresentationFormCollection | None:
    """An associated collection's section: a read-only list of its rows.

    The caller has already found the collection field readable. What is
    left is the target's own list grant -- the related edge refuses without
    it -- and the browse's columns this principal may read, minus the
    inverse: every row of the list names the record it is shown inside.
    """

    browse = (
        model.views.get(section.inline_view)
        if section.inline_view is not None
        else None
    )
    if (
        field.target_entity is None
        or browse is None
        or browse.kind != "browse"
        or browse.entity != field.target_entity
    ):
        return None
    target = model.entity(field.target_entity)
    capabilities = session.entities.get(target.name)
    exposure = exposures.get(target.name)
    if (
        capabilities is None
        or exposure is None
        or "list" not in capabilities.operations
        or "list" not in exposure.operations
    ):
        return None
    readable = frozenset(capabilities.readable_fields)
    inverse = field.metadata.get("inverse")
    column_names = tuple(
        name
        for name in browse_columns(browse, target)
        if name in readable and name != inverse
    )
    if not column_names:
        return None
    root_path = f"{base_path.rstrip('/')}/{exposure.path}"
    identity_field = _primary_key(target)
    return TidePresentationFormCollection(
        name=field.name,
        label=field_label(field),
        record_label=_record_label(target, field_label(field)),
        entity=target.name,
        view=browse.name,
        identity_field=identity_field if identity_field in readable else None,
        columns=tuple(
            _column_contract(
                target,
                name,
                model,
                session,
                exposures,
                base_path=base_path,
            )
            for name in column_names
        ),
        tab=section.tab,
        source="related",
        query_path=f"{root_path}/_query",
        resource_path=root_path,
        # The browse's own rules over the columns shown here: a related
        # list must never offer a sort or a funnel the query would refuse.
        sortable_fields=tuple(
            name
            for name in browse_sortable_fields(column_names, target)
            if _path_askable(target, name, path_readable)
        ),
        filterable_fields=tuple(
            name
            for name in browse_filterable_fields(column_names, target)
            if _path_askable(target, name, path_readable)
        ),
        page_size=browse_page_size(browse),
    )


def _sequence_field(
    field: NormalizedField,
    target: NormalizedEntity,
    editor_fields: Mapping[str, TidePresentationFormField],
) -> str | None:
    """Return the field a new row of this collection should be numbered by.

    A renderer that adds a row has to seed whatever field puts the rows in
    order, and the web client hardcoded `line_number` -- one sample
    application's field name, in the generic widget. The collection already
    declares its ordering in `order_by`, so the manifest can say it.

    Only an editable whole number qualifies: ordering by a name or a date is
    a display choice the renderer must not invent a value for.
    """

    ordering = field.metadata.get("order_by")
    if not ordering or ordering not in editor_fields:
        return None
    name = str(ordering)
    return (
        name
        if target.field(name).metadata["type"] == "integer"
        and editor_fields[name].writable
        else None
    )


def _form_lookups(
    form: TideFormPresentation,
) -> tuple[TidePresentationLookup, ...]:
    return tuple(
        field.lookup
        for field in (
            *form.fields.values(),
            *(
                field
                for section in form.sections
                if isinstance(section, TidePresentationFormCollection)
                for field in section.fields.values()
            ),
        )
        if field.lookup is not None
    )


def _form_field_contract(
    entity: NormalizedEntity,
    field_name: str,
    model: ApplicationModel,
    session: TideSessionInfo,
    exposures: Mapping[str, RestExposure],
    *,
    view: ResolvedView,
    writable: bool,
    base_path: str,
) -> TidePresentationFormField:
    field = entity.field(field_name)
    metadata = field.metadata
    column = _column_contract(
        entity,
        field_name,
        model,
        session,
        exposures,
        base_path=base_path,
    )
    edit_mask = metadata.get("edit_mask")
    return TidePresentationFormField(
        **column.model_dump(),
        writable=writable,
        lookup=_lookup_contract(
            entity,
            field,
            view,
            model,
            session,
            exposures,
            writable=writable,
            base_path=base_path,
        ),
        required=bool(metadata.get("required")),
        sets_off_rules=writable and sets_off_change_rule(entity, field_name),
        help=str(metadata["help"]) if metadata.get("help") else None,
        max_length=(
            int(metadata["length"])
            if metadata.get("length") is not None
            else None
        ),
        choices=tuple(str(item) for item in metadata.get("choices", ())),
        regex=(
            str(edit_mask["regex"])
            if isinstance(edit_mask, Mapping)
            and edit_mask.get("regex") is not None
            else None
        ),
        numeric_mask=edit_mask if isinstance(edit_mask, str) else None,
        precision=(
            int(metadata["precision"])
            if metadata.get("precision") is not None
            else None
        ),
        scale=(
            int(metadata["scale"])
            if metadata.get("scale") is not None
            else None
        ),
        minimum=metadata.get("minimum"),
        maximum=metadata.get("maximum"),
        accept=tuple(str(item) for item in metadata.get("accept", ())),
        max_size_bytes=(
            parse_size_literal(str(metadata["max_size"]))
            if metadata.get("max_size")
            else None
        ),
        upload_path=_upload_path(
            entity, field_name, exposures, base_path=base_path
        )
        if writable
        else None,
    )


def _upload_path(
    entity: NormalizedEntity,
    field_name: str,
    exposures: Mapping[str, RestExposure],
    *,
    base_path: str,
) -> str | None:
    """Where a file field's uploads go, when there is anywhere at all.

    Absent unless the entity is REST-exposed: the browser reaches files
    through the same generated resources it reaches records through, and a
    control offering an upload with nowhere to send it is worse than no
    control.
    """

    if entity.field(field_name).metadata["type"] != "file":
        return None
    exposure = exposures.get(entity.name)
    if exposure is None:
        return None
    return f"{base_path.rstrip('/')}/{exposure.path}/_files/{field_name}"


def _owner_field_read(
    collection: NormalizedField,
    target: NormalizedEntity,
    editor_fields: Mapping[str, Any],
) -> str | None:
    """The line's owner reference, when a line picker reads through it."""

    inverse = collection.metadata.get("inverse")
    if not inverse:
        return None
    reads = any(
        path.split(".")[0] == inverse
        for name in editor_fields
        for path in target.field(name).metadata.get("lookup_this") or ()
    )
    return str(inverse) if reads else None


def _lookup_contract(
    owner: NormalizedEntity,
    field: NormalizedField,
    form_view: ResolvedView,
    model: ApplicationModel,
    session: TideSessionInfo,
    exposures: Mapping[str, RestExposure],
    *,
    writable: bool,
    base_path: str,
) -> TidePresentationLookup | None:
    if (
        not writable
        or field.metadata["type"] != "reference"
        or field.target_entity is None
    ):
        return None
    raw_fields = form_view.data.get("fields", {})
    configuration = (
        raw_fields.get(field.name, {})
        if isinstance(raw_fields, Mapping)
        else {}
    )
    if not isinstance(configuration, Mapping):
        return None
    if configuration.get("editor") != "lookup":
        return None
    lookup_name = configuration.get(
        "lookup_view",
        field.metadata.get("lookup_view"),
    )
    lookup = model.views.get(str(lookup_name)) if lookup_name else None
    if (
        lookup is None
        or lookup.kind != "lookup"
        or lookup.entity != field.target_entity
    ):
        return None

    target = model.entity(field.target_entity)
    capabilities = session.entities.get(target.name)
    exposure = exposures.get(target.name)
    if (
        capabilities is None
        or exposure is None
        or "list" not in capabilities.operations
        or "get" not in capabilities.operations
        or "list" not in exposure.operations
        or "get" not in exposure.operations
        or _primary_key(target) not in capabilities.readable_fields
    ):
        return None
    readable = frozenset(capabilities.readable_fields)
    column_names = tuple(
        name
        for name in browse_columns(lookup, target)
        if name in readable
    )
    configured_search = tuple(lookup.data.get("search", ()))
    search_candidates = (
        configured_search
        or tuple(target.metadata.get("search_fields", ()))
    )
    search_fields = tuple(
        name
        for name in search_candidates
        if isinstance(name, str)
        and name in readable
        and name in target.fields
        and target.field(name).metadata["type"] in {"string", "choice"}
        and not target.field(name).metadata.get("computed")
    )
    if not column_names or not search_fields:
        return None

    root_path = f"{base_path.rstrip('/')}/{exposure.path}"
    operations = tuple(
        operation
        for operation in capabilities.operations
        if operation in exposure.operations
    )
    create_name = configuration.get("create_view")
    create_view = (
        model.views.get(str(create_name))
        if create_name is not None
        else None
    )
    create_form_has_writable_fields = bool(
        create_view is not None
        and create_view.kind == "form"
        and create_view.entity == target.name
        and any(
            name in readable
            and name in capabilities.writable_fields
            and target.field(name).metadata["type"] != "collection"
            for section in form_layout_sections(create_view, target)
            if section.kind == "group"
            for row in section.rows
            for name in row
        )
    )
    create_available = bool(
        configuration.get("allow_create") is True
        and create_view is not None
        and create_view.kind == "form"
        and create_view.entity == target.name
        and "create" in operations
        and create_form_has_writable_fields
    )
    return TidePresentationLookup(
        view=lookup.name,
        title=f"Select {_record_label(target)}",
        owner_entity=owner.name,
        field=field.name,
        source=(
            TideLookupSource(entity=owner.name, field=field.name)
            if field.metadata.get("lookup_filter")
            else None
        ),
        this=tuple(field.metadata.get("lookup_this") or ()) or None,
        target_entity=target.name,
        resource_path=root_path,
        query_path=f"{root_path}/_query",
        identity_field=_primary_key(target),
        columns=tuple(
            _column_contract(
                target,
                name,
                model,
                session,
                exposures,
                base_path=base_path,
            )
            for name in column_names
        ),
        search_fields=search_fields,
        page_size=max(
            1,
            min(
                500,
                int(lookup.data.get("settings", {}).get("page_size", 20)),
            ),
        ),
        operations=operations,
        create_view=create_view.name if create_available else None,
    )


def _column_contract(
    entity: NormalizedEntity,
    field_name: str,
    model: ApplicationModel,
    session: TideSessionInfo,
    exposures: Mapping[str, RestExposure],
    *,
    base_path: str,
) -> TidePresentationColumn:
    field = entity.field(field_name)
    configured_format = field.metadata.get("format")
    format_options = (
        model.formats.get(str(configured_format), {})
        if configured_format is not None
        else {}
    )
    return TidePresentationColumn(
        name=field.name,
        label=field_label(field),
        field_type=str(field.metadata["type"]),
        alignment=field_alignment(field, model.formats),
        format=(
            str(configured_format)
            if configured_format is not None
            else None
        ),
        format_options=(
            TidePresentationFormat(
                decimal_places=format_options.get("decimal_places"),
                thousands_separator=bool(
                    format_options.get("thousands_separator", False)
                ),
                display=(
                    str(format_options["display"])
                    if format_options.get("display") is not None
                    else None
                ),
            )
            if format_options
            else None
        ),
        target_entity=field.target_entity,
        reference=_reference_contract(
            field,
            model,
            session,
            exposures,
            base_path=base_path,
        ),
        values=_value_contract(field),
    )


def _value_contract(field: NormalizedField) -> tuple[TideValueLabel, ...]:
    """The declared codes, read the one way every surface reads them."""

    return tuple(
        TideValueLabel(value=code, label=caption)
        for code, caption in declared_values(field.metadata)
    )


def _reference_contract(
    field: NormalizedField,
    model: ApplicationModel,
    session: TideSessionInfo,
    exposures: Mapping[str, RestExposure],
    *,
    base_path: str,
) -> TidePresentationReference | None:
    if field.metadata["type"] != "reference" or field.target_entity is None:
        return None
    target = model.entity(field.target_entity)
    exposure = exposures.get(target.name)
    capabilities = session.entities.get(target.name)
    if (
        exposure is None
        or capabilities is None
        or "get" not in exposure.operations
        or "get" not in capabilities.operations
    ):
        return None
    display_template = _safe_display_template(
        target,
        frozenset(capabilities.readable_fields),
    )
    if display_template is None:
        return None
    return TidePresentationReference(
        entity=target.name,
        resource_path=f"{base_path.rstrip('/')}/{exposure.path}",
        identity_field=_primary_key(target),
        display_template=display_template,
    )


def _safe_display_template(
    entity: NormalizedEntity,
    readable_fields: frozenset[str],
) -> str | None:
    names = display_fields(entity)
    if not names or not all(name in readable_fields for name in names):
        return None
    return entity.display


def _primary_key(entity: NormalizedEntity) -> str:
    return entity.primary_key.name


def _path_askable(
    entity: NormalizedEntity,
    name: str,
    path_readable: Callable[[str, str], bool] | None,
) -> bool:
    if entity.field(name).metadata.get("queryable") is None or path_readable is None:
        return True
    return path_readable(entity.name, name)
