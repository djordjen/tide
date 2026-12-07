"""Adapter-independent secured runtime MCP application services."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import re
from types import MappingProxyType
from typing import Any, Mapping

from tide.api.contracts import TideAuditHistory, TideQueryInput
from tide.api.presentation import parameter_descriptors
from tide.api.wire import (
    coerce_identity,
    decode_filter_value,
    primary_key,
    wire_audit_event,
    wire_record,
)
from tide.labels import humanize as _humanize
from tide.presentation import field_label
from tide.compiler.normalized import (
    ApplicationModel,
    NormalizedEntity,
    NormalizedField,
    collection_is_associated,
)
from tide.data import FilterCondition, QuerySpec, SortField, SummaryRequest
from tide.mcp.contracts import (
    TideMcpActionSchema,
    TideMcpEntitySchema,
    TideMcpFieldSchema,
    TideMcpMutationResult,
    TideMcpPage,
    TideMcpRecord,
    TideMcpReportCell,
    TideMcpReportColumn,
    TideMcpReportDocument,
    TideMcpReportGroup,
    TideMcpReportValue,
    TideMcpSummaryValue,
)
from tide.reporting import ReportService, ReportValue, TypedReport
from tide.api.openapi import TideApiValidationIssue
from tide.runtime import (
    ConcurrencyError,
    NotFoundError,
    NullVersion,
    RequestContext,
    VersionPreconditionRequired,
)
from tide.runtime.errors import ValidationIssue
from tide.services import ActionService, AuditHistoryReader, RecordsService


@dataclass(frozen=True, slots=True)
class RuntimeMcpActionExposure:
    entity: str
    action: str
    label: str
    tool: str
    idempotent: bool


@dataclass(frozen=True, slots=True)
class RuntimeMcpExposure:
    entity: str
    resources: tuple[str, ...]
    tools: tuple[str, ...]
    schema_uri: str
    record_uri_template: str
    audit_uri_template: str
    search_tool: str
    create_tool: str
    update_tool: str
    delete_tool: str
    actions: tuple[RuntimeMcpActionExposure, ...]


@dataclass(frozen=True, slots=True)
class RuntimeMcpReportExposure:
    """One report a model has opted into MCP, and the tool that answers it."""

    report: str
    kind: str
    title: str
    entity: str
    tool: str


class RuntimeMcpService:
    """Translate opt-in MCP calls to authoritative application services."""

    def __init__(
        self,
        model: ApplicationModel,
        records: RecordsService,
        *,
        actions: ActionService | None = None,
        audits: AuditHistoryReader | None = None,
        reports: ReportService | None = None,
    ) -> None:
        if records.model is not model:
            raise ValueError("MCP model and records service model must match")
        self.model = model
        self.records = records
        self.exposures = runtime_mcp_exposures(model)
        self.report_exposures = runtime_mcp_report_exposures(model)
        entity_tools = {
            name
            for exposure in self.exposures.values()
            for name in (
                *(getattr(exposure, f"{tool}_tool") for tool in exposure.tools),
                *(action.tool for action in exposure.actions),
            )
        }
        overlap = entity_tools & {
            exposure.tool for exposure in self.report_exposures.values()
        }
        if overlap:
            raise ValueError(
                f"MCP report tool names collide with entity tools: {sorted(overlap)}"
            )
        if self.report_exposures:
            if reports is None:
                raise ValueError("MCP report exposure requires a report service")
            if reports.model is not model:
                raise ValueError(
                    "MCP report and records services must share a model"
                )
        self.reports = reports
        if any(exposure.actions for exposure in self.exposures.values()):
            if actions is None:
                raise ValueError("MCP action exposure requires an action service")
            if actions.model is not model or actions.records is not records:
                raise ValueError("MCP action and records services must share a runtime")
        if any(
            "audit" in exposure.resources for exposure in self.exposures.values()
        ) and audits is None:
            raise ValueError("MCP audit exposure requires an audit history service")
        audit_model = getattr(audits, "model", model)
        if audit_model is not model:
            raise ValueError("MCP audit and records services must share a model")
        self.actions = actions
        self.audits = audits

    def entity_schema(
        self,
        entity_name: str,
        context: RequestContext,
    ) -> TideMcpEntitySchema:
        exposure = self._require(entity_name, "resources", "schema")
        entity = self.model.entity(entity_name)
        self.records.security.authorize_entity(entity, "read", context)
        fields = tuple(
            _field_schema(field)
            for field in entity.fields.values()
            if self.records.security.can_read_field(
                entity_name,
                field.name,
                context,
            )
        )
        return TideMcpEntitySchema(
            application=self.model.name,
            application_version=self.model.version,
            schema_version=self.model.schema_version,
            entity=entity_name,
            label=entity.label,
            display=entity.display,
            resources=exposure.resources,
            tools=exposure.tools,
            actions=tuple(
                TideMcpActionSchema(
                    name=action.action,
                    label=action.label,
                    tool=action.tool,
                    idempotent=action.idempotent,
                    parameters=parameter_descriptors(
                        entity.actions[action.action].get("parameters", {})
                    ),
                )
                for action in exposure.actions
                if self.records.security.can_execute_action(
                    entity.actions[action.action],
                    context,
                )
            ),
            fields=fields,
        )

    def record(
        self,
        entity_name: str,
        identity: str,
        context: RequestContext,
    ) -> TideMcpRecord:
        self._require(entity_name, "resources", "record")
        entity = self.model.entity(entity_name)
        typed_identity = coerce_identity(
            self.model,
            primary_key(entity),
            identity,
        )
        values = self.records.get(entity_name, typed_identity, context)
        return TideMcpRecord(
            application=self.model.name,
            entity=entity_name,
            record=wire_record(
                self.model,
                entity,
                values,
                self.records.reference_displays(entity_name, (values,), context),
            ),
        )

    def search(
        self,
        entity_name: str,
        query: TideQueryInput,
        context: RequestContext,
    ) -> TideMcpPage:
        self._require(entity_name, "tools", "search")
        entity = self.model.entity(entity_name)
        filters = tuple(
            FilterCondition(
                item.field,
                item.operator,
                decode_filter_value(
                    self.model,
                    entity,
                    item.field,
                    item.value,
                    item.operator,
                ),
            )
            for item in query.filters
        )
        sort = tuple(
            SortField(item.field, descending=item.descending)
            for item in query.sort
        )
        page = self.records.query_page(
            entity_name,
            QuerySpec(
                filters=filters,
                sort=sort,
                limit=query.limit,
                cursor=query.cursor,
                summaries=tuple(
                    SummaryRequest(item.field, item.function)
                    for item in query.summaries
                ),
            ),
            context,
        )
        return TideMcpPage(
            application=self.model.name,
            entity=entity_name,
            records=tuple(
                wire_record(self.model, entity, record, page.references)
                for record in page.records
            ),
            next_cursor=page.next_cursor,
            summaries=(
                tuple(
                    TideMcpSummaryValue(
                        field=request.field,
                        function=request.function,
                        value=value,
                    )
                    for request, value in page.summaries
                )
                if page.summaries
                else None
            ),
        )

    def run_report(
        self,
        report_name: str,
        parameters: Mapping[str, Any],
        context: RequestContext,
    ) -> TideMcpReportDocument:
        """Generate one opted-in report as the document a program reads.

        Exposure fails closed the way `_require` does -- unknown and
        unexposed are the same absence -- and everything else stays with
        `ReportService`: reauthorization, parameter typing, row bounds,
        and now the `reports.render` event, which this call gets for free
        with the MCP channel on it.
        """

        exposure = self.report_exposures.get(report_name)
        if exposure is None:
            raise NotFoundError("MCP capability was not found")
        assert self.reports is not None  # __init__ enforces the pairing
        typed = self.reports.build_export(report_name, dict(parameters), context)
        return mcp_report_document(self.model.name, exposure, typed)

    def audit(
        self,
        entity_name: str,
        identity: Any,
        context: RequestContext,
        *,
        limit: int = 100,
    ) -> TideAuditHistory:
        self._require(entity_name, "resources", "audit")
        if self.audits is None:
            raise RuntimeError("MCP audit history service is not configured")
        entity = self.model.entity(entity_name)
        typed_identity = coerce_identity(
            self.model,
            primary_key(entity),
            identity,
        )
        events = self.audits.for_record(
            entity_name,
            typed_identity,
            context,
            limit=limit,
        )
        return TideAuditHistory(
            entity=entity_name,
            identity=typed_identity,
            events=tuple(wire_audit_event(event) for event in events),
        )

    def create(
        self,
        entity_name: str,
        values: Mapping[str, Any],
        context: RequestContext,
        *,
        acknowledged_warnings: frozenset[str] = frozenset(),
    ) -> TideMcpMutationResult:
        self._require(entity_name, "tools", "create")
        session = self.records.create(entity_name, context, values)
        stored = self.records.commit(
            session,
            context,
            acknowledged_warnings=acknowledged_warnings,
        )
        return self._mutation_result(
            entity_name,
            "create",
            session.identity,
            stored,
            context,
            notices=session.notices,
        )

    def update(
        self,
        entity_name: str,
        identity: Any,
        values: Mapping[str, Any],
        context: RequestContext,
        *,
        expected_version: int | NullVersion | None = None,
        acknowledged_warnings: frozenset[str] = frozenset(),
    ) -> TideMcpMutationResult:
        self._require(entity_name, "tools", "update")
        if not values:
            raise ValueError("update values must contain at least one field")
        entity = self.model.entity(entity_name)
        typed_identity = coerce_identity(
            self.model,
            primary_key(entity),
            identity,
        )
        session = self.records.begin_edit(entity_name, typed_identity, context)
        _bind_expected_version(entity, session.expected_version, expected_version)
        if expected_version is not None:
            session.expected_version = (
                None
                if isinstance(expected_version, NullVersion)
                else expected_version
            )
        for field_name, value in values.items():
            session.set(field_name, value)
        stored = self.records.commit(
            session,
            context,
            acknowledged_warnings=acknowledged_warnings,
        )
        return self._mutation_result(
            entity_name,
            "update",
            typed_identity,
            stored,
            context,
            notices=session.notices,
        )

    def delete(
        self,
        entity_name: str,
        identity: Any,
        context: RequestContext,
        *,
        expected_version: int | NullVersion | None = None,
    ) -> TideMcpMutationResult:
        self._require(entity_name, "tools", "delete")
        entity = self.model.entity(entity_name)
        typed_identity = coerce_identity(
            self.model,
            primary_key(entity),
            identity,
        )
        _require_expected_version(entity, expected_version)
        self.records.delete(
            entity_name,
            typed_identity,
            context,
            expected_version=expected_version,
        )
        return self._mutation_result(
            entity_name,
            "delete",
            typed_identity,
            None,
            context,
        )

    def execute_action(
        self,
        entity_name: str,
        action_name: str,
        identity: Any,
        payload: Mapping[str, Any],
        context: RequestContext,
        *,
        expected_version: int | NullVersion | None = None,
        idempotency_key: str | None = None,
        acknowledged_warnings: frozenset[str] = frozenset(),
    ) -> TideMcpMutationResult:
        exposure = self._require_action(entity_name, action_name)
        if self.actions is None:
            raise RuntimeError("MCP action service is not configured")
        # The payload is no longer judged here: the action service types it
        # against the declaration for every door, this one included.
        if exposure.idempotent and idempotency_key is None:
            raise ValueError("idempotency_key is required for this action")
        entity = self.model.entity(entity_name)
        typed_identity = coerce_identity(
            self.model,
            primary_key(entity),
            identity,
        )
        _require_expected_version(entity, expected_version)
        outcome = self.actions.execute(
            entity_name,
            action_name,
            typed_identity,
            payload,
            context,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            acknowledged_warnings=acknowledged_warnings,
        )
        return self._mutation_result(
            entity_name,
            "action",
            typed_identity,
            outcome.record,
            context,
            action=action_name,
            notices=outcome.notices,
        )

    def _mutation_result(
        self,
        entity_name: str,
        operation: str,
        identity: Any,
        values: Mapping[str, Any] | None,
        context: RequestContext,
        *,
        action: str | None = None,
        notices: tuple[ValidationIssue, ...] = (),
    ) -> TideMcpMutationResult:
        entity = self.model.entity(entity_name)
        return TideMcpMutationResult(
            application=self.model.name,
            entity=entity_name,
            operation=operation,
            action=action,
            identity=identity,
            record=(
                wire_record(
                    self.model,
                    entity,
                    values,
                    self.records.reference_displays(
                        entity_name,
                        (values,),
                        context,
                    ),
                )
                if values is not None
                else None
            ),
            notices=(
                tuple(
                    TideApiValidationIssue(
                        rule=issue.rule,
                        message=issue.message,
                        fields=issue.fields,
                        severity=issue.severity,
                    )
                    for issue in notices
                )
                if notices
                else None
            ),
            correlation_id=context.correlation_id,
        )

    def _require(
        self,
        entity_name: str,
        category: str,
        capability: str,
    ) -> RuntimeMcpExposure:
        exposure = self.exposures.get(entity_name)
        enabled = getattr(exposure, category, ()) if exposure is not None else ()
        if capability not in enabled:
            raise NotFoundError("MCP capability was not found")
        return exposure

    def _require_action(
        self,
        entity_name: str,
        action_name: str,
    ) -> RuntimeMcpActionExposure:
        exposure = self.exposures.get(entity_name)
        if exposure is not None:
            for action in exposure.actions:
                if action.action == action_name:
                    return action
        raise NotFoundError("MCP capability was not found")


def runtime_mcp_report_exposures(
    model: ApplicationModel,
) -> Mapping[str, RuntimeMcpReportExposure]:
    """Which reports this model has opted into MCP, keyed by report name.

    A pure read of `model.reports`: `expose: {mcp: true}` compiled from the
    day the exposure contract was written, and until now nothing read it.
    """

    exposures: dict[str, RuntimeMcpReportExposure] = {}
    tool_owners: dict[str, str] = {}
    for report_name, report in model.reports.items():
        if report.get("expose", {}).get("mcp") is not True:
            continue
        tool = f"report_{_identifier(report_name)}"
        previous = tool_owners.setdefault(tool, report_name)
        if previous != report_name:
            raise ValueError(
                f"MCP tool name {tool!r} collides between reports "
                f"{previous!r} and {report_name!r}"
            )
        exposures[report_name] = RuntimeMcpReportExposure(
            report=report_name,
            kind=str(report.get("kind", "record")),
            title=str(report["title"]),
            entity=str(report["entity"]),
            tool=tool,
        )
    return MappingProxyType(exposures)


def runtime_mcp_exposures(
    model: ApplicationModel,
) -> Mapping[str, RuntimeMcpExposure]:
    application = _identifier(model.name)
    exposures: dict[str, RuntimeMcpExposure] = {}
    tool_owners: dict[str, str] = {}
    for entity_name, entity in model.entities.items():
        configured = entity.metadata.get("expose", {}).get("mcp", False)
        if configured is True:
            resources = ("schema", "record")
            tools = ("search",)
        elif isinstance(configured, Mapping):
            resources = tuple(str(item) for item in configured.get("resources", ()))
            tools = tuple(str(item) for item in configured.get("tools", ()))
        else:
            resources = ()
            tools = ()
        action_exposures = tuple(
            RuntimeMcpActionExposure(
                entity=entity_name,
                action=action_name,
                label=str(action.get("label") or _humanize(action_name)),
                tool=(
                    f"{_identifier(action_name)}_{_identifier(entity_name)}"
                ),
                idempotent=bool(action.get("idempotent")),
            )
            for action_name, action in entity.actions.items()
            if action.get("expose", {}).get("mcp") is True
        )
        if not resources and not tools and not action_exposures:
            continue
        stem = f"tide://runtime/{application}/entities/{entity_name}"
        exposure = RuntimeMcpExposure(
            entity=entity_name,
            resources=resources,
            tools=tools,
            schema_uri=f"{stem}/schema",
            record_uri_template=f"{stem}/records/{{identity}}",
            audit_uri_template=f"{stem}/records/{{identity}}/audit",
            search_tool=f"search_{_identifier(entity_name)}",
            create_tool=f"create_{_identifier(entity_name)}",
            update_tool=f"update_{_identifier(entity_name)}",
            delete_tool=f"delete_{_identifier(entity_name)}",
            actions=action_exposures,
        )
        named_tools = {
            capability: getattr(exposure, f"{capability}_tool")
            for capability in tools
        }
        named_tools.update(
            {f"action {action.action}": action.tool for action in action_exposures}
        )
        for capability, tool_name in named_tools.items():
            owner = f"{entity_name} {capability}"
            previous = tool_owners.setdefault(tool_name, owner)
            if previous != owner:
                raise ValueError(
                    f"MCP tool name {tool_name!r} collides between "
                    f"{previous} and {owner}"
                )
        exposures[entity_name] = exposure
    return MappingProxyType(exposures)


def _require_expected_version(
    entity: NormalizedEntity,
    expected_version: int | NullVersion | None,
) -> None:
    if _version_field(entity) is not None and expected_version is None:
        raise VersionPreconditionRequired(entity.name)


def _bind_expected_version(
    entity: NormalizedEntity,
    actual_version: int | None,
    expected_version: int | NullVersion | None,
) -> None:
    _require_expected_version(entity, expected_version)
    if expected_version is None:
        return
    # NULL_VERSION asserts a token that was never written; it compares
    # equal to a loaded NULL, and the write that follows heals the row.
    asserted = (
        None if isinstance(expected_version, NullVersion) else expected_version
    )
    if actual_version != asserted:
        raise ConcurrencyError(asserted, actual_version)


def _version_field(entity: NormalizedEntity) -> NormalizedField | None:
    return entity.version_field


def _field_schema(field: NormalizedField) -> TideMcpFieldSchema:
    metadata = field.metadata
    field_type = str(metadata["type"])
    queryable = not (
        field_type == "collection"
        or field_type == "file"
        or (
            metadata.get("computed")
            and metadata["computed"].get("materialization") == "virtual"
            # One value worked out from one row is what a query can ask.
            and metadata.get("queryable") is None
        )
    )
    operators: tuple[str, ...]
    if not queryable:
        operators = ()
    elif field_type == "boolean":
        operators = ("eq", "ne")
    elif field_type in {"string", "choice"}:
        operators = (
            "eq",
            "ne",
            "lt",
            "lte",
            "gt",
            "gte",
            "contains",
            "icontains",
            "in",
        )
    else:
        operators = ("eq", "ne", "lt", "lte", "gt", "gte", "in")
    return TideMcpFieldSchema(
        name=field.name,
        label=field_label(field),
        type=field_type,
        required=bool(metadata.get("required")),
        read_only=bool(
            metadata.get("readonly")
            or metadata.get("write", "normal") != "normal"
            or metadata.get("computed")
        ),
        primary_key=bool(metadata.get("primary_key")),
        target=field.target_entity,
        related_by=(
            str(metadata["inverse"]) if collection_is_associated(field) else None
        ),
        choices=tuple(str(item) for item in metadata.get("choices", ())),
        query_operators=operators,
    )


def _identifier(value: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").lower()
    if not normalized:
        raise ValueError("MCP identifier source must contain a letter or number")
    return normalized


def _column_type(values: tuple[Any, ...]) -> str:
    for value in values:
        if value is None:
            continue
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, int):
            return "integer"
        if isinstance(value, Decimal):
            return "decimal"
        if isinstance(value, datetime):
            return "datetime"
        if isinstance(value, date):
            return "date"
    return "text"


def _report_values(
    values: tuple[ReportValue, ...],
) -> tuple[TideMcpReportValue, ...]:
    return tuple(
        TideMcpReportValue(label=value.label, text=value.text) for value in values
    )


def mcp_report_document(
    application: str,
    exposure: RuntimeMcpReportExposure,
    typed: TypedReport,
) -> TideMcpReportDocument:
    """Pure over the pair the service built: no model access, no re-derivation.

    Column types are read back off the typed table because `typed_cell`
    decides per column, so within a column the values are homogeneous by
    construction -- the scan reports the decision, it does not guess.
    """

    document = typed.document
    table = document.detail
    column_values = tuple(
        tuple(row[index] for row in typed.typed_values)
        for index in range(len(table.columns))
    )
    return TideMcpReportDocument(
        application=application,
        report=exposure.report,
        kind=exposure.kind,
        entity=exposure.entity,
        title=document.title,
        generated_at=document.generated_at,
        header_text=document.header_text,
        record_values=_report_values(document.record_values),
        columns=tuple(
            TideMcpReportColumn(
                name=column.name,
                label=column.label,
                type=_column_type(column_values[index]),
            )
            for index, column in enumerate(table.columns)
        ),
        rows=tuple(
            tuple(
                TideMcpReportCell(
                    text=cell.text,
                    value=(
                        typed.typed_values[row_index][cell_index]
                        if row_index < len(typed.typed_values)
                        else None
                    ),
                )
                for cell_index, cell in enumerate(row)
            )
            for row_index, row in enumerate(table.rows)
        ),
        groups=tuple(
            TideMcpReportGroup(
                values=_report_values(group.values),
                row_start=group.row_start,
                row_count=group.row_count,
                footer_values=_report_values(group.footer_values),
            )
            for group in document.groups
        ),
        footer_values=_report_values(document.footer_values),
    )


