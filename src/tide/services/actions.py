"""First-class domain action execution through secured record services."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import inspect
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from tide.compiler.expressions import EVALUATION_ERRORS, evaluate_expression
from tide.compiler.normalized import ApplicationModel
from tide.runtime.context import RequestContext
from tide.runtime.errors import (
    ActionDisabled,
    ActionSelectionError,
    ActionWriteError,
    ActionStoreError,
    ConcurrencyError,
    IdempotencyConflict,
    NotFoundError,
    NullVersion,
    TideRuntimeError,
    ValidationFailed,
    ValidationIssue,
    VersionPreconditionRequired,
)
from tide.runtime.parameters import coerce_parameters
from tide.security.engine import SecurityEngine
from tide.services.action_store import (
    ActionAuditEvent,
    ActionExecutionStore,
    AuditOutcome,
    IdempotencyRecord,
    IdempotencyStatus,
    serialize_action_value,
)
from tide.services.records import (
    MASS_UPDATE_TARGET_LIMIT,
    MassUpdateTarget,
    MutationSource,
    RecordsService,
)

ActionHandler = Callable[..., Any]
"""``handler(record, context, payload)``, or with a fourth argument, ``records``.

A handler that takes the fourth is handed an `ActionRecords`: it may then
write other records, and runs inside a unit of work its row's own commit
closes. One that takes three keeps the path every handler had before.
"""


class ActionRecords:
    """What a handler is handed to read and write OTHER records (ruled "W1 A").

    Every write is the person's own save -- their permissions, the target's
    locks, validations and warning gate, its generated values and its trail
    -- made inside the unit of work the row's own commit closes, so the row
    and everything its handler wrote land together or not at all. Warnings
    the person acknowledged for the action are acknowledged here too, by
    rule id; the info notices the writes raise ride the action's outcome.

    The action's own record is not reachable through here: the handler
    changes that in place, as handlers always have, and a second save of it
    would race the one the action makes. Files are a person's to attach:
    no save inside the unit changes one (`RecordsService.commit` says so).
    """

    def __init__(
        self,
        records: RecordsService,
        context: RequestContext,
        acknowledged_warnings: frozenset[str],
        own: tuple[str, Any],
    ) -> None:
        self._records = records
        self._context = context
        self._acknowledged = acknowledged_warnings
        self._own = own
        self.notices: list[ValidationIssue] = []

    def get(self, entity: str, identity: Any) -> dict[str, Any]:
        """Another record, as the person may read it."""

        return self._records.get(entity, identity, self._context)

    def create(self, entity: str, values: Mapping[str, Any]) -> dict[str, Any]:
        """Create a record as the person would, and answer it as stored."""

        return self._save(self._records.create(entity, self._context, values))

    def update(
        self, entity: str, identity: Any, changes: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Change another record as the person would, and answer it as stored."""

        own_entity, own_identity = self._own
        if entity == own_entity and str(identity) == str(own_identity):
            raise ActionWriteError(
                "an action's handler changes its own record in place, "
                "not through records"
            )
        session = self._records.begin_edit(entity, identity, self._context)
        for field_name, value in changes.items():
            session.set(field_name, value)
        return self._save(session)

    def _save(self, session: Any) -> dict[str, Any]:
        stored = self._records.commit(
            session,
            self._context,
            acknowledged_warnings=self._acknowledged,
        )
        self.notices.extend(session.notices)
        return stored


def _takes_records(handler: Callable[..., Any]) -> bool:
    """Whether a handler asks for the writer: four named positional parameters.

    Counted rather than tried, so a handler is never called twice; a bare
    ``*args`` does not count, because a wrapper passing its arguments on to
    a three-argument handler would then be handed one too many.
    """

    try:
        parameters = inspect.signature(handler).parameters.values()
    except (TypeError, ValueError):
        return False
    positional = [
        parameter
        for parameter in parameters
        if parameter.kind
        in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 4


@dataclass(frozen=True, slots=True)
class ActionOutcome:
    """The stored record an action produced, and what remains to be said.

    Notices are the commit's info-severity issues plus the warnings the
    caller acknowledged; a replayed execution carries none, because no
    validation ran.
    """

    record: dict[str, Any]
    notices: tuple[ValidationIssue, ...] = ()


@dataclass(frozen=True, slots=True)
class ActionRowOutcome:
    """One selected row's answer: executed, or refused with the one-record reason."""

    identity: Any
    status: str
    code: str | None = None
    message: str | None = None
    issues: tuple[ValidationIssue, ...] = ()
    notices: tuple[ValidationIssue, ...] = ()
    version: int | None = None


@dataclass(frozen=True, slots=True)
class ActionSelectionResult:
    """Per-row outcomes in request order, with the counts already summed."""

    outcomes: tuple[ActionRowOutcome, ...]
    executed: int
    refused: int


def validate_selection_request(
    model: ApplicationModel,
    entity_name: str,
    action_name: str,
    targets: Sequence[MassUpdateTarget],
) -> Mapping[str, Any]:
    """Every declaration-level check a selection must pass before row one.

    A module function so the local service and the remote twin judge a
    request with the same rules, and both terminal modes refuse it alike.
    """

    entity = model.entity(entity_name)
    action = entity.actions.get(action_name)
    if action is None:
        raise NotFoundError(f"action {entity_name}.{action_name} was not found")
    if action.get("selection", "single") != "multiple":
        raise ActionSelectionError(
            f"action {entity_name}.{action_name} is not offered over a selection"
        )
    if not targets:
        raise ActionSelectionError(
            "an action over a selection requires at least one target"
        )
    if len(targets) > MASS_UPDATE_TARGET_LIMIT:
        raise ActionSelectionError(
            "an action over a selection accepts at most "
            f"{MASS_UPDATE_TARGET_LIMIT} targets"
        )
    return action


class ActionService:
    def __init__(
        self,
        model: ApplicationModel,
        records: RecordsService,
        security: SecurityEngine | None = None,
        *,
        execution_store: ActionExecutionStore | None = None,
        clock: Callable[[], datetime] | None = None,
        event_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self.model = model
        self.records = records
        self.security = security or records.security
        # Read from the records service, never written back to it. The line
        # that used to follow this one -- `records.audit_store = ...` --
        # retargeted the caller's audit sink as a side effect of constructing
        # an action service, so a second `ActionService` over the same records
        # moved where CRUD audit went and left the first one disagreeing about
        # it. Every composition site in the tree already passed the same store
        # to both, which is what makes it wiring rather than a fixup.
        self.execution_store = execution_store or records.audit_store
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._event_id_factory = event_id_factory or (lambda: str(uuid4()))
        self._handlers: dict[str, ActionHandler] = {}
        self._writing: set[str] = set()

    def register(self, reference: str, handler: ActionHandler) -> None:
        self._handlers[reference] = handler
        if _takes_records(handler):
            self._writing.add(reference)
        else:
            self._writing.discard(reference)

    @property
    def registered_handlers(self) -> frozenset[str]:
        """Return the references an application runtime hook has registered."""

        return frozenset(self._handlers)

    def execute(
        self,
        entity_name: str,
        action_name: str,
        identity: Any,
        payload: Mapping[str, Any],
        context: RequestContext,
        *,
        idempotency_key: str | None = None,
        expected_version: int | NullVersion | None = None,
        acknowledged_warnings: frozenset[str] = frozenset(),
    ) -> ActionOutcome:
        entity = self.model.entity(entity_name)
        action = entity.actions.get(action_name)
        if action is None:
            raise NotFoundError(f"action {entity_name}.{action_name} was not found")
        self.security.authorize_action(entity, action, context)

        key = _validate_idempotency_key(idempotency_key)
        audit = (
            self._begin_audit(
                entity_name,
                action_name,
                identity,
                context,
                key,
            )
            if action.get("audit", True)
            else None
        )
        claimed: IdempotencyRecord | None = None
        outcome = AuditOutcome.SUCCEEDED
        notices: tuple[ValidationIssue, ...] = ()
        try:
            # The declaration is the payload contract for every door: typed
            # values and their string forms land identically, defaults fill,
            # and an action declaring nothing accepts nothing. Coercion runs
            # before the fingerprint so two spellings of one request replay
            # as one request.
            payload = coerce_parameters(
                action.get("parameters") or {},
                payload,
                rule="action_parameter",
            )
            fingerprint = (
                _fingerprint(entity_name, action_name, identity, payload, context)
                if key is not None
                else None
            )
            if key is not None and not action.get("idempotent"):
                raise IdempotencyConflict(
                    "action does not declare idempotent execution"
                )

            previous = (
                self.execution_store.get_idempotency(key) if key is not None else None
            )
            if previous is not None:
                result = self._replay(previous, str(fingerprint), context)
                outcome = AuditOutcome.REPLAYED
            else:
                session = self.records.begin_action(entity_name, identity, context)
                if expected_version is not None:
                    # NULL_VERSION asserts a token that was never written;
                    # it binds as None, which the write compares IS NULL.
                    asserted = (
                        None
                        if isinstance(expected_version, NullVersion)
                        else expected_version
                    )
                    if session.expected_version != asserted:
                        raise ConcurrencyError(
                            asserted,
                            session.expected_version,
                        )
                    session.expected_version = asserted
                condition = action.get("enabled_when")
                if condition:
                    try:
                        enabled = bool(
                            evaluate_expression(
                                condition,
                                self.records.rule_values(
                                    entity_name, session.values, context
                                ),
                            )
                        )
                    except EVALUATION_ERRORS as error:
                        # `action_state` withholds the button for this record;
                        # a caller who bypasses it gets the same refusal.
                        raise ActionDisabled(
                            f"action {entity_name}.{action_name} is disabled:"
                            " its condition could not be evaluated"
                        ) from error
                    if not enabled:
                        raise ActionDisabled(
                            f"action {entity_name}.{action_name} is disabled"
                        )
                reference = action["execute"]
                handler = self._handlers.get(reference)
                if handler is None:
                    raise RuntimeError(f"no action handler registered for {reference}")

                replayed = False
                if key is not None:
                    claim = self.execution_store.claim_idempotency(
                        IdempotencyRecord(
                            key=key,
                            fingerprint=str(fingerprint),
                            entity=entity_name,
                            identity=identity,
                            principal=context.principal.identifier,
                            correlation_id=context.correlation_id,
                            status=IdempotencyStatus.IN_PROGRESS,
                            started_at=self._now(),
                        )
                    )
                    if claim.acquired:
                        claimed = claim.record
                    else:
                        result = self._replay(
                            claim.record,
                            str(fingerprint),
                            context,
                        )
                        outcome = AuditOutcome.REPLAYED
                        replayed = True

                if not replayed and reference in self._writing:
                    # The row's own commit closes the unit its handler's
                    # writes joined: all of it lands, or none of it does.
                    with self.records.unit_of_work() as unit:
                        writer = ActionRecords(
                            unit,
                            context,
                            acknowledged_warnings,
                            (entity_name, session.identity),
                        )
                        handler(session.values, context, payload, writer)
                        result = unit.commit(
                            session,
                            context,
                            source=MutationSource.ACTION,
                            acknowledged_warnings=acknowledged_warnings,
                        )
                    notices = tuple(writer.notices) + session.notices
                elif not replayed:
                    handler(session.values, context, payload)
                    result = self.records.commit(
                        session,
                        context,
                        source=MutationSource.ACTION,
                        acknowledged_warnings=acknowledged_warnings,
                    )
                    notices = session.notices
                if not replayed:
                    if claimed is not None:
                        self.execution_store.complete_idempotency(
                            claimed.key,
                            claimed.fingerprint,
                            finished_at=self._now(),
                        )
        except Exception as error:
            self._record_failure(claimed, audit, error)
            raise

        self._finish_audit(audit, outcome=outcome)
        return ActionOutcome(record=result, notices=notices)

    def execute_selection(
        self,
        entity_name: str,
        action_name: str,
        targets: Sequence[MassUpdateTarget],
        payload: Mapping[str, Any],
        context: RequestContext,
        *,
        idempotency_key: str | None = None,
        acknowledged_warnings: frozenset[str] = frozenset(),
    ) -> ActionSelectionResult:
        """Run one action on each selected row, answering row by row.

        The one-record execution run N times (ruled "S1 A, S2 A"): every
        per-record rule -- `enabled_when`, the locks, validation, the warning
        gate, versions, audit -- meets each row as it would one click on that
        record, and each row is its own commit, so a refusal costs its
        siblings nothing. Only what is wrong with the request itself refuses
        the whole call: the declaration, the person's permission, a
        parameter that does not type. The parameters are typed once, for
        the whole set.

        An idempotency key covers the request: each row's own key is derived
        from it and the row's identity, so a retried request answers the
        rows that already ran from the record of them and runs the rest.
        """

        entity = self.model.entity(entity_name)
        action = validate_selection_request(
            self.model, entity_name, action_name, targets
        )
        self.security.authorize_action(entity, action, context)
        key = _validate_idempotency_key(idempotency_key)
        typed = coerce_parameters(
            action.get("parameters") or {},
            payload,
            rule="action_parameter",
        )
        version_field = entity.version_field
        outcomes: list[ActionRowOutcome] = []
        for target in targets:
            try:
                if version_field is not None and target.expected_version is None:
                    raise VersionPreconditionRequired(entity.name)
                done = self.execute(
                    entity_name,
                    action_name,
                    target.identity,
                    typed,
                    context,
                    idempotency_key=(
                        _row_key(key, target.identity) if key is not None else None
                    ),
                    expected_version=target.expected_version,
                    acknowledged_warnings=acknowledged_warnings,
                )
            except ValidationFailed as error:
                outcomes.append(
                    ActionRowOutcome(
                        identity=target.identity,
                        status="refused",
                        code=error.code,
                        message=str(error),
                        issues=tuple(error.issues),
                    )
                )
                continue
            except TideRuntimeError as error:
                outcomes.append(
                    ActionRowOutcome(
                        identity=target.identity,
                        status="refused",
                        code=error.code,
                        message=str(error),
                    )
                )
                continue
            version = (
                done.record.get(version_field.name)
                if version_field is not None
                else None
            )
            outcomes.append(
                ActionRowOutcome(
                    identity=target.identity,
                    status="executed",
                    notices=done.notices,
                    version=version if isinstance(version, int) else None,
                )
            )
        executed = sum(1 for outcome in outcomes if outcome.status == "executed")
        return ActionSelectionResult(
            outcomes=tuple(outcomes),
            executed=executed,
            refused=len(outcomes) - executed,
        )

    def _replay(
        self,
        previous: IdempotencyRecord,
        fingerprint: str,
        context: RequestContext,
    ) -> dict[str, Any]:
        if previous.fingerprint != fingerprint:
            raise IdempotencyConflict(
                "idempotency key was reused for a different request"
            )
        if previous.status is IdempotencyStatus.IN_PROGRESS:
            raise IdempotencyConflict("idempotent execution is still in progress")
        if previous.status is IdempotencyStatus.FAILED:
            raise IdempotencyConflict(
                "previous idempotent execution failed and requires reconciliation"
            )
        return self.records.get(previous.entity, previous.identity, context)

    def _begin_audit(
        self,
        entity: str,
        action: str,
        identity: Any,
        context: RequestContext,
        idempotency_key: str | None,
    ) -> ActionAuditEvent:
        event = ActionAuditEvent(
            event_id=self._event_id_factory(),
            entity=entity,
            action=action,
            identity=identity,
            principal=context.principal.identifier,
            channel=str(context.channel),
            correlation_id=context.correlation_id,
            started_at=self._now(),
            idempotency_key_hash=(
                hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
                if idempotency_key is not None
                else None
            ),
        )
        self.execution_store.begin_audit(event)
        return event

    def _finish_audit(
        self,
        event: ActionAuditEvent | None,
        *,
        outcome: AuditOutcome,
        error_code: str | None = None,
    ) -> None:
        if event is None:
            return
        self.execution_store.finish_audit(
            event.event_id,
            outcome=outcome,
            finished_at=self._now(),
            error_code=error_code,
        )

    def _record_failure(
        self,
        claimed: IdempotencyRecord | None,
        audit: ActionAuditEvent | None,
        error: Exception,
    ) -> None:
        error_code = (
            error.code if isinstance(error, TideRuntimeError) else "internal_error"
        )
        store_error: Exception | None = None
        if claimed is not None:
            try:
                self.execution_store.fail_idempotency(
                    claimed.key,
                    claimed.fingerprint,
                    finished_at=self._now(),
                    error_code=error_code,
                )
            except Exception as persistence_error:  # preserve fail-closed state errors
                store_error = persistence_error
        try:
            self._finish_audit(
                audit,
                outcome=(
                    AuditOutcome.CONFLICT
                    if isinstance(error, IdempotencyConflict)
                    else AuditOutcome.FAILED
                ),
                error_code=error_code,
            )
        except Exception as persistence_error:
            store_error = store_error or persistence_error
        if store_error is not None:
            raise store_error from error

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ActionStoreError("action store timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)


def _fingerprint(
    entity: str,
    action: str,
    identity: Any,
    payload: Mapping[str, Any],
    context: RequestContext,
) -> str:
    serialized = serialize_action_value(
        {
            "principal": context.principal.identifier,
            "entity": entity,
            "action": action,
            "identity": identity,
            "payload": payload,
        }
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _row_key(key: str, identity: Any) -> str:
    """One selected row's key, derived from the request's and the row's identity.

    A hash, so any request key a caller may send yields a key the store
    accepts; `repr` keeps the integer 5 and the string "5" apart.
    """

    digest = hashlib.sha256(f"{key}\x1f{identity!r}".encode("utf-8")).hexdigest()
    return f"selection:{digest}"


def _validate_idempotency_key(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 255:
        raise IdempotencyConflict(
            "idempotency keys must be non-empty strings of at most 255 characters"
        )
    return value
