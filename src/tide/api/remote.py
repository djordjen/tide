"""Service-shaped facades over :mod:`tide.api.client` for remote renderers."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from typing import Any, Mapping, Sequence

from tide.api.client import TideApiClient, TideApiClientError, TideApiContractError
from tide.api.contracts import TideSessionInfo
from tide.calculated import entities_reached
from tide.compiler.normalized import (
    ApplicationModel,
    NormalizedEntity,
    NormalizedField,
)
from tide.data import FilterCondition, QuerySpec, SortField
from tide.runtime import (
    AuthorizationError,
    NullVersion,
    RequestContext,
    ValidationFailed,
    VersionPreconditionRequired,
)
from tide.runtime.errors import ValidationIssue
from tide.reporting.document import ReportDocument
from tide.security import PROTECTED
from tide.services import (
    ActionOutcome,
    ActionRowOutcome,
    ActionSelectionResult,
    AuditEvent,
    MassUpdateResult,
    MassUpdateRowOutcome,
    MassUpdateTarget,
    QueryPage,
)
from tide.services.actions import validate_selection_request
from tide.services.records import validate_mass_update_request
from tide.sessions import RecordSession
from tide.walks import (
    Walk,
    expression_walks,
    held_copy,
    rows_reached,
    state_walks,
    unfollowed,
)


class RemoteSecurityView:
    """Advisory UI capabilities from the authenticated server session.

    The server independently authorizes every request. This view exists only so
    renderers can hide controls they already know the principal cannot use.
    """

    def __init__(self, model: ApplicationModel, session: TideSessionInfo) -> None:
        self.model = model
        self.session = session

    def can_access_entity(
        self,
        entity: NormalizedEntity,
        operation: str,
        _context: RequestContext,
    ) -> bool:
        capabilities = self.session.entities.get(entity.name)
        translated = "get" if operation == "read" else operation
        return bool(
            capabilities
            and (
                translated in capabilities.operations
                or translated in capabilities.draft_operations
            )
        )

    def can_read_field(
        self,
        entity_name: str,
        field_name: str,
        _context: RequestContext,
    ) -> bool:
        capabilities = self.session.entities.get(entity_name)
        return bool(capabilities and field_name in capabilities.readable_fields)

    def can_write_field(
        self,
        entity_name: str,
        field_name: str,
        _context: RequestContext,
    ) -> bool:
        capabilities = self.session.entities.get(entity_name)
        return bool(capabilities and field_name in capabilities.writable_fields)

    def can_execute_action(
        self,
        action: Mapping[str, Any],
        _context: RequestContext,
    ) -> bool:
        for entity_name, entity in self.model.entities.items():
            for action_name, candidate in entity.actions.items():
                if candidate is action or candidate == action:
                    capabilities = self.session.entities.get(entity_name)
                    return bool(
                        capabilities and action_name in capabilities.actions
                    )
        return False

    def has_permission(
        self,
        _context: RequestContext,
        _permission: str | None,
    ) -> bool:
        """Permissions are intentionally not disclosed by the session contract."""

        return False

    def can_access_report(
        self,
        _report: Mapping[str, Any],
        _context: RequestContext,
    ) -> bool:
        return False


_WALK_BATCH = 100
"""Identities asked for in one query when a rule walks a reference."""


class RemoteRecordsService:
    """RecordsService-compatible operations backed exclusively by HTTP."""

    def __init__(
        self,
        model: ApplicationModel,
        client: TideApiClient,
        session: TideSessionInfo,
    ) -> None:
        self.model = model
        self.client = client
        self.security = RemoteSecurityView(model, session)

    def create(
        self,
        entity_name: str,
        context: RequestContext,
        values: Mapping[str, Any] | None = None,
    ) -> RecordSession:
        entity = self.model.entity(entity_name)
        self._require(entity, "create", context)
        # Worked out where the web's are: the server's clock, the server's
        # idea of who is asking.
        defaults = self.client.new_record(entity_name)
        initial = deepcopy(defaults)
        initial.update(deepcopy(dict(values or {})))
        version = _version_field(entity)
        return RecordSession(
            entity=entity_name,
            identity=initial.get(_primary_key(entity).name),
            original=defaults,
            values=initial,
            expected_version=initial.get(version.name) if version else None,
            is_new=True,
        )

    def new_line_values(
        self, entity_name: str, collection: str, _context: RequestContext
    ) -> dict[str, Any]:
        return self.client.new_record(entity_name, collection)

    def begin_edit(
        self,
        entity_name: str,
        identity: Any,
        context: RequestContext,
    ) -> RecordSession:
        entity = self.model.entity(entity_name)
        self._require(entity, "read", context)
        self._require(entity, "update", context)
        remote = self.client.get_record(entity_name, identity)
        values = remote.values
        return RecordSession(
            entity=entity_name,
            identity=identity,
            original=deepcopy(values),
            values=deepcopy(values),
            expected_version=_etag_version(remote.etag, entity, values),
        )

    def get(
        self,
        entity_name: str,
        identity: Any,
        context: RequestContext,
    ) -> dict[str, Any]:
        entity = self.model.entity(entity_name)
        self._require(entity, "read", context)
        return self.client.get_record(entity_name, identity).values

    def query_page(
        self,
        entity_name: str,
        query: QuerySpec,
        context: RequestContext,
    ) -> QueryPage:
        entity = self.model.entity(entity_name)
        self._require(entity, "list", context)
        if query.after is not None:
            raise ValueError("query cursor boundaries are server-owned")
        remote = self.client.query_records(entity_name, query)
        return QueryPage(
            remote.records,
            remote.next_cursor,
            remote.references,
            summaries=remote.summaries,
        )

    def calculated_field_readable(
        self,
        entity_name: str,
        field_name: str,
        context: RequestContext,
    ) -> bool:
        """The server's rule, answered from what the session can say.

        Every entity the calculation walks into or counts must be
        readable. The session speaks only for entities exposed over
        REST, so one it cannot speak for answers no: a renderer then
        leaves out a total or a sort the server might have allowed, and
        never offers one it would refuse -- a refused summary refuses
        the whole page it rides on.
        """

        return all(
            self.security.can_access_entity(
                self.model.entity(target), "read", context
            )
            for target in entities_reached(
                self.model.entity(entity_name).fields[field_name].metadata
            )
        )

    def state_values(
        self,
        entity_name: str,
        records: Sequence[Mapping[str, Any]],
        context: RequestContext,
    ) -> list[dict[str, Any]]:
        """``RecordsService.state_values``, the rows read from the server.

        One query per hop for the whole batch, as this principal reads:
        the server withholds what it withholds -- a field arrives
        withheld, a row it may not read does not arrive -- and an entity
        this principal may not list is withheld whole, which a condition
        cannot evaluate. The rows come projected, calculated fields and
        all, so nothing is worked out here.
        """

        entity = self.model.entity(entity_name)
        return self._walked(
            entity, records, state_walks(entity, self.model.entities), context
        )

    def walked_values(
        self,
        entity_name: str,
        records: Sequence[Mapping[str, Any]],
        expressions: Sequence[object],
        context: RequestContext,
    ) -> list[dict[str, Any]]:
        entity = self.model.entity(entity_name)
        return self._walked(
            entity,
            records,
            expression_walks(entity, self.model.entities, expressions),
            context,
        )

    def _walked(
        self,
        entity: NormalizedEntity,
        records: Sequence[Mapping[str, Any]],
        walks: Mapping[Walk, frozenset[str]],
        context: RequestContext,
    ) -> list[dict[str, Any]]:
        if not walks:
            return [dict(record) for record in records]
        copies = [
            held_copy(self.model.entities, entity, record) for record in records
        ]
        loaded: dict[tuple[str, Any], dict[str, Any] | None] = {}
        withheld: set[str] = set()
        for edge in sorted(walks, key=len):
            *before, (hop, target) = edge
            holders = [
                node
                for node in rows_reached(copies, before)
                if unfollowed(node.get(hop))
            ]
            missing = list(
                {
                    node[hop]
                    for node in holders
                    if (target, node[hop]) not in loaded
                }
            )
            if missing and target not in withheld:
                found = self._walked_rows(target, missing, context)
                if found is None:
                    withheld.add(target)
                else:
                    for identity in missing:
                        loaded[(target, identity)] = found.get(identity)
            for node in holders:
                if target in withheld:
                    node[hop] = PROTECTED
                    continue
                reached = loaded[(target, node[hop])]
                node[hop] = None if reached is None else dict(reached)
        return copies

    def _walked_rows(
        self,
        entity_name: str,
        identities: Sequence[Any],
        context: RequestContext,
    ) -> dict[Any, dict[str, Any]] | None:
        """The rows of ``identities`` this principal may read, or None if none.

        None means the entity itself is closed to this principal --
        nothing about its rows may be read -- not that the rows are absent.
        """

        entity = self.model.entity(entity_name)
        if not self.security.can_access_entity(entity, "list", context):
            return None
        key = _primary_key(entity).name
        found: dict[Any, dict[str, Any]] = {}
        for start in range(0, len(identities), _WALK_BATCH):
            batch = tuple(identities[start : start + _WALK_BATCH])
            try:
                page = self.client.query_records(
                    entity_name,
                    QuerySpec(
                        filters=(FilterCondition(key, "in", batch),),
                        limit=len(batch),
                    ),
                )
            except TideApiClientError as error:
                if error.status_code in {401, 403}:
                    return None
                raise
            for row in page.records:
                found[row[key]] = row
        return found

    def lookup_records(
        self,
        entity_name: str,
        search_fields: tuple[str, ...],
        search_text: str,
        context: RequestContext,
        *,
        limit: int = 20,
        source: tuple[str, str] | None = None,
        this: tuple[tuple[str, Any], ...] = (),
    ) -> tuple[dict[str, Any], ...]:
        if not search_fields:
            raise ValueError("lookup search requires at least one field")
        if len(set(search_fields)) != len(search_fields):
            raise ValueError("lookup search fields must not be repeated")
        if limit < 1 or limit > 500:
            raise ValueError("lookup limit must be between 1 and 500")
        entity = self.model.entity(entity_name)
        primary_key = _primary_key(entity).name
        candidate = search_text.strip()
        sort = (SortField(search_fields[0]),)
        if not candidate:
            return self.query_page(
                entity_name,
                QuerySpec(
                    sort=sort,
                    limit=limit,
                    lookup_source=source,
                    lookup_this=this,
                ),
                context,
            ).records
        matches: dict[Any, dict[str, Any]] = {}
        for field_name in search_fields:
            page = self.query_page(
                entity_name,
                QuerySpec(
                    filters=(
                        FilterCondition(field_name, "icontains", candidate),
                    ),
                    sort=sort,
                    limit=limit,
                    lookup_source=source,
                    lookup_this=this,
                ),
                context,
            )
            for record in page.records:
                matches.setdefault(record[primary_key], record)
                if len(matches) >= limit:
                    return tuple(matches.values())
        return tuple(matches.values())

    def preview_change(
        self,
        entity_name: str,
        field_name: str,
        values: Mapping[str, Any],
        _context: RequestContext,
        *,
        identity: Any = None,
        collection: str | None = None,
        line: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.client.preview_change(
            entity_name,
            field_name,
            values,
            identity=identity,
            collection=collection,
            line=line,
        )

    def commit(
        self,
        session: RecordSession,
        context: RequestContext,
        *,
        acknowledged_warnings: frozenset[str] = frozenset(),
        **_arguments: Any,
    ) -> dict[str, Any]:
        session.ensure_active()
        entity = self.model.entity(session.entity)
        operation = "create" if session.is_new else "update"
        self._require(entity, operation, context)
        acknowledged = sorted(acknowledged_warnings)
        if session.is_new:
            payload = _mutation_payload(
                self.model,
                entity,
                session.values,
                operation="create",
            )
            remote = self._translate_validation(
                lambda: self.client.create_record(
                    entity.name,
                    payload,
                    acknowledge_warnings=acknowledged,
                )
            )
        else:
            changed = {
                field_name: session.values.get(field_name)
                for field_name in session.changed_fields
            }
            payload = _mutation_payload(
                self.model,
                entity,
                changed,
                operation="update",
            )
            if not payload:
                stored = deepcopy(session.original)
                session.mark_committed(stored)
                return stored
            remote = self._translate_validation(
                lambda: self.client.update_record(
                    entity.name,
                    session.identity,
                    payload,
                    if_match=_wire_if_match(entity, session.expected_version),
                    acknowledge_warnings=acknowledged,
                )
            )
        stored = remote.values
        session.identity = stored[_primary_key(entity).name]
        session.expected_version = _etag_version(remote.etag, entity, stored)
        session.notices = remote.notices
        session.mark_committed(stored)
        return stored

    def mass_update(
        self,
        entity_name: str,
        changes: Mapping[str, Any],
        targets: Sequence[MassUpdateTarget],
        context: RequestContext,
        *,
        acknowledged_warnings: frozenset[str] = frozenset(),
    ) -> MassUpdateResult:
        """One request for the whole selection; the server runs the loop.

        The twin judges the declaration locally with the same body of rules
        the service applies, so both TUI modes refuse a bad request
        identically and nothing unassignable reaches the wire. What travels
        is values, identities and version assertions -- never sessions.
        """

        entity = self.model.entity(entity_name)
        self._require(entity, "update", context)
        validate_mass_update_request(self.model, entity_name, changes, targets)
        payload = _mutation_payload(
            self.model, entity, dict(changes), operation="update"
        )
        result = self.client.mass_update_records(
            entity_name,
            payload,
            [_wire_mass_target(target) for target in targets],
            acknowledge_warnings=sorted(acknowledged_warnings),
        )
        if len(result.outcomes) != len(targets):
            raise TideApiContractError(
                "server answered a different number of mass-update outcomes "
                "than targets sent"
            )
        return MassUpdateResult(
            outcomes=tuple(
                MassUpdateRowOutcome(
                    identity=target.identity,
                    status=outcome.status,
                    code=outcome.code,
                    message=outcome.message,
                    issues=_service_issues(outcome.issues),
                    notices=_service_issues(outcome.notices),
                    version=outcome.version,
                )
                for target, outcome in zip(targets, result.outcomes)
            ),
            updated=result.updated,
            refused=result.refused,
        )

    def delete(
        self,
        entity_name: str,
        identity: Any,
        context: RequestContext,
        *,
        expected_version: int | NullVersion | None = None,
    ) -> None:
        entity = self.model.entity(entity_name)
        self._require(entity, "delete", context)
        if _version_field(entity) is not None and expected_version is None:
            raise VersionPreconditionRequired(entity_name)
        self.client.delete_record(
            entity_name,
            identity,
            if_match=(
                '"null"'
                if isinstance(expected_version, NullVersion)
                else expected_version
            ),
        )

    def rollback(self, session: RecordSession) -> None:
        session.rollback()

    def _require(
        self,
        entity: NormalizedEntity,
        operation: str,
        context: RequestContext,
    ) -> None:
        if not self.security.can_access_entity(entity, operation, context):
            raise AuthorizationError(
                f"remote principal may not {operation} {entity.name}"
            )

    @staticmethod
    def _translate_validation(operation: Any) -> Any:
        try:
            return operation()
        except TideApiClientError as error:
            if error.code == "validation_failed":
                raise ValidationFailed(
                    _remote_validation_issues(error)
                ) from error
            raise


def _wire_mass_target(target: MassUpdateTarget) -> dict[str, Any]:
    """One target as the wire spells it: identity, and the If-Match words."""

    identity = target.identity
    wire: dict[str, Any] = {
        "identity": identity
        if isinstance(identity, (int, str)) and not isinstance(identity, bool)
        else str(identity)
    }
    if isinstance(target.expected_version, NullVersion):
        wire["version"] = "null"
    elif target.expected_version is not None:
        wire["version"] = target.expected_version
    return wire


def _service_issues(issues: Sequence[Any]) -> tuple[ValidationIssue, ...]:
    """Wire issues back into the dataclass every renderer already reads."""

    return tuple(
        ValidationIssue(
            issue.rule,
            issue.message,
            tuple(issue.fields),
            issue.severity,
        )
        for issue in issues
    )


def _remote_validation_issues(
    error: TideApiClientError,
) -> list[ValidationIssue]:
    """The server's own issues when the envelope carried them.

    Severity and rule ids must survive the HTTP hop, or a remote renderer
    cannot tell a warning it may acknowledge from an error it must fix. The
    flattened single issue remains only as the fallback for a server that
    sent none.
    """

    if error.issues:
        return list(error.issues)
    return [ValidationIssue("remote", str(error))]


class RemoteActionService:
    """ActionService-compatible execution over the TIDE HTTP client."""

    def __init__(self, client: TideApiClient) -> None:
        self.client = client

    def execute(
        self,
        entity_name: str,
        action_name: str,
        identity: Any,
        payload: Mapping[str, Any],
        _context: RequestContext,
        *,
        idempotency_key: str | None = None,
        expected_version: int | NullVersion | None = None,
        acknowledged_warnings: frozenset[str] = frozenset(),
    ) -> ActionOutcome:
        try:
            envelope = self.client.execute_action(
                entity_name,
                action_name,
                identity,
                payload,
                if_match=(
                    '"null"'
                    if isinstance(expected_version, NullVersion)
                    else expected_version
                ),
                idempotency_key=idempotency_key,
                acknowledge_warnings=sorted(acknowledged_warnings),
            )
        except TideApiClientError as error:
            if error.code == "validation_failed":
                raise ValidationFailed(
                    _remote_validation_issues(error)
                ) from error
            raise
        return ActionOutcome(record=envelope.values, notices=envelope.notices)

    def execute_selection(
        self,
        entity_name: str,
        action_name: str,
        targets: Sequence[MassUpdateTarget],
        payload: Mapping[str, Any],
        _context: RequestContext,
        *,
        idempotency_key: str | None = None,
        acknowledged_warnings: frozenset[str] = frozenset(),
    ) -> ActionSelectionResult:
        """One request for the whole selection; the server runs the loop.

        The twin judges the declaration locally with the service's own rules,
        so both terminal modes refuse a bad request alike and nothing the
        declaration refuses reaches the wire.
        """

        validate_selection_request(
            self.client.model, entity_name, action_name, targets
        )
        result = self.client.execute_action_selection(
            entity_name,
            action_name,
            [_wire_mass_target(target) for target in targets],
            payload,
            idempotency_key=idempotency_key,
            acknowledge_warnings=sorted(acknowledged_warnings),
        )
        if len(result.outcomes) != len(targets):
            raise TideApiContractError(
                "server answered a different number of action outcomes "
                "than targets sent"
            )
        return ActionSelectionResult(
            outcomes=tuple(
                ActionRowOutcome(
                    identity=target.identity,
                    status=outcome.status,
                    code=outcome.code,
                    message=outcome.message,
                    issues=_service_issues(outcome.issues),
                    notices=_service_issues(outcome.notices),
                    version=outcome.version,
                )
                for target, outcome in zip(targets, result.outcomes)
            ),
            executed=result.executed,
            refused=result.refused,
        )


class RemoteAuditHistoryService:
    """AuditHistoryReader-compatible access over authenticated HTTP."""

    def __init__(
        self,
        client: TideApiClient,
        session: TideSessionInfo,
    ) -> None:
        self.client = client
        self.session = session

    def can_view(self, entity_name: str, _context: RequestContext) -> bool:
        capabilities = self.session.entities.get(entity_name)
        return bool(capabilities and capabilities.audit)

    def for_record(
        self,
        entity_name: str,
        identity: Any,
        context: RequestContext,
        *,
        limit: int = 100,
    ) -> tuple[AuditEvent, ...]:
        if not self.can_view(entity_name, context):
            raise AuthorizationError(
                f"remote principal may not audit {entity_name}"
            )
        return self.client.audit_history(entity_name, identity, limit=limit)


class RemoteReportService:
    """ReportService-compatible access to server-authorized report documents."""

    def __init__(
        self,
        client: TideApiClient,
        session: TideSessionInfo,
    ) -> None:
        self.client = client
        self.session = session

    def can_generate(
        self,
        report_name: str,
        _context: RequestContext,
    ) -> bool:
        return report_name in self.session.reports

    def build_for_record(
        self,
        report_name: str,
        identity: Any,
        _context: RequestContext,
        *,
        generated_at: datetime | None = None,
    ) -> ReportDocument:
        if generated_at is not None:
            raise ValueError("remote report generation timestamp is server-owned")
        return self.client.build_report_for_record(report_name, identity)

    def build(
        self,
        report_name: str,
        parameters: Mapping[str, Any],
        _context: RequestContext,
        *,
        generated_at: datetime | None = None,
    ) -> ReportDocument:
        if generated_at is not None:
            raise ValueError("remote report generation timestamp is server-owned")
        return self.client.build_report(report_name, parameters)


def _mutation_payload(
    model: ApplicationModel,
    entity: NormalizedEntity,
    values: Mapping[str, Any],
    *,
    operation: str,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for field_name, value in values.items():
        if field_name not in entity.fields or value is PROTECTED:
            continue
        field = entity.field(field_name)
        metadata = field.metadata
        if (
            metadata.get("primary_key")
            or metadata.get("computed")
            or metadata.get("readonly")
            or metadata.get("write", "normal") != "normal"
        ):
            continue
        if metadata["type"] == "collection":
            if operation not in metadata.get("cascade", ()) or not field.target_entity:
                continue
            target = model.entity(field.target_entity)
            inverse = metadata.get("inverse")
            result[field_name] = [
                _nested_payload(model, target, item, excluded_field=inverse)
                for item in (value or ())
            ]
        else:
            result[field_name] = deepcopy(value)
    return result


def _nested_payload(
    model: ApplicationModel,
    entity: NormalizedEntity,
    values: Mapping[str, Any],
    *,
    excluded_field: str | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for field_name, value in values.items():
        if field_name == excluded_field or field_name not in entity.fields:
            continue
        field = entity.field(field_name)
        metadata = field.metadata
        if value is PROTECTED or metadata.get("computed"):
            continue
        if metadata.get("primary_key"):
            if value is not None:
                result[field_name] = deepcopy(value)
            continue
        if metadata.get("readonly") or metadata.get("write", "normal") != "normal":
            continue
        if metadata["type"] == "collection":
            if "update" not in metadata.get("cascade", ()) or not field.target_entity:
                continue
            target = model.entity(field.target_entity)
            result[field_name] = [
                _nested_payload(
                    model,
                    target,
                    item,
                    excluded_field=metadata.get("inverse"),
                )
                for item in (value or ())
            ]
        else:
            result[field_name] = deepcopy(value)
    return result


def _primary_key(entity: NormalizedEntity) -> NormalizedField:
    return entity.primary_key


def _version_field(entity: NormalizedEntity) -> NormalizedField | None:
    return entity.version_field


def _wire_if_match(
    entity: NormalizedEntity,
    expected: int | None,
) -> str | int | None:
    """Spell a loaded version for the wire.

    A None on a versioned entity here is a loaded NULL token, not a missing
    precondition -- the session carried what the read observed -- and the
    wire spells that assertion "null".
    """

    if _version_field(entity) is None:
        return None
    return '"null"' if expected is None else expected


def _etag_version(
    etag: str | None,
    entity: NormalizedEntity,
    values: Mapping[str, Any],
) -> int | None:
    if etag and len(etag) >= 3 and etag.startswith('"') and etag.endswith('"'):
        try:
            return int(etag[1:-1])
        except ValueError:
            pass
    version = _version_field(entity)
    value = values.get(version.name) if version else None
    return int(value) if value is not None else None
