"""Secured, UI-independent record and query services."""

from __future__ import annotations

from contextlib import contextmanager
from copy import copy, deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from enum import StrEnum
import re
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence
from uuid import UUID, uuid4

from tide.compiler.expressions import (
    EVALUATION_ERRORS,
    evaluate_expression,
    expression_paths,
)
from tide.appearance import GuardedConditionValues, record_appearance
from tide.compiler.normalized import (
    ApplicationModel,
    NormalizedEntity,
    NormalizedField,
    collection_is_associated,
    collection_is_owned,
    field_is_writable,
)
from tide.data.repository import (
    FILTER_OPERATORS,
    CriteriaWalk,
    DeleteCollection,
    DeletedRecord,
    DeleteReference,
    FilterCondition as FilterCondition,
    QuerySpec,
    RelationshipLoad,
    RelationshipLoadPlan,
    Repository,
    RowPolicyMismatch,
    SoftDeleteMarker,
    SummaryRequest,
    WriteIntegrityError,
    soft_delete_marker,
    SortField,
)
from tide.calculated import (
    AssociatedRows,
    CalculatedField,
    Walk,
    calculate,
    calculated_fields,
    entities_reached,
)
from tide.presentation import line_locks
from tide.walks import (
    expression_walks,
    held_copy,
    rows_reached,
    held_this_value,
    state_walks,
    this_path_field,
    unfollowed,
)
from tide.model.source import SUMMARIZABLE_FIELD_TYPES, SUMMARY_FUNCTIONS
from tide.display import display_fields, record_display
from tide.labels import declared_values
from tide.runtime.context import RequestContext
from tide.runtime.errors import (
    ActionWriteError,
    AuthorizationError,
    ConcurrencyError,
    ImmutableFieldError,
    InvalidQueryCursor,
    MassAssignmentError,
    NotFoundError,
    NullVersion,
    RelationshipExpansionLimit,
    ValidationFailed,
    ValidationIssue,
    VersionPreconditionRequired,
    QueryFieldError,
)
from tide.security.engine import PROTECTED, SecurityEngine
from tide.services.attachments import (
    AttachmentService,
    claim_plan,
    file_fields,
    released_guids,
)
from tide.services.cursors import (
    CURSOR_VERSION,
    CursorShape,
    CursorState,
    CursorStore,
    InMemoryCursorStore,
    QueryPage,
)
from tide.services.references import ReferenceDisplays
from tide.services.action_store import (
    ActionExecutionStore,
    AuditFieldChange,
    AuditValueMode,
    InMemoryActionExecutionStore,
    RecordAuditEvent,
    RecordAuditOperation,
    serialize_action_value,
)
from tide.sessions.record_session import RecordSession


_MAX_AUDIT_VALUE_BYTES = 4_096


class MutationSource(StrEnum):
    USER = "user"
    ACTION = "action"
    SYSTEM = "system"


Generator = Callable[[dict[str, Any], RequestContext, Repository], Any]


@dataclass(frozen=True, slots=True)
class SaveEvent:
    """What an entity's save hook is handed (``on_save:``; XAF's OnSaving).

    ``record`` is the record as the save holds it -- typed, with the change
    rules run and its own lines in it -- and is changed in place: what the
    hook leaves there is what the save goes on with, checked as the
    person's own edit is. ``stored`` is the record as stored, its lines
    included; None for a record not stored yet. ``read`` answers another
    record's own fields as stored, nothing withheld, as a rule reads what
    it walks to; None when there is no such record. Nothing here writes:
    the hook changes its record and its own lines, and nothing else.
    """

    entity: str
    record: dict[str, Any]
    stored: Mapping[str, Any] | None
    context: RequestContext
    read: Callable[[str, Any], dict[str, Any] | None]

    @property
    def is_new(self) -> bool:
        return self.stored is None


SaveHook = Callable[[SaveEvent], None]
ValidationHandler = Callable[[SaveEvent], bool]
"""A validation's ``handler:``: whether the rule holds for the record saved."""
# The rows a row policy's check walked to, by (entity, identity, the
# entities being judged when it was read -- None when read as stored).
PolicyRowCache = dict[tuple[str, Any, frozenset[str] | None], dict[str, Any]]

# Selection-only by design, so the bound is generous for a hand-made
# selection and still keeps one request's outcome report readable.
MASS_UPDATE_TARGET_LIMIT = 1_000


@dataclass(frozen=True, slots=True)
class MassUpdateTarget:
    """One selected row: its identity, and the version the caller observed."""

    identity: Any
    expected_version: int | NullVersion | None = None


@dataclass(frozen=True, slots=True)
class MassUpdateRowOutcome:
    """One row's answer: updated, or refused with the single-record reason."""

    identity: Any
    status: str
    code: str | None = None
    message: str | None = None
    issues: tuple[ValidationIssue, ...] = ()
    notices: tuple[ValidationIssue, ...] = ()
    version: int | None = None


@dataclass(frozen=True, slots=True)
class MassUpdateResult:
    """Per-row outcomes in request order, with the counts already summed."""

    outcomes: tuple[MassUpdateRowOutcome, ...]
    updated: int
    refused: int


def require_mass_assignable(
    model: ApplicationModel, entity_name: str, changes: Mapping[str, Any]
) -> None:
    """The declaration gate: which fields a mass update may name.

    A module function so the local service and the remote twin judge a
    request with the same body of rules -- both TUI modes must refuse a
    bad request identically, and nothing unassignable should ever reach
    the wire.
    """

    entity = model.entity(entity_name)
    if not changes:
        raise MassAssignmentError("mass update requires at least one field")
    refused = sorted(
        name
        for name in changes
        if name not in entity.fields
        or entity.field(name).metadata["type"] == "collection"
        or not field_is_writable(entity.field(name), "update")
    )
    if refused:
        raise MassAssignmentError(
            "mass update cannot assign: " + ", ".join(refused)
        )


def validate_mass_update_request(
    model: ApplicationModel,
    entity_name: str,
    changes: Mapping[str, Any],
    targets: Sequence[MassUpdateTarget],
) -> None:
    """Every declaration-level check a mass update must pass before row one."""

    require_mass_assignable(model, entity_name, changes)
    if not targets:
        raise MassAssignmentError("mass update requires at least one target")
    if len(targets) > MASS_UPDATE_TARGET_LIMIT:
        raise MassAssignmentError(
            f"mass update accepts at most {MASS_UPDATE_TARGET_LIMIT} targets"
        )


class RecordsService:
    def __init__(
        self,
        model: ApplicationModel,
        repository: Repository,
        security: SecurityEngine | None = None,
        cursor_store: CursorStore | None = None,
        relationship_max_depth: int = 3,
        relationship_max_items: int = 1_000,
        audit_store: ActionExecutionStore | None = None,
        clock: Callable[[], datetime] | None = None,
        event_id_factory: Callable[[], str] | None = None,
        attachments: AttachmentService | None = None,
    ) -> None:
        if relationship_max_depth < 1:
            raise ValueError("relationship expansion depth must be positive")
        if relationship_max_items < 1:
            raise ValueError("relationship expansion item limit must be positive")
        self.model = model
        self.repository = repository
        self.security = security or SecurityEngine(model)
        self.cursor_store = (
            cursor_store if cursor_store is not None else InMemoryCursorStore()
        )
        self.relationship_max_depth = relationship_max_depth
        self.relationship_max_items = relationship_max_items
        self._calculated_cache: dict[str, tuple[CalculatedField, ...]] = {}
        self._rule_calculation_cache: dict[str, frozenset[str]] = {}
        self._rule_walk_cache: dict[str, dict[Walk, frozenset[str]]] = {}
        self._stored_walk_cache: dict[str, dict[Walk, frozenset[str]]] = {}
        self._state_walk_cache: dict[str, dict[Walk, frozenset[str]]] = {}
        self._change_walk_cache: dict[
            tuple[str, int], tuple[dict[Walk, frozenset[str]], frozenset[str]]
        ] = {}
        self._criteria_reach_cache: dict[
            tuple[tuple[str, tuple[str, ...]], ...],
            tuple[
                tuple[tuple[str, tuple[CriteriaWalk, ...]], ...],
                frozenset[tuple[str, str]],
            ],
        ] = {}
        self.audit_store = audit_store or InMemoryActionExecutionStore()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._event_id_factory = event_id_factory or (lambda: str(uuid4()))
        self._generators: dict[str, Generator] = {}
        self._save_hooks: dict[str, SaveHook] = {}
        self._validations: dict[str, ValidationHandler] = {}
        self.attachments = attachments
        # Set only on the copy `unit_of_work` hands out: the trail events
        # that cannot join the unit's transaction wait here for it to commit.
        self._unit_trail: list[RecordAuditEvent] | None = None

    @contextmanager
    def unit_of_work(self) -> Iterator[RecordsService]:
        """Several saves that land together or not at all.

        Yields this service bound to one repository unit of work: every
        read and save made through what it yields joins the unit, and the
        unit commits only if the block ends cleanly. The trail follows the
        records it describes -- an event that can join the unit's
        transaction is written in it; one that cannot (the process-local
        trail legacy mode keeps, or the in-memory adapter, which has no
        transaction to hand over) waits for the unit to commit and is
        dropped with it when it does not. A save inside a unit attaches no
        files: the file store is a second store a unit cannot hold.

        Inside a unit already, this joins it, as the repository's own scope
        does: an operation built from smaller ones is still one commit.
        """

        if self._unit_trail is not None:
            yield self
            return
        trail: list[RecordAuditEvent] = []
        with self.repository.transaction() as unit:
            bound = copy(self)
            bound.repository = unit
            bound._unit_trail = trail
            yield bound
        for event in trail:
            self.audit_store.record_audit(event)

    def register_generator(self, reference: str, generator: Generator) -> None:
        self._generators[reference] = generator

    @property
    def registered_generators(self) -> frozenset[str]:
        """Return the references an application runtime hook has registered."""

        return frozenset(self._generators)

    def register_save_hook(self, reference: str, hook: SaveHook) -> None:
        """Register the function an entity's ``on_save:`` names."""

        self._save_hooks[reference] = hook

    @property
    def registered_save_hooks(self) -> frozenset[str]:
        """Return the save hooks an application runtime hook has registered."""

        return frozenset(self._save_hooks)

    def register_validation(self, reference: str, handler: ValidationHandler) -> None:
        """Register the function a validation's ``handler:`` names."""

        self._validations[reference] = handler

    @property
    def registered_validations(self) -> frozenset[str]:
        """Return the validation handlers an application runtime hook has registered."""

        return frozenset(self._validations)

    def create(
        self,
        entity_name: str,
        context: RequestContext,
        values: Mapping[str, Any] | None = None,
    ) -> RecordSession:
        entity = self.model.entity(entity_name)
        self.security.authorize_entity(entity, "create", context)
        defaults = self._new_row_values(entity, context)
        initial = deepcopy(defaults)
        initial.update(deepcopy(dict(values or {})))
        version_field = _version_field(entity)
        return RecordSession(
            entity=entity_name,
            identity=initial.get(_primary_key(entity)),
            original=defaults,
            values=initial,
            expected_version=initial.get(version_field) if version_field else None,
            is_new=True,
        )

    def new_record_values(
        self, entity_name: str, context: RequestContext
    ) -> dict[str, Any]:
        """What a create form opens with: the record's defaults, worked
        out now for this caller, minus what the caller may not read."""

        entity = self.model.entity(entity_name)
        self.security.authorize_entity(entity, "create", context)
        return self._readable_values(
            entity, self._new_row_values(entity, context), context
        )

    def new_line_values(
        self, entity_name: str, collection: str, context: RequestContext
    ) -> dict[str, Any]:
        """What a new line of one of a record's own collections starts with.

        A line arrives through its owner -- the save of the record is what
        adds it, and a line entity's own create grant decides nothing there
        -- so the owner's grant to be made or changed is what is asked.
        The owner reference itself is the save's to set.
        """

        entity = self.model.entity(entity_name)
        field = entity.fields.get(collection)
        if (
            field is None
            or field.metadata.get("type") != "collection"
            or not field.target_entity
            or not collection_is_owned(field)
        ):
            raise NotFoundError(f"{entity_name} owns no collection {collection!r}")
        if not (
            self.security.can_access_entity(entity, "create", context)
            or self.security.can_access_entity(entity, "update", context)
        ):
            raise AuthorizationError(
                f"{context.principal.identifier!r} may not add {collection} "
                f"lines to {entity_name}"
            )
        target = self.model.entity(field.target_entity)
        values = self._new_row_values(target, context)
        values.pop(str(field.metadata.get("inverse")), None)
        return self._readable_values(target, values, context)

    def preview_change(
        self,
        entity_name: str,
        field_name: str,
        values: Mapping[str, Any],
        context: RequestContext,
        *,
        identity: Any = None,
        collection: str | None = None,
        line: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """What else a record being edited changes to, now one field has.

        The change rules ``field_name`` sets off, run over the record as its
        form holds it -- ``values`` laid over the stored record, or over
        what a new one starts with -- and nothing is stored. Naming one of
        the record's own ``collection`` asks it of a ``line`` of that
        instead, whose rules read the record as edited. Only the fields the
        rules changed come back, and of those only what the caller may read.

        The field just changed is the only one taken as the person's: a form
        is answered at the moment of the edit, as XAF's OnChanged is, and
        what it shows is what the save then finds. A rule that cannot be
        worked out yet is left as it is; the save names it.
        """

        entity = self.model.entity(entity_name)
        if identity is not None:
            record = deepcopy(self.begin_edit(entity_name, identity, context).values)
        else:
            self.security.authorize_entity(entity, "create", context)
            record = self._new_row_values(entity, context)
        stored = deepcopy(record)
        record.update(deepcopy(dict(values)))
        owner: tuple[str, dict[str, Any]] | None = None
        if collection is None:
            subject_entity, subject = entity, record
        else:
            field = entity.fields.get(collection)
            if (
                field is None
                or field.metadata.get("type") != "collection"
                or not field.target_entity
                or not collection_is_owned(field)
            ):
                raise NotFoundError(f"{entity_name} owns no collection {collection!r}")
            subject_entity = self.model.entity(field.target_entity)
            edited = dict(line or {})
            key = _primary_key(subject_entity)
            stored_line: dict[str, Any] | None = next(
                (
                    deepcopy(dict(item))
                    for item in stored.get(collection) or ()
                    if isinstance(item, Mapping)
                    and edited.get(key) is not None
                    and item.get(key) == edited.get(key)
                ),
                None,
            )
            subject = (
                stored_line
                if stored_line is not None
                else self._new_row_values(subject_entity, context)
            )
            subject.update(deepcopy(edited))
            inverse = field.metadata.get("inverse")
            if inverse:
                owner = (str(inverse), self._held(entity, record))
        if field_name not in subject_entity.fields:
            raise NotFoundError(f"{subject_entity.name} has no field {field_name!r}")
        if not field_is_writable(
            subject_entity.field(field_name), "update"
        ) or not self.security.can_write_field(subject_entity.name, field_name, context):
            raise AuthorizationError(f"field {field_name!r} is not writable")
        changed = self._run_change_rules(
            subject_entity, subject, context, {field_name}, owner=owner, strict=False
        )
        return self._readable_values(
            subject_entity, {name: subject[name] for name in changed}, context
        )

    def _new_row_values(
        self, entity: NormalizedEntity, context: RequestContext
    ) -> dict[str, Any]:
        """The values a new row starts with -- XAF's AfterConstruction.

        A constant as declared; an expression worked out now, for this
        caller, which is all it may read: there is no record yet. A new
        record owns no rows; rows that will point at it are not part of it.
        """

        moment = self._clock()
        parameters = self.security.policy_parameters(context)
        values: dict[str, Any] = {}
        for field_name, field in entity.fields.items():
            metadata = field.metadata
            if metadata["type"] == "collection":
                if field.target_entity and collection_is_owned(field):
                    values[field_name] = []
            elif "default_expression" in metadata:
                values[field_name] = evaluate_expression(
                    str(metadata["default_expression"]),
                    {},
                    parameters=parameters,
                    globals_={"now": moment},
                )
            elif "default" in metadata:
                values[field_name] = deepcopy(metadata["default"])
        return values

    def _readable_values(
        self,
        entity: NormalizedEntity,
        values: Mapping[str, Any],
        context: RequestContext,
    ) -> dict[str, Any]:
        return {
            name: value
            for name, value in values.items()
            if self.security.can_read_field(entity.name, name, context)
        }

    def _fill_new_lines(
        self,
        entity: NormalizedEntity,
        session: RecordSession,
        values: dict[str, Any],
        context: RequestContext,
    ) -> None:
        """Give a new line what it starts with where the caller left it out.

        A line arrives inside its owner's save, not through a create, so
        nothing else made it: a REST or MCP caller is told a defaulted line
        field may be omitted, and the save used to refuse the omission. A
        key that is there -- `null` included -- is the caller's answer.
        Filled after the write checks, as a new record's own defaults are
        in hand before them: a default is not something the caller wrote.
        """

        for field_name, field in entity.fields.items():
            items = values.get(field_name)
            if (
                field.metadata.get("type") != "collection"
                or not field.target_entity
                or not collection_is_owned(field)
                or not isinstance(items, list)
            ):
                continue
            target = self.model.entity(field.target_entity)
            key = _primary_key(target)
            stored = {
                item.get(key)
                for item in (session.original.get(field_name) or ())
                if isinstance(item, Mapping) and item.get(key) is not None
            }
            starts: dict[str, Any] | None = None
            for index, item in enumerate(items):
                if not isinstance(item, Mapping) or (
                    item.get(key) is not None and item.get(key) in stored
                ):
                    continue
                if starts is None:
                    starts = self._new_row_values(target, context)
                    starts.pop(str(field.metadata.get("inverse")), None)
                items[index] = {**deepcopy(starts), **item}

    def _apply_change_rules(
        self,
        entity: NormalizedEntity,
        session: RecordSession,
        values: dict[str, Any],
        context: RequestContext,
        source: MutationSource,
        original: Mapping[str, Any],
    ) -> None:
        """Run the record's change rules, then its lines', over the save.

        A rule is set off by a field that differs from what is stored -- a
        new record's starting values, for one not stored yet -- and a new
        line is also being attached to its owner, which sets off a rule on
        its owner reference. A line's rules read the owner as it stands
        after the owner's own rules. What the rules wrote is then held to
        what the person saving may write, as the person's edits were.
        """

        if not self._declares_change_rules(entity):
            return
        before = deepcopy(values)
        baseline = session.original
        self._run_change_rules(
            entity, values, context, self._changed_from(entity, values, baseline)
        )
        owner_held: dict[str, Any] | None = None
        for name, field in entity.fields.items():
            items = values.get(name)
            if not (
                collection_is_owned(field)
                and field.target_entity
                and isinstance(items, list)
            ):
                continue
            target = self.model.entity(field.target_entity)
            if not target.metadata.get("on_change"):
                continue
            inverse = field.metadata.get("inverse")
            key = _primary_key(target)
            stored = {
                item.get(key): item
                for item in (baseline.get(name) or ())
                if isinstance(item, Mapping) and item.get(key) is not None
            }
            starts: dict[str, Any] | None = None
            for item in items:
                if not isinstance(item, dict):
                    continue
                line_baseline = (
                    stored.get(item.get(key)) if item.get(key) is not None else None
                )
                if line_baseline is None:
                    if starts is None:
                        starts = self._new_row_values(target, context)
                    triggered = self._changed_from(target, item, starts)
                    if inverse:
                        triggered.add(str(inverse))
                else:
                    triggered = self._changed_from(target, item, line_baseline)
                if not triggered:
                    continue
                if owner_held is None:
                    owner_held = self._held(entity, values)
                self._run_change_rules(
                    target,
                    item,
                    context,
                    triggered,
                    owner=(str(inverse), owner_held) if inverse else None,
                )
        if values == before:
            return
        # Only what the rules changed is asked about: before them, the
        # person's own edits were.
        self._enforce_derived_changes(
            entity, session, before, values, context, source, original
        )

    def _apply_save_hook(
        self,
        entity: NormalizedEntity,
        session: RecordSession,
        values: dict[str, Any],
        context: RequestContext,
        original: Mapping[str, Any],
    ) -> list[ValidationIssue]:
        """Hand the record to the entity's save hook, and check what it did.

        Run after the change rules, which do not run again over what it
        changes: the hook has the last word, and sets what follows from
        its own changes. What it wrote is held to what an action may write
        -- a field only the application writes included, never past the
        person's grants, a lock, a system-owned field or the key -- and a
        line it added starts as any new line does. What it wrote is then
        typed and its lines' membership asked again, as the caller's were.
        """

        reference = entity.metadata.get("on_save")
        if not reference:
            return []
        hook = self._save_hooks.get(str(reference))
        if hook is None:
            raise RuntimeError(f"no save hook registered for {reference}")
        before = deepcopy(values)
        hook(
            SaveEvent(
                entity=entity.name,
                record=values,
                stored=None if session.is_new else deepcopy(session.original),
                context=context,
                read=self._read_as_stored,
            )
        )
        if values == before:
            return []
        self._enforce_derived_changes(
            entity, session, before, values, context, MutationSource.ACTION, original
        )
        self._fill_new_lines(entity, session, values, context)
        # Before anything is worked out from it: a calculated field reading
        # a mistyped value would be refused too, for the hook's mistake.
        return [
            *self._coerce_values(entity.name, values),
            *self._collection_membership_issues(entity, session, values),
        ]

    def _read_as_stored(self, entity_name: str, identity: Any) -> dict[str, Any] | None:
        self.model.entity(entity_name)
        row = self.repository.get_many(entity_name, (identity,)).get(identity)
        return None if row is None else deepcopy(row)

    def _enforce_derived_changes(
        self,
        entity: NormalizedEntity,
        session: RecordSession,
        before: dict[str, Any],
        values: dict[str, Any],
        context: RequestContext,
        source: MutationSource,
        original: Mapping[str, Any],
    ) -> None:
        """Hold what the save itself wrote, since ``before``, to ``source``'s
        write rules, as the person's own edits were held before it."""

        collections = {
            name
            for name, field in entity.fields.items()
            if field.metadata["type"] == "collection"
        }
        self._enforce_changes(
            entity,
            replace(
                session,
                original=before,
                values={
                    name: before[name] if name in collections and name in before else value
                    for name, value in values.items()
                },
            ),
            context,
            source,
            original,
        )
        self._enforce_collection_changes(
            entity, replace(session, original=before, values=values), context, source, original
        )

    def _declares_change_rules(self, entity: NormalizedEntity) -> bool:
        if entity.metadata.get("on_change"):
            return True
        return any(
            collection_is_owned(field)
            and field.target_entity
            and bool(self.model.entity(field.target_entity).metadata.get("on_change"))
            for field in entity.fields.values()
        )

    @staticmethod
    def _changed_from(
        entity: NormalizedEntity, row: Mapping[str, Any], baseline: Mapping[str, Any]
    ) -> set[str]:
        return {
            name
            for name, field in entity.fields.items()
            if field.metadata["type"] != "collection"
            and name in row
            and row[name] != baseline.get(name)
        }

    def _run_change_rules(
        self,
        entity: NormalizedEntity,
        row: dict[str, Any],
        context: RequestContext,
        triggered: set[str],
        *,
        owner: tuple[str, dict[str, Any]] | None = None,
        strict: bool = True,
    ) -> set[str]:
        """Run ``entity``'s change rules over ``row``; answer what they changed.

        A rule runs once, when a field it names under ``when`` has changed
        -- in ``triggered``, or by an earlier rule's result -- so one rule's
        result sets off the next. It never sets a field already changed in
        this save, by the person or by a rule, nor one an earlier rule
        worked from: that rule's result stands on it. The rows a rule walks
        to are read as a stored calculated field reads them, the model's
        and not the reader's. ``strict`` refuses the save when a rule
        cannot be worked out; a preview leaves that field as it is.
        """

        rules = entity.metadata.get("on_change") or ()
        triggered = set(triggered)
        settled = set(triggered)
        changed: set[str] = set()
        fired: set[int] = set()
        parameters: Mapping[str, Any] | None = None
        progressed = True
        while progressed:
            progressed = False
            for index, rule in enumerate(rules):
                if index in fired or not triggered.intersection(rule["when"]):
                    continue
                fired.add(index)
                progressed = True
                walks, reads = self._change_rule_walks(entity, index)
                results: dict[str, Any] = {}
                targets = [name for name in rule["set"] if name not in settled]
                if targets:
                    if parameters is None:
                        parameters = self.security.policy_parameters(context)
                    subject = self._held(entity, row)
                    if owner is not None:
                        subject[owner[0]] = owner[1]
                    self._lay_walks([subject], walks, context, masked=False)
                    for name in targets:
                        expression = str(rule["set"][name])
                        try:
                            value = evaluate_expression(
                                expression, subject, parameters=parameters
                            )
                        except EVALUATION_ERRORS as error:
                            if not strict:
                                continue
                            raise ValidationFailed(
                                [
                                    ValidationIssue(
                                        "change_rule",
                                        f"{name} could not be worked out from "
                                        f"{expression!r}: {error}",
                                        (name,),
                                    )
                                ]
                            ) from error
                        results[name] = self._change_rule_value(entity, name, value)
                settled.update(reads)
                for name, value in results.items():
                    settled.add(name)
                    if value != row.get(name):
                        row[name] = value
                        triggered.add(name)
                        changed.add(name)
        return changed

    def _change_rule_walks(
        self, entity: NormalizedEntity, index: int
    ) -> tuple[dict[Walk, frozenset[str]], frozenset[str]]:
        """The rows rule ``index`` walks to, and the fields of its row it reads."""

        cached = self._change_walk_cache.get((entity.name, index))
        if cached is None:
            expressions = [
                str(expression)
                for expression in entity.metadata["on_change"][index]["set"].values()
            ]
            cached = (
                expression_walks(entity, self.model.entities, expressions),
                frozenset(
                    path[0]
                    for expression in expressions
                    for path in expression_paths(expression)
                    if path
                ),
            )
            self._change_walk_cache[(entity.name, index)] = cached
        return cached

    def _change_rule_value(
        self, entity: NormalizedEntity, field_name: str, value: Any
    ) -> Any:
        """A reference is set to an identity, whatever row a walk laid there."""

        field = entity.field(field_name)
        if (
            field.metadata["type"] == "reference"
            and field.target_entity
            and isinstance(value, Mapping)
        ):
            return value.get(_primary_key(self.model.entity(field.target_entity)))
        return value

    def begin_edit(self, entity_name: str, identity: Any, context: RequestContext) -> RecordSession:
        entity = self.model.entity(entity_name)
        self.security.authorize_entity(entity, "read", context)
        self.security.authorize_entity(entity, "update", context)
        values = self._record_only(
            entity,
            self._load_authorized(
                entity_name, identity, context, operations=("read", "update")
            ),
        )
        version_field = _version_field(entity)
        return RecordSession(
            entity=entity_name,
            identity=identity,
            original=deepcopy(values),
            values=deepcopy(values),
            expected_version=values.get(version_field) if version_field else None,
        )

    def begin_action(self, entity_name: str, identity: Any, context: RequestContext) -> RecordSession:
        """Open an action target without requiring the separate entity-update grant."""

        entity = self.model.entity(entity_name)
        self.security.authorize_entity(entity, "read", context)
        values = self._record_only(
            entity,
            self._load_authorized(
                entity_name, identity, context, operations=("read",)
            ),
        )
        version_field = _version_field(entity)
        return RecordSession(
            entity=entity_name,
            identity=identity,
            original=deepcopy(values),
            values=deepcopy(values),
            expected_version=values.get(version_field) if version_field else None,
        )

    def get(self, entity_name: str, identity: Any, context: RequestContext) -> dict[str, Any]:
        entity = self.model.entity(entity_name)
        self.security.authorize_entity(entity, "read", context)
        values = self._load_authorized(
            entity_name, identity, context, operations=("read",)
        )
        return self._project(entity, values, context)

    def authorize_record_visibility(
        self,
        entity_name: str,
        identity: Any,
        context: RequestContext,
    ) -> None:
        """Refuse when this principal's read row policies hide the record.

        Deliberately not `get`: the caller holds its own entity-level gate
        -- `audit` grants history without granting `read` -- but no grant
        reaches a row the reader's own read policies hide, and a record
        that is gone refuses the way its read refuses.
        """

        self._load_authorized(
            entity_name, identity, context, operations=("read",)
        )

    def duplicate_draft(
        self,
        entity_name: str,
        identity: Any,
        context: RequestContext,
    ) -> dict[str, Any]:
        """The values a create form opens with to duplicate one record.

        What copies is what a person could have typed on the original:
        writable scalars, chosen references, and the rows of collections
        this record owns -- each row minus its own identity, readonly,
        system-written and computed fields. Identity, workflow state,
        stamps, file bytes and anything field security protected stay
        behind, so the new record allocates and computes its own and a
        duplicate is never a way to read what the grid would not show.

        This stores nothing and authorizes only the read; the draft goes
        through the ordinary create path, which owns creation as always.
        """

        entity = self.model.entity(entity_name)
        source = self.get(entity_name, identity, context)
        draft: dict[str, Any] = {}
        for name, field in entity.fields.items():
            if not _field_duplicates(field):
                continue
            value = source.get(name)
            if value is None or value is PROTECTED:
                continue
            if str(field.metadata["type"]) != "collection":
                draft[name] = value
                continue
            child = self.model.entity(str(field.metadata["target"]))
            inverse = field.metadata.get("inverse")
            rows: list[dict[str, Any]] = []
            for row in value:
                rows.append(
                    {
                        child_name: row[child_name]
                        for child_name, child_field in child.fields.items()
                        if child_name != inverse
                        and _field_duplicates(child_field)
                        and child_name in row
                        and row[child_name] is not None
                        and row[child_name] is not PROTECTED
                    }
                )
            draft[name] = rows
        return draft

    def delete(
        self,
        entity_name: str,
        identity: Any,
        context: RequestContext,
        *,
        expected_version: int | NullVersion | None = None,
    ) -> None:
        """Delete one authorized row using metadata-defined reference behavior."""

        entity = self.model.entity(entity_name)
        self.security.authorize_entity(entity, "delete", context)
        version_field = _version_field(entity)
        if version_field is not None and expected_version is None:
            raise VersionPreconditionRequired(entity_name)
        if isinstance(expected_version, NullVersion):
            # The caller read a row whose token was never written; the
            # repository compares IS NULL, which None expresses.
            expected_version = None
        original = self._load_authorized(
            entity_name,
            identity,
            context,
            operations=("delete",),
        )
        markers = _soft_delete_markers(self.model)
        try:
            removed = self.repository.delete(
                entity_name,
                identity,
                primary_key=_primary_key(entity),
                version_field=version_field,
                expected_version=expected_version,
                row_criteria=self.security.row_criteria(entity_name, "delete"),
                criteria_parameters=self.security.policy_parameters(context),
                references=_delete_references(self.model),
                collections=_delete_collections(self.model),
                relationships=self._relationship_plan(
                    entity_name, context, operations=("delete",)
                ),
                on_deleted=lambda connection, removed: self._audit_removals(
                    entity,
                    identity,
                    original,
                    removed,
                    context,
                    connection=connection,
                ),
                soft_delete=markers,
            )
        except RowPolicyMismatch as error:
            raise AuthorizationError(
                f"{context.principal.identifier!r} may not delete this "
                f"{entity_name} record"
            ) from error
        # Every removal was audited inside the delete; what is left to do is
        # let go of the files those rows held -- cascaded children included,
        # since only the repository knows which rows a delete actually
        # reached. Releasing rather than deleting: the record is gone, but
        # its documents wait out the grace like any other released file.
        if self.attachments is not None:
            for gone in (*removed, DeletedRecord(entity_name, identity, original)):
                if gone.entity in markers:
                    # The row is still there and still points at its files.
                    continue
                if file_fields(self.model.entity(gone.entity)):
                    self.attachments.release_record(gone.entity, str(gone.identity))

    def _audit_removals(
        self,
        entity: NormalizedEntity,
        identity: Any,
        original: Mapping[str, Any],
        removed: tuple[DeletedRecord, ...],
        context: RequestContext,
        *,
        connection: Any,
    ) -> None:
        """Record every row a delete took, on the delete's own connection.

        A create that goes unaudited can still be inspected afterwards; a
        delete that goes unaudited leaves nothing to inspect, so the gap
        between removing the rows and accounting for them is the one least
        affordable. A cascade removes several at once and they are audited
        together: some rows accounted for and others not is worse than
        neither, because it reads as if the rest were never removed.
        """

        for record in removed:
            if record.entity == entity.name and record.identity == identity:
                # Prefer the authorized copy already loaded for the target: it
                # carries the hydrated relationships the repository row lacks.
                continue
            self._record_audit(
                self.model.entity(record.entity),
                RecordAuditOperation.DELETE,
                record.identity,
                record.values,
                {},
                context,
                MutationSource.USER,
                connection=connection,
            )
        self._record_audit(
            entity,
            RecordAuditOperation.DELETE,
            identity,
            original,
            {},
            context,
            MutationSource.USER,
            connection=connection,
        )

    def mass_update(
        self,
        entity_name: str,
        changes: Mapping[str, Any],
        targets: Sequence[MassUpdateTarget],
        context: RequestContext,
        *,
        acknowledged_warnings: frozenset[str] = frozenset(),
    ) -> MassUpdateResult:
        """Apply one change set to each selected row, answering row by row.

        The single-record update run N times: every per-record rule -- row
        and field policies, `immutable_when`, validation, the warning
        acknowledgement gate, optimistic versions, per-row audit -- meets
        each row exactly as a hand-made edit would. Each row is its own
        commit, so a refusal rolls back nothing about its siblings, and the
        answers come back as outcomes in request order rather than as one
        exception. Only declaration-level problems -- fields no update may
        assign, an empty or oversized request -- refuse the whole call.
        """

        entity = self.model.entity(entity_name)
        self.security.authorize_entity(entity, "update", context)
        validate_mass_update_request(self.model, entity_name, changes, targets)
        outcomes = tuple(
            self._mass_update_one(
                entity, changes, target, context, acknowledged_warnings
            )
            for target in targets
        )
        updated = sum(1 for outcome in outcomes if outcome.status == "updated")
        return MassUpdateResult(
            outcomes=outcomes,
            updated=updated,
            refused=len(outcomes) - updated,
        )

    def require_mass_assignable(
        self, entity_name: str, changes: Mapping[str, Any]
    ) -> None:
        """The declaration gate alone: which fields a mass update may name.

        Public because the REST door needs it when no target survived
        identity coercion -- the request must still be judged as a request.
        """

        require_mass_assignable(self.model, entity_name, changes)

    def _mass_update_one(
        self,
        entity: NormalizedEntity,
        changes: Mapping[str, Any],
        target: MassUpdateTarget,
        context: RequestContext,
        acknowledged_warnings: frozenset[str],
    ) -> MassUpdateRowOutcome:
        try:
            session = self.begin_edit(entity.name, target.identity, context)
            if entity.version_field is not None:
                if target.expected_version is None:
                    raise VersionPreconditionRequired(entity.name)
                asserted = (
                    None
                    if isinstance(target.expected_version, NullVersion)
                    else target.expected_version
                )
                if session.expected_version != asserted:
                    raise ConcurrencyError(asserted, session.expected_version)
                session.expected_version = asserted
            for field_name, value in changes.items():
                session.set(field_name, value)
            stored = self.commit(
                session,
                context,
                acknowledged_warnings=acknowledged_warnings,
            )
        except ValidationFailed as error:
            return MassUpdateRowOutcome(
                identity=target.identity,
                status="refused",
                code=error.code,
                message=str(error),
                issues=error.issues,
            )
        except (
            ImmutableFieldError,
            ConcurrencyError,
            VersionPreconditionRequired,
            NotFoundError,
            AuthorizationError,
        ) as error:
            return MassUpdateRowOutcome(
                identity=target.identity,
                status="refused",
                code=error.code,
                message=str(error),
            )
        except RowPolicyMismatch as error:
            return MassUpdateRowOutcome(
                identity=target.identity,
                status="refused",
                code="forbidden",
                message=str(error) or "row policy refuses this record",
            )
        version: int | None = None
        if entity.version_field is not None:
            value = stored.get(entity.version_field.name)
            if isinstance(value, int) and not isinstance(value, bool):
                version = value
        return MassUpdateRowOutcome(
            identity=target.identity,
            status="updated",
            notices=session.notices,
            version=version,
        )

    def lookup_criteria(
        self, entity_name: str, field_name: str
    ) -> tuple[str, ...]:
        """The declared eligibility criteria for one reference edge.

        Every picker resolves the edge here, so the rule stays declared in
        one place. An undeclared edge answers with silence rather than an
        error -- callers may ask about any reference.
        """

        entity = self.model.entity(entity_name)
        if field_name not in entity.fields:
            raise ValueError(f"unknown field {field_name!r}")
        field = entity.field(field_name)
        if field.metadata["type"] != "reference" or not field.target_entity:
            raise ValueError(f"field {field_name!r} is not a reference")
        declared = field.metadata.get("lookup_filter")
        return (str(declared),) if declared else ()

    def _resolve_lookup_source(
        self,
        queried_entity: str,
        source: tuple[str, str],
        this: tuple[tuple[str, Any], ...],
        context: RequestContext,
    ) -> tuple[tuple[str, ...], dict[str, Any]]:
        """Turn a query's reference edge into its declared criteria.

        Raises ``QueryFieldError`` -- the caller-facing refusal every query
        door already maps -- because a bad edge is a bad query, not a server
        fault. The edge must point at the entity being queried: anything
        else is a claim about some other picker's rows. A filter reading
        the record (``$this``) comes back with the values bound.
        """

        owner_name, field_name = source
        try:
            owner = self.model.entity(owner_name)
        except (KeyError, ValueError) as error:
            raise QueryFieldError(
                f"unknown lookup source entity {owner_name!r}"
            ) from error
        if field_name not in owner.fields:
            raise QueryFieldError(
                f"unknown lookup source field {field_name!r}"
            )
        field = owner.field(field_name)
        if field.metadata["type"] != "reference" or not field.target_entity:
            raise QueryFieldError(
                f"lookup source field {field_name!r} is not a reference"
            )
        if field.target_entity != queried_entity:
            raise QueryFieldError(
                f"lookup source {owner_name}.{field_name} does not target "
                f"{queried_entity}"
            )
        return (
            self.lookup_criteria(owner_name, field_name),
            self._lookup_bindings(owner, field, dict(this), context),
        )

    def _lookup_bindings(
        self,
        owner: NormalizedEntity,
        field: NormalizedField,
        supplied: Mapping[str, Any],
        context: RequestContext,
    ) -> dict[str, Any]:
        """Bind what a lookup filter reads of the record a picker chooses for.

        The picker hands over each ``$this`` path, or the part of it it
        holds -- a line holds its course's type, a record edited on its own
        holds the course -- and the rest is walked here, as this principal
        reads: what they are shown walks as they read (2026-12-10). It must
        hand over exactly what the filter reads, so a value that would
        narrow nothing is refused rather than ignored.
        """

        edge = f"{owner.name}.{field.name}"
        paths = tuple(field.metadata.get("lookup_this") or ())
        if not paths:
            if supplied:
                raise QueryFieldError(
                    f"lookup source {edge} reads nothing of the record"
                )
            return {}
        prefixes = {
            ".".join(path.split(".")[:cut])
            for path in paths
            for cut in range(1, len(path.split(".")) + 1)
        }
        for key in supplied:
            if key not in prefixes:
                raise QueryFieldError(
                    f"lookup source {edge} does not read $this.{key}"
                )
        bindings: dict[str, Any] = {}
        for path in paths:
            parts = path.split(".")
            held = next(
                (
                    cut
                    for cut in range(len(parts), 0, -1)
                    if ".".join(parts[:cut]) in supplied
                ),
                None,
            )
            if held is None:
                raise QueryFieldError(f"lookup source {edge} needs $this.{path}")
            prefix = ".".join(parts[:held])
            reached = this_path_field(self.model.entities, owner, prefix)
            assert reached is not None
            value = supplied[prefix]
            if value is not None:
                value_type = str(reached.metadata["type"])
                if value_type == "reference" and reached.target_entity:
                    target = self.model.entity(reached.target_entity)
                    value_type = str(
                        target.field(_primary_key(target)).metadata["type"]
                    )
                value, valid = _coerce_scalar(value_type, value)
                if not valid:
                    raise QueryFieldError(
                        f"$this.{prefix} does not hold a value of type {value_type}"
                    )
            for part in parts[held:]:
                if value is None:
                    break
                assert reached.target_entity is not None
                row = self.get(reached.target_entity, value, context)
                value = row.get(part)
                if value is PROTECTED:
                    raise AuthorizationError(
                        f"$this.{path} walks through a value this reader may not read"
                    )
                reached = self.model.entity(reached.target_entity).field(part)
            bindings[f"this.{path}"] = value
        return bindings

    def _resolve_related(
        self,
        queried_entity: str,
        related: tuple[str, str, Any],
        context: RequestContext,
    ) -> FilterCondition:
        """Turn (owner, collection, identity) into the condition it means.

        An associated collection is not part of its owner (D4); its rows
        are a query of their own entity, narrowed to the ones whose inverse
        reference names the owner. Asking for one owner's rows is reading
        that owner, so the owner is read first, as this principal, and
        refuses as its own read would: an owner the entity grant, the
        collection field's policy or a row policy keeps from this principal
        refuses the edge too. Comparing the inverse is then authorised by
        the collection, not by the inverse field's own permission -- the
        rows are what the collection would have shown.

        A bad edge is a bad query (``QueryFieldError``). An owned
        collection is refused too: its rows are in the record, and read
        with it.
        """

        owner_name, field_name, identity = related
        try:
            owner = self.model.entity(owner_name)
        except (KeyError, ValueError) as error:
            raise QueryFieldError(
                f"unknown related entity {owner_name!r}"
            ) from error
        field = owner.fields.get(field_name)
        if field is None:
            raise QueryFieldError(f"unknown related field {field_name!r}")
        if field.metadata["type"] != "collection" or not field.target_entity:
            raise QueryFieldError(
                f"related field {field_name!r} is not a collection"
            )
        if field.target_entity != queried_entity:
            raise QueryFieldError(
                f"related {owner_name}.{field_name} does not hold "
                f"{queried_entity} rows"
            )
        if collection_is_owned(field):
            raise QueryFieldError(
                f"{owner_name}.{field_name} is part of its record; read the "
                "record"
            )
        inverse = field.metadata.get("inverse")
        if not inverse:
            raise QueryFieldError(
                f"related {owner_name}.{field_name} declares no inverse"
            )
        self.security.authorize_entity(owner, "read", context)
        if not self.security.can_read_field(owner_name, field_name, context):
            raise AuthorizationError(
                f"field {field_name!r} of {owner_name} is not readable"
            )
        self.authorize_record_visibility(owner_name, identity, context)
        return FilterCondition(str(inverse), "eq", identity)

    def _related_filters(
        self,
        entity: NormalizedEntity,
        related: tuple[str, str, Any] | None,
        context: RequestContext,
    ) -> tuple[FilterCondition, ...]:
        """The edge's condition, normalised like any filter, or nothing.

        It joins the query's own filters, so whatever pins or reads those --
        the cursor shape, the summaries, the distinct values -- is pinned to
        the owner too: a cursor issued for one owner fits no other.
        """

        if related is None:
            return ()
        condition = self._resolve_related(entity.name, related, context)
        return (_normalize_filter(self.model, entity, condition),)

    def _resolve_named_filter(
        self,
        queried_entity: str,
        reference: tuple[str, str],
        context: RequestContext,
    ) -> tuple[str, ...]:
        """Turn (view, filter name) into that filter's declared criteria.

        The same two refusals every query door already maps. A reference
        that names no declared filter of a browse over the queried entity is
        a bad query (``QueryFieldError``); one whose expression reads a
        value this principal may not is theirs neither to see nor to ask
        about (``AuthorizationError``) -- narrowing by a hidden value says
        which rows hold it, which is reading it.
        """

        view_name, filter_name = reference
        view = self.model.views.get(view_name)
        if view is None or view.kind != "browse":
            raise QueryFieldError(f"unknown browse view {view_name!r}")
        if str(view.entity) != queried_entity:
            raise QueryFieldError(
                f"view {view_name!r} does not browse {queried_entity}"
            )
        declared = view.data.get("filters", {}).get(filter_name)
        criteria = declared.get("criteria") if isinstance(declared, Mapping) else None
        if not isinstance(criteria, str):
            raise QueryFieldError(
                f"view {view_name!r} declares no filter {filter_name!r}"
            )
        if not self._expression_readable(queried_entity, criteria, context):
            raise AuthorizationError(
                f"named filter {filter_name!r} reads a value that cannot be "
                "used to filter"
            )
        return (criteria,)

    def named_filter_usable(
        self,
        view_name: str,
        filter_name: str,
        context: RequestContext,
    ) -> bool:
        """Whether a query naming this filter would be accepted.

        What a manifest asks before offering the filter, answered by the
        resolver itself so the offer and the query cannot disagree.
        """

        view = self.model.views.get(view_name)
        if view is None:
            return False
        try:
            self._resolve_named_filter(
                str(view.entity), (view_name, filter_name), context
            )
        except (QueryFieldError, AuthorizationError):
            return False
        return True

    def _expression_readable(
        self,
        entity_name: str,
        expression: str,
        context: RequestContext,
    ) -> bool:
        """Whether this principal may read every value an expression reads."""

        for path in expression_paths(expression):
            current = self.model.entity(entity_name)
            for index, part in enumerate(path):
                field = current.fields.get(part)
                if field is None:
                    # ``null``, ``true`` and their like are names too.
                    break
                if not self.security.can_read_field(current.name, part, context):
                    return False
                if field.metadata.get(
                    "queryable"
                ) is not None and not self.calculated_field_readable(
                    current.name, part, context
                ):
                    return False
                if field.target_entity is None:
                    break
                last = index == len(path) - 1
                if last and field.metadata["type"] != "collection":
                    # Comparing a reference is reading the identity it
                    # stores, which the field's own permission covers.
                    break
                target = self.model.entity(field.target_entity)
                if not self.security.can_access_entity(target, "read", context):
                    return False
                current = target
        return True

    def _query_criteria(
        self,
        entity_name: str,
        lookup_source: tuple[str, str] | None,
        named_filter: tuple[str, str] | None,
        context: RequestContext,
        lookup_this: tuple[tuple[str, Any], ...] = (),
    ) -> tuple[tuple[str, ...], dict[str, Any]]:
        """The declared criteria a query asked for by name, resolved.

        With the values they are bound with: what a lookup filter reads of
        the record being edited.
        """

        lookup, bindings = (
            self._resolve_lookup_source(
                entity_name, lookup_source, lookup_this, context
            )
            if lookup_source is not None
            else ((), {})
        )
        if lookup_source is None and lookup_this:
            raise QueryFieldError("$this values ride a lookup source")
        return (
            (
                *lookup,
                *(
                    self._resolve_named_filter(entity_name, named_filter, context)
                    if named_filter is not None
                    else ()
                ),
            ),
            bindings,
        )

    def _criteria_parameters(
        self, context: RequestContext, bindings: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The parameters a query's criteria read: the principal's, and the
        values its declared criteria were bound with."""

        return {**self.security.policy_parameters(context), **bindings}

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
        """Return a bounded secured lookup result, matching any search field."""

        if not search_fields:
            raise ValueError("lookup search requires at least one field")
        if len(set(search_fields)) != len(search_fields):
            raise ValueError("lookup search fields must not be repeated")
        if limit < 1 or limit > 500:
            raise ValueError("lookup limit must be between 1 and 500")
        entity = self.model.entity(entity_name)
        primary_key = _primary_key(entity)
        if not self.security.can_read_field(entity_name, primary_key, context):
            raise AuthorizationError("lookup primary key is not readable")
        sort = (SortField(search_fields[0]),)
        candidate = search_text.strip()
        if not candidate:
            return tuple(
                self.query(
                    entity_name,
                    QuerySpec(
                        sort=sort,
                        limit=limit,
                        lookup_source=source,
                        lookup_this=this,
                    ),
                    context,
                )
            )
        matches: dict[Any, dict[str, Any]] = {}
        for field_name in search_fields:
            page = self.query_page(
                entity_name,
                QuerySpec(
                    filters=(FilterCondition(field_name, "icontains", candidate),),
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

    def _load_authorized(
        self,
        entity_name: str,
        identity: Any,
        context: RequestContext,
        *,
        operations: tuple[str, ...],
    ) -> dict[str, Any]:
        criteria = tuple(
            criterion
            for operation in operations
            for criterion in self.security.row_criteria(entity_name, operation)
        )
        try:
            values = self.repository.get(
                entity_name,
                identity,
                row_criteria=criteria,
                criteria_parameters=self.security.policy_parameters(context),
                relationships=self._relationship_plan(
                    entity_name,
                    context,
                    operations=operations,
                ),
            )
        except RowPolicyMismatch as error:
            self._raise_if_soft_deleted(entity_name, identity)
            raise AuthorizationError(
                f"{context.principal.identifier!r} may not access this {entity_name} record"
            ) from error
        for operation in operations:
            try:
                self.security.require_row(
                    entity_name,
                    operation,
                    self._policy_values(entity_name, values, operation, context),
                    context,
                )
            except AuthorizationError:
                self._raise_if_soft_deleted(entity_name, identity)
                raise
        return values

    def _record_only(
        self, entity: NormalizedEntity, values: Mapping[str, Any]
    ) -> dict[str, Any]:
        """``values`` as the record holds it: without associated rows.

        A read loads an associated collection only for a rule that counts
        it; the record itself is what it owns. Owned rows are records too,
        so they are walked.
        """

        result: dict[str, Any] = {}
        for name, value in values.items():
            field = entity.fields.get(name)
            if field is not None and collection_is_associated(field):
                continue
            if (
                field is not None
                and field.target_entity
                and collection_is_owned(field)
                and isinstance(value, list)
            ):
                target = self.model.entity(field.target_entity)
                value = [
                    self._record_only(target, item) if isinstance(item, Mapping) else item
                    for item in value
                ]
            result[name] = value
        return result

    def row_allowed_by_repository(
        self,
        entity_name: str,
        operation: str,
        identity: Any,
        context: RequestContext,
    ) -> bool:
        """Whether the stored row meets the criteria only the repository answers.

        A criterion counting rows the record does not hold (D2a) is not
        re-evaluated over a record in hand: where no fresh read answered
        it, the repository is asked about the row as it is stored now, in
        one statement, and no related row comes back.
        """

        criteria = self.security.answered_criteria(entity_name, operation)
        return not criteria or self._repository_admits(
            entity_name, identity, criteria, context
        )

    def _repository_admits(
        self,
        entity_name: str,
        identity: Any,
        criteria: tuple[str, ...],
        context: RequestContext,
        bindings: Mapping[str, Any] | None = None,
    ) -> bool:
        try:
            self.repository.get(
                entity_name,
                identity,
                row_criteria=criteria,
                criteria_parameters=self._criteria_parameters(context, bindings or {}),
                relationships=self._criteria_plan(entity_name, criteria, context),
            )
        except (RowPolicyMismatch, NotFoundError):
            return False
        return True

    def _criteria_plan(
        self,
        entity_name: str,
        criteria: Sequence[str],
        context: RequestContext,
    ) -> RelationshipLoadPlan:
        """What a repository needs to answer ``criteria`` over stored rows.

        Nothing is loaded to be shown: the related rows the criteria count
        are named for an adapter holding plain rows, held to the reader's
        entity criteria as every other read of them is.
        """

        entity_criteria = self._entity_read_criteria()
        entity_paths, entity_edges = self._entity_criteria_reach(entity_criteria)
        return RelationshipLoadPlan(
            entity_criteria=entity_criteria,
            associated=self._associated_rows(
                _criteria_collection_edges(self.model, entity_name, criteria)
                | entity_edges
            ),
            criteria_paths=_criteria_reference_walks(self.model, entity_name, criteria),
            entity_paths=entity_paths,
            criteria_parameters=self.security.policy_parameters(context),
        )

    def _associated_rows(
        self, edges: Iterable[tuple[str, str]]
    ) -> tuple[AssociatedRows, ...]:
        """The associated collections among ``edges``, as a plan names them."""

        result: list[AssociatedRows] = []
        for source_name, field_name in sorted(set(edges)):
            source = self.model.entity(source_name)
            field = source.fields[field_name]
            inverse = field.metadata.get("inverse")
            if not (collection_is_associated(field) and field.target_entity and inverse):
                continue
            result.append(
                AssociatedRows(
                    source=source_name,
                    field=field_name,
                    target=str(field.target_entity),
                    inverse=str(inverse),
                    key=_primary_key(source),
                )
            )
        return tuple(result)

    def _require_stored_row(
        self,
        entity: NormalizedEntity,
        operation: str,
        values: Mapping[str, Any],
        identity: Any,
        context: RequestContext,
    ) -> None:
        """The row policy for ``operation`` over a row read earlier.

        What the record in hand can answer is checked on it; a criterion
        counting rows it does not hold is asked of the repository, for the
        row as it is stored now -- the rows may have left in between.
        """

        self.security.require_row(
            entity.name,
            operation,
            self._policy_values(entity.name, values, operation, context),
            context,
        )
        if not self.row_allowed_by_repository(entity.name, operation, identity, context):
            raise AuthorizationError(
                f"{context.principal.identifier!r} may not {operation} this "
                f"{entity.name} record"
            )

    def _raise_if_soft_deleted(self, entity_name: str, identity: Any) -> None:
        """Answer "gone" for a deleted row a policy just refused.

        The derived soft-delete policy hides the row like any other policy
        would, but "forbidden" would tell the caller the row exists. Only
        the refusal path pays for the second read.
        """

        criteria = self.security.soft_delete_criteria(entity_name)
        if not criteria:
            return
        stored = self.repository.get(entity_name, identity)
        if not all(bool(evaluate_expression(criterion, stored)) for criterion in criteria):
            raise NotFoundError(f"{entity_name} {identity!r} was not found")

    def query(
        self,
        entity_name: str,
        query: QuerySpec,
        context: RequestContext,
    ) -> list[dict[str, Any]]:
        return list(self.query_page(entity_name, query, context).records)

    def query_page(
        self,
        entity_name: str,
        query: QuerySpec,
        context: RequestContext,
    ) -> QueryPage:
        entity = self.model.entity(entity_name)
        self.security.authorize_entity(entity, "list", context)
        if query.limit < 1 or query.limit > 500:
            raise ValueError("query limit must be between 1 and 500")
        if query.after is not None:
            raise ValueError("query cursor boundaries are internal to RecordsService")
        if query.cursor is not None and (
            not isinstance(query.cursor, str) or not query.cursor
        ):
            raise InvalidQueryCursor
        requested_sort_names = [sort.field for sort in query.sort]
        if len(set(requested_sort_names)) != len(requested_sort_names):
            raise ValueError("query sort fields must not be repeated")
        for field_name in [condition.field for condition in query.filters] + [
            sort.field for sort in query.sort
        ] + [request.field for request in query.summaries]:
            self._require_queryable_field(entity, entity_name, field_name, context)
        seen_summaries: set[SummaryRequest] = set()
        for request in query.summaries:
            if request in seen_summaries:
                raise ValueError("summary requests must not be repeated")
            seen_summaries.add(request)
            if request.function not in SUMMARY_FUNCTIONS:
                raise ValueError(
                    f"unknown summary function {request.function!r}"
                )
            field_type = str(entity.fields[request.field].metadata["type"])
            if field_type not in SUMMARIZABLE_FIELD_TYPES[request.function]:
                raise ValueError(
                    f"{request.function} cannot summarize {field_type} "
                    f"field {request.field!r}"
                )
        criteria, bindings = self._query_criteria(
            entity_name,
            query.lookup_source,
            query.named_filter,
            context,
            query.lookup_this,
        )
        normalized_filters = tuple(
            _normalize_filter(self.model, entity, condition)
            for condition in query.filters
        ) + self._related_filters(entity, query.related, context)
        primary_key = _primary_key(entity)
        sort_fields = list(query.sort)
        if not any(sort.field == primary_key for sort in sort_fields):
            sort_fields.append(SortField(primary_key))
        effective_sort = tuple(sort_fields)
        shape = CursorShape(
            model=(self.model.name, self.model.version, self.model.schema_version),
            entity=entity_name,
            filters=normalized_filters,
            sort=effective_sort,
            limit=query.limit,
            principal=(
                context.principal.identifier,
                tuple(sorted(self.security.effective_permissions(context.principal))),
            ),
            criteria=criteria,
            bindings=tuple(sorted(bindings.items())),
        )
        after: tuple[Any, ...] | None = None
        if query.cursor is not None:
            state = self.cursor_store.resolve(query.cursor)
            if (
                state.version != CURSOR_VERSION
                or state.shape != shape
                or len(state.values) != len(effective_sort)
            ):
                raise InvalidQueryCursor
            after = state.values
        repository_query = QuerySpec(
            filters=normalized_filters,
            sort=effective_sort,
            limit=query.limit + 1,
            after=after,
        )
        records = self.repository.query(
            entity_name,
            repository_query,
            # The declared criteria ride beside the row policies: same
            # evaluation, different owner -- the model's rule about the rows,
            # not the principal's right to them.
            row_criteria=(
                *self.security.row_criteria(entity_name, "list"),
                *criteria,
            ),
            criteria_parameters=self._criteria_parameters(context, bindings),
            relationships=self._relationship_plan(
                entity_name,
                context,
                operations=("list",),
                criteria=criteria,
            ),
        )
        policy_cache: PolicyRowCache = {}
        authorized: list[dict[str, Any]] = []
        for record in records:
            if not self.security.row_allowed(
                entity_name,
                "list",
                self._policy_values(
                    entity_name,
                    record,
                    "list",
                    context,
                    cache=policy_cache,
                ),
                context,
            ):
                raise AuthorizationError("query result failed its row-policy recheck")
            authorized.append(record)

        has_more = len(authorized) > query.limit
        page_records = authorized[: query.limit]
        # One batched walk for the whole page: the calculated values a
        # person reads.
        path_values = self._calculated_values(entity, page_records, context)
        next_cursor = None
        if has_more and page_records:
            # The boundary is what the repository ordered by -- for a
            # calculated sort, the value it worked out and sent back on the
            # row -- never the copy calculated above for display. Two
            # calculations that differ in the last digit would skip rows.
            last = page_records[-1]
            next_cursor = self.cursor_store.issue(
                CursorState(
                    version=CURSOR_VERSION,
                    shape=shape,
                    values=tuple(last.get(sort.field) for sort in effective_sort),
                )
            )
        projected = tuple(
            self._project(entity, record, context, path_values=resolved)
            for record, resolved in zip(page_records, path_values)
        )
        return QueryPage(
            records=projected,
            next_cursor=next_cursor,
            references=self.reference_displays(entity_name, projected, context),
            summaries=self._page_summaries(
                entity,
                entity_name,
                query.summaries,
                normalized_filters,
                context,
                criteria=criteria,
                bindings=bindings,
            ),
        )

    def _require_queryable_field(
        self,
        entity: NormalizedEntity,
        entity_name: str,
        field_name: str,
        context: RequestContext,
    ) -> None:
        if field_name not in entity.fields:
            raise QueryFieldError(f"unknown query field {field_name!r}")
        if not self.security.can_read_field(entity_name, field_name, context):
            raise AuthorizationError(
                f"field {field_name!r} cannot be used to filter, sort "
                "or summarize"
            )
        field = entity.fields[field_name]
        computed = field.metadata.get("computed")
        if field.metadata.get("queryable") is not None:
            # One value worked out from one row: a database computes it, so
            # it may be asked about -- by a principal who may read every
            # row and field it reaches through a reference. Filtering on a
            # value is reading it.
            if not self.calculated_field_readable(entity_name, field_name, context):
                raise AuthorizationError(
                    f"field {field_name!r} cannot be used to filter, sort "
                    "or summarize"
                )
            return
        if field.metadata["type"] == "collection" or (
            computed and computed.get("materialization") == "virtual"
        ):
            raise ValueError(
                f"field {field_name!r} is not stored and cannot be queried"
            )
        if field.metadata["type"] == "file":
            # Stored, but what is stored is an attachment's key. Ordering by
            # it, enumerating it or comparing it are all questions about a
            # random uuid rather than about the document, so the one gate
            # every surface asks refuses them together.
            raise ValueError(
                f"field {field_name!r} holds a file and cannot be queried"
            )

    def distinct_values(
        self,
        entity_name: str,
        field_name: str,
        filters: tuple[FilterCondition, ...],
        context: RequestContext,
        *,
        limit: int = 200,
        named_filter: tuple[str, str] | None = None,
        related: tuple[str, str, Any] | None = None,
    ) -> DistinctValues:
        """The column's distinct values under the caller's conditions.

        Bounded, policy-bound, ordered the way pages order, and -- for a
        reference column -- named the way grids name references, through
        the same batched display machinery, so the list reads "Canon"
        rather than 14. A value whose target the caller may not read keeps
        its identity and no name, exactly like the grid cell would.
        """

        entity = self.model.entity(entity_name)
        self.security.authorize_entity(entity, "list", context)
        if limit < 1 or limit > 500:
            raise ValueError("distinct limit must be between 1 and 500")
        self._require_queryable_field(entity, entity_name, field_name, context)
        for condition in filters:
            self._require_queryable_field(
                entity, entity_name, condition.field, context
            )
        normalized = tuple(
            _normalize_filter(self.model, entity, condition)
            for condition in filters
        ) + self._related_filters(entity, related, context)
        # The list a funnel offers is drawn from the rows the grid shows, so
        # the view's chosen filter narrows it exactly as it narrows the page.
        criteria, _bindings = self._query_criteria(
            entity_name, None, named_filter, context
        )
        values, truncated = self.repository.distinct(
            entity_name,
            field_name,
            filters=normalized,
            row_criteria=(
                *self.security.row_criteria(entity_name, "list"),
                *criteria,
            ),
            criteria_parameters=self.security.policy_parameters(context),
            relationships=self._relationship_plan(
                entity_name,
                context,
                operations=("list",),
                criteria=criteria,
            ),
            limit=limit,
        )
        field = entity.fields[field_name]
        displays: dict[Any, str | None] = {}
        if field.metadata["type"] == "reference" and field.target_entity:
            resolved = self.reference_displays(
                entity_name,
                tuple(
                    {field_name: value}
                    for value in values
                    if value is not None
                ),
                context,
            )
            displays = {
                value: resolved.display(field.target_entity, value)
                for value in values
                if value is not None
            }
        return DistinctValues(
            values=tuple((value, displays.get(value)) for value in values),
            truncated=truncated,
        )

    def _page_summaries(
        self,
        entity: NormalizedEntity,
        entity_name: str,
        requests: tuple[SummaryRequest, ...],
        filters: tuple[FilterCondition, ...],
        context: RequestContext,
        *,
        criteria: tuple[str, ...] = (),
        bindings: Mapping[str, Any] | None = None,
    ) -> tuple[tuple[SummaryRequest, Any], ...]:
        """Answer each summary over the whole set the page's query admits.

        The repository receives the page's own filters, row criteria and
        parameters -- and none of its sort, limit or cursor boundary --
        so the values describe everything the caller could page through.
        ``avg`` never reaches the repository: it is sum over count, divided
        here so null handling and rounding are one contract, not one per
        dialect.
        """

        if not requests:
            return ()
        primitives: list[SummaryRequest] = []
        for request in requests:
            wanted = (
                (SummaryRequest(request.field, "sum"), SummaryRequest(request.field, "count"))
                if request.function == "avg"
                else (request,)
            )
            for primitive in wanted:
                if primitive not in primitives:
                    primitives.append(primitive)
        computed = self.repository.aggregate(
            entity_name,
            tuple(primitives),
            filters=filters,
            row_criteria=(
                *self.security.row_criteria(entity_name, "list"),
                *criteria,
            ),
            criteria_parameters=self._criteria_parameters(context, bindings or {}),
            relationships=self._relationship_plan(
                entity_name,
                context,
                operations=("list",),
                criteria=criteria,
            ),
        )
        results: list[tuple[SummaryRequest, Any]] = []
        for request in requests:
            if request.function == "avg":
                value = _summary_average(
                    computed[SummaryRequest(request.field, "sum")],
                    computed[SummaryRequest(request.field, "count")],
                    scale=_summary_scale(entity.fields[request.field].metadata),
                )
            else:
                value = computed[request]
            results.append((request, value))
        return tuple(results)

    def reference_displays(
        self,
        entity_name: str,
        records: Sequence[Mapping[str, Any]],
        context: RequestContext,
    ) -> ReferenceDisplays:
        """Resolve how every reference in ``records`` names its target.

        One load per target entity, however many rows point at it, carrying
        the same authority a single read would have had: the target entity
        must be readable, the fields its display names must be readable, and
        its read policy still decides row by row.

        Every refusal degrades to absence rather than raising: a display it
        may not resolve is simply not there, and a renderer that gets nothing
        shows the stored identity, which is what it did before this existed.
        Absence is the only negative answer, so nothing here can distinguish
        a row the policy hid from one that was never there.
        """

        wanted: dict[str, dict[Any, None]] = {}
        self._collect_reference_identities(entity_name, records, context, wanted)
        entries: dict[tuple[str, Any], str] = {}
        for target_name, identities in wanted.items():
            if not identities:
                continue
            target = self.model.entity(target_name)
            # A reference to a deleted row still names it: the owning
            # application retrieves deleted objects when they are referenced
            # directly, and history must say what it pointed at. The real
            # read policies still decide.
            read_criteria = self.security.row_criteria(
                target_name, "read", include_soft_delete=False
            )
            rows = self.repository.get_many(
                target_name,
                list(identities),
                row_criteria=read_criteria,
                criteria_parameters=self.security.policy_parameters(context),
                relationships=self._criteria_plan(target_name, read_criteria, context),
            )
            for identity, values in rows.items():
                if not self.security.row_allowed(
                    target_name,
                    "read",
                    self._policy_values(target_name, values, "read", context),
                    context,
                    include_soft_delete=False,
                ):
                    # The adapter's criteria and this predicate disagreeing
                    # is worth knowing about, but the safe reading is the
                    # strict one, and it is indistinguishable to the caller
                    # from a row the policy refused outright.
                    continue
                entries[(target_name, identity)] = record_display(target, values)
        return ReferenceDisplays(entries)

    def _collect_reference_identities(
        self,
        entity_name: str,
        records: Sequence[Mapping[str, Any]],
        context: RequestContext,
        wanted: dict[str, dict[Any, None]],
        skip: str | None = None,
    ) -> None:
        """Gather what each readable reference in ``records`` points at.

        Children are walked too: a collection grid shows references of its
        own, and resolving them with the page costs one more load rather
        than one per visible row.

        ``skip`` is the child's pointer back at the parent it arrived
        inside, which names a record the reader is already looking at. The
        adapters disagree about whether it is even populated on a hydrated
        child, so resolving it would put an adapter's habit on the wire.
        """

        entity = self.model.entity(entity_name)
        for field_name, field in entity.fields.items():
            field_type = field.metadata["type"]
            if field_name == skip:
                continue
            if field.target_entity is None or field_type not in {
                "reference",
                "collection",
            }:
                continue
            if collection_is_associated(field):
                continue
            if not self.security.can_read_field(entity_name, field_name, context):
                continue
            target = self.model.entity(field.target_entity)
            if not self.security.can_access_entity(target, "read", context):
                continue
            if field_type == "collection":
                children = [
                    item
                    for record in records
                    for item in (record.get(field_name) or ())
                    if isinstance(item, Mapping)
                ]
                if children:
                    inverse = field.metadata.get("inverse")
                    self._collect_reference_identities(
                        target.name,
                        children,
                        context,
                        wanted,
                        str(inverse) if inverse else None,
                    )
                continue
            if not self._display_is_visible(target, context):
                continue
            identities = wanted.setdefault(target.name, {})
            for record in records:
                value = record.get(field_name)
                if value is None or value is PROTECTED:
                    continue
                identities.setdefault(value, None)

    def _display_is_visible(
        self,
        target: NormalizedEntity,
        context: RequestContext,
    ) -> bool:
        """Report whether this principal may be shown how ``target`` names itself.

        A batched load reads stored scalars, so a display over a collection
        or a virtual computed field is not resolvable this way. Those fall
        back to the per-record fetch rather than being rendered from a value
        the batch never read.
        """

        names = display_fields(target)
        if not names:
            return False
        for field_name in names:
            if field_name not in target.fields:
                return False
            if not self.security.can_read_field(target.name, field_name, context):
                return False
            field = target.fields[field_name]
            computed = field.metadata.get("computed")
            if field.metadata["type"] == "collection" or (
                computed and computed.get("materialization") == "virtual"
            ):
                return False
        return True

    def commit(
        self,
        session: RecordSession,
        context: RequestContext,
        *,
        source: MutationSource = MutationSource.USER,
        acknowledged_warnings: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        session.ensure_active()
        entity = self.model.entity(session.entity)
        operation = "create" if session.is_new else "update"
        if self._unit_trail is not None:
            # The file store is a second store a unit cannot hold: a claim
            # or a release made inside it would outlive a rollback.
            touched = [
                name
                for name in file_fields(entity)
                if session.values.get(name) != session.original.get(name)
            ]
            if touched:
                raise ActionWriteError(
                    f"{entity.name} cannot change its files "
                    f"({', '.join(touched)}) inside a unit of work"
                )
        if source is MutationSource.ACTION:
            self.security.authorize_entity(entity, "read", context)
        else:
            self.security.authorize_entity(entity, operation, context)
        if not session.is_new:
            self._require_stored_row(
                entity,
                "read" if source is MutationSource.ACTION else "update",
                session.original,
                session.identity,
                context,
            )
        # The record as it was, with what its rules may read worked out:
        # every lock, the record's own and its lines', judges this.
        original = (
            session.original
            if session.is_new
            else self.rule_values(entity.name, session.original, context)
        )
        self._enforce_changes(entity, session, context, source, original)
        self._enforce_collection_changes(
            entity, session, context, source, original
        )
        values = deepcopy(session.values)
        self._fill_new_lines(entity, session, values, context)
        input_issues = [
            *self._coerce_values(entity.name, values),
            *self._collection_membership_issues(entity, session, values),
        ]
        if not input_issues:
            # Over the typed values, before what is required is asked: a
            # rule, or the hook, may be what fills it.
            self._apply_change_rules(entity, session, values, context, source, original)
            input_issues.extend(
                self._apply_save_hook(entity, session, values, context, original)
            )
        input_issues.extend(self._missing_required_inputs(entity, values))
        if input_issues:
            raise ValidationFailed(input_issues)
        self._apply_generators(entity, values, context)
        if session.is_new:
            self._assign_generated_identity(entity, values)
        self._compute_entity(entity.name, values, context)
        derived_issues = self._coerce_values(entity.name, values)
        if derived_issues:
            raise ValidationFailed(derived_issues)
        rules = self.rule_values(entity.name, values, context)
        issues = [
            *self._validate_entity(
                entity.name,
                values,
                rules=rules,
                context=context,
                stored=None if session.is_new else session.original,
            ),
            *self._reference_filter_issues(
                entity,
                session,
                values,
                context,
                rules=rules,
                original_rules={} if session.is_new else original,
            ),
            *self._attachment_issues(entity, session, values, context),
        ]
        # Errors always refuse; a warning refuses until its rule id is in the
        # acknowledged set. Info never blocks -- it rides the success as a
        # notice, alongside the warnings that were acknowledged, so the
        # caller sees what was accepted. Acknowledging an id that did not
        # fire is ignored: a client may echo a previous refusal wholesale.
        blockers = [
            issue
            for issue in issues
            if issue.severity == "error"
            or (
                issue.severity == "warning"
                and issue.rule not in acknowledged_warnings
            )
        ]
        if blockers:
            raise ValidationFailed(blockers)
        pending_notices = tuple(
            issue for issue in issues if issue.severity != "error"
        )
        if session.is_new:
            self.security.require_row(
                entity.name,
                "create",
                self._policy_values(entity.name, values, "create", context),
                context,
            )
        self._validate_uniqueness(entity, values, session.identity)
        write_operation = "read" if source is MutationSource.ACTION else operation
        claimed: list[str] = []
        attachment_plan = self._attachment_plan(entity, session, values)
        if attachment_plan and not session.is_new:
            self._claim_attachments(attachment_plan, str(session.identity), claimed)
        try:
            stored = self.repository.write(
                entity.name,
                values,
                primary_key=_primary_key(entity),
                version_field=_version_field(entity),
                expected_version=session.expected_version,
                is_new=session.is_new,
                row_criteria=(
                    ()
                    if session.is_new
                    else self.security.row_criteria(entity.name, write_operation)
                ),
                criteria_parameters=self.security.policy_parameters(context),
                references=_delete_references(self.model),
                collections=_delete_collections(self.model),
                relationships=(
                    None
                    if session.is_new
                    else self._relationship_plan(
                        entity.name, context, operations=(write_operation,)
                    )
                ),
                on_written=lambda connection, written: self._record_audit(
                    entity,
                    (
                        RecordAuditOperation.CREATE
                        if session.is_new
                        else RecordAuditOperation.UPDATE
                    ),
                    written[_primary_key(entity)],
                    {} if session.is_new else deepcopy(session.original),
                    written,
                    context,
                    source,
                    connection=connection,
                ),
            )
        except RowPolicyMismatch as error:
            self._release_claims(claimed)
            raise AuthorizationError(
                f"{context.principal.identifier!r} may not {write_operation} this "
                f"{entity.name} record"
            ) from error
        except WriteIntegrityError as error:
            # The pre-check ran on its own connection before this transaction
            # opened, so a duplicate could have landed in between. Asking again
            # says which field collided; a constraint this service does not
            # model is not a validation failure and must keep its own error.
            self._release_claims(claimed)
            issues = self._unique_conflicts(entity, values, session.identity)
            if not issues:
                raise
            raise ValidationFailed(issues) from error
        except BaseException:
            self._release_claims(claimed)
            raise
        if attachment_plan and session.is_new:
            self._claim_attachments(
                attachment_plan, str(stored[_primary_key(entity)]), claimed
            )
        self._release_replaced_attachments(entity, session, values)
        was_new = session.is_new
        original = {} if was_new else deepcopy(session.original)
        session.identity = stored[_primary_key(entity)]
        version_field = _version_field(entity)
        session.expected_version = (
            stored.get(version_field) if version_field is not None else None
        )
        session.notices = pending_notices
        stored = self._record_only(entity, stored)
        session.mark_committed(stored)
        del original, was_new  # the audit entry was written with the record
        return self._project(entity, stored, context)

    def _record_audit(
        self,
        entity: NormalizedEntity,
        operation: RecordAuditOperation,
        identity: Any,
        before: Mapping[str, Any],
        after: Mapping[str, Any],
        context: RequestContext,
        source: MutationSource,
        connection: Any = None,
    ) -> None:
        changes = _audit_changes(self.model, entity, operation, before, after)
        if not changes:
            return
        event = RecordAuditEvent(
            event_id=self._event_id_factory(),
            entity=entity.name,
            operation=operation,
            identity=deepcopy(identity),
            principal=context.principal.identifier,
            channel=str(context.channel),
            correlation_id=context.correlation_id,
            occurred_at=self._now(),
            source=str(source),
            changes=changes,
        )
        if self._unit_trail is not None and not self.audit_store.enlists(connection):
            self._unit_trail.append(event)
            return
        self.audit_store.record_audit(event, connection=connection)

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("record audit timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)

    def _missing_required_inputs(
        self, entity: NormalizedEntity, values: Mapping[str, Any]
    ) -> list[ValidationIssue]:
        issues: list[ValidationIssue] = []
        for field_name, field in entity.fields.items():
            metadata = field.metadata
            if not metadata.get("required"):
                continue
            if (
                metadata.get("generated_by")
                or metadata.get("primary_key")
                or metadata.get("computed")
                # The write assigns the token itself; a NULL one TIDE did
                # not write is healed by the commit, not refused by it.
                or metadata.get("concurrency_token")
            ):
                continue
            value = values.get(field_name)
            if value is None or value == "":
                issues.append(
                    ValidationIssue("required", f"{field_name} is required", (field_name,))
                )
        return issues

    def rollback(self, session: RecordSession) -> None:
        session.rollback()

    def _enforce_changes(
        self,
        entity: NormalizedEntity,
        session: RecordSession,
        context: RequestContext,
        source: MutationSource,
        original: Mapping[str, Any],
    ) -> None:
        unknown = set(session.values) - set(entity.fields)
        if unknown:
            raise ValidationFailed(
                [ValidationIssue("unknown_field", f"unknown field {name!r}", (name,)) for name in sorted(unknown)]
            )
        # One resolution of the entity's appearance rules for the whole write,
        # so a rule that disables a field is refused here rather than only
        # withheld by whichever renderer happened to ask.
        appearance = record_appearance(
            entity.metadata.get("appearance") or (),
            original,
        )
        for field_name in session.changed_fields:
            self._enforce_field_write(entity, field_name, context, source)
            if appearance.locks_record or field_name in appearance.locked:
                raise ImmutableFieldError(
                    field_name,
                    "an appearance rule disables it for this record",
                )
            immutable_when = entity.fields[field_name].metadata.get("immutable_when")
            if not immutable_when:
                continue
            try:
                locked = bool(evaluate_expression(immutable_when, original))
            except EVALUATION_ERRORS as error:
                # The same fallback `field_is_immutable` promised the renderer:
                # a condition this record's values defeat withholds the edit.
                raise ImmutableFieldError(
                    field_name,
                    f"condition {immutable_when!r} could not be evaluated",
                ) from error
            if locked:
                raise ImmutableFieldError(field_name, f"condition {immutable_when!r} is true")

    def _enforce_field_write(
        self,
        entity: NormalizedEntity,
        field_name: str,
        context: RequestContext,
        source: MutationSource,
    ) -> None:
        """Check that this mutation source may write this field at all."""

        metadata = entity.fields[field_name].metadata
        write_mode = metadata.get("write", "normal")
        if source is not MutationSource.SYSTEM and metadata.get("primary_key"):
            raise ImmutableFieldError(field_name, "primary keys are system-owned")
        if source is MutationSource.USER and (metadata.get("readonly") or write_mode != "normal"):
            raise ImmutableFieldError(field_name, f"write mode is {write_mode}")
        if source is MutationSource.ACTION and write_mode == "system":
            raise ImmutableFieldError(field_name, "field is system-owned")
        if (
            source is MutationSource.ACTION
            and metadata.get("readonly")
            and write_mode == "normal"
            and not metadata.get("computed")
        ):
            raise ImmutableFieldError(field_name, "readonly field is not action-owned")
        if source is not MutationSource.SYSTEM and not self.security.can_write_field(entity.name, field_name, context):
            raise AuthorizationError(f"field {field_name!r} is not writable")

    def _enforce_collection_changes(
        self,
        entity: NormalizedEntity,
        session: RecordSession,
        context: RequestContext,
        source: MutationSource,
        original: Mapping[str, Any],
    ) -> None:
        """Apply the same write rules to the items inside a collection.

        A child declares its own readonly, write-mode and field-policy rules,
        and nothing evaluated them: enforcement read only the owning record's
        changed fields. Comparison is against the child as loaded, because every
        renderer sends a collection back whole -- echoing a value the caller may
        not write is not an attempt to write it.

        A line's own `immutable_when` holds its field on that line: judged
        over the line as stored, its owner as stored, as `line_locks`
        answers every line editor. A line not stored yet keeps nothing,
        and is not held to it; what freezes a posted invoice's lines,
        new ones included, is the owner's own lock on the collection,
        derived from its transition's `locks_record`.
        """

        locks = line_locks(self.model.entities, entity, original)
        for field_name, field in entity.fields.items():
            if field.metadata.get("type") != "collection" or not field.target_entity:
                continue
            items = session.values.get(field_name)
            if not isinstance(items, list):
                continue
            target = self.model.entity(field.target_entity)
            key = _primary_key(target)
            loaded = {
                item[key]: item
                for item in (session.original.get(field_name) or ())
                if isinstance(item, Mapping) and item.get(key) is not None
            }
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                original = loaded.get(item.get(key), {})
                for child_field, value in item.items():
                    if child_field == key or child_field not in target.fields:
                        continue
                    if child_field in original and original[child_field] == value:
                        continue
                    if target.fields[child_field].metadata.get("computed"):
                        # Recomputed on the way in, so a supplied value cannot
                        # take effect. Renderers preview these totals in the
                        # inline editor and send them back; refusing would
                        # reject a value that was never going to be stored.
                        continue
                    self._enforce_field_write(target, child_field, context, source)
                    if child_field in locks.get(field_name, {}).get(
                        item.get(key), ()
                    ):
                        condition = target.fields[child_field].metadata[
                            "immutable_when"
                        ]
                        raise ImmutableFieldError(
                            child_field,
                            f"condition {condition!r} locks it on {field_name} "
                            f"line {item.get(key)!r}",
                        )

    def _collection_membership_issues(
        self,
        entity: NormalizedEntity,
        session: RecordSession,
        values: dict[str, Any],
    ) -> list[ValidationIssue]:
        """Check which rows a collection may claim, keep, and drop.

        Returning the key of a row already under this parent is how an edit is
        expressed. Inventing a key, or naming a row that belongs to a different
        parent, is not: the first lets a caller choose storage identity, and the
        second reassigns somebody else's row through this record.

        Dropping a row only means something when the collection deletes its
        orphans. Otherwise the row keeps pointing here, so the removal reverses
        itself on the next read; refusing is the honest answer.
        """

        issues: list[ValidationIssue] = []
        for field_name, field in entity.fields.items():
            if field.metadata.get("type") != "collection" or not field.target_entity:
                continue
            items = values.get(field_name)
            if not isinstance(items, list):
                # An absent collection means "leave it alone", not "empty it".
                continue
            key = _primary_key(self.model.entity(field.target_entity))
            owned = {
                item[key]
                for item in (session.original.get(field_name) or ())
                if isinstance(item, Mapping) and item.get(key) is not None
            }
            retained: set[Any] = set()
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                identity = item.get(key)
                if identity is None:
                    continue
                if identity in owned:
                    retained.add(identity)
                else:
                    issues.append(
                        ValidationIssue(
                            "identity",
                            f"{field_name} item {key} {identity!r} does not belong to this record",
                            (field_name,),
                        )
                    )
            if owned - retained and not field.metadata.get("orphan_delete"):
                issues.append(
                    ValidationIssue(
                        "orphan",
                        f"{field_name} does not delete orphans, so its items "
                        "cannot be removed through this record",
                        (field_name,),
                    )
                )
        return issues

    def _coerce_values(
        self,
        entity_name: str,
        values: dict[str, Any],
        *,
        owner: str | None = None,
    ) -> list[ValidationIssue]:
        """Coerce present values to their declared field types before any evaluation.

        ``owner`` names an owned row's reference to the record it is saved
        with. That is the record's to assign -- both adapters write it from
        the record, whatever the row in hand says -- so it is neither
        coerced nor looked up: asking the database whether the owner exists,
        once per row, would be a statement per line for a value nobody's
        input decides.
        """

        entity = self.model.entity(entity_name)
        issues: list[ValidationIssue] = [
            ValidationIssue("unknown_field", f"unknown field {name!r}", (name,))
            # _enforce_changes rejects unknown values on the record being
            # committed, but it never descends; a collection item has to be
            # held to the same contract or it reaches storage unchecked.
            for name in sorted(set(values) - set(entity.fields))
        ]
        for field_name, field in entity.fields.items():
            value = values.get(field_name)
            if value is None or field_name == owner:
                continue
            field_type = field.metadata["type"]
            if field_type == "reference":
                if field.target_entity is None:
                    issues.append(
                        ValidationIssue(
                            "reference",
                            f"{field_name} has no reference target",
                            (field_name,),
                        )
                    )
                    continue
                target = self.model.entity(field.target_entity)
                target_key = target.field(_primary_key(target))
                target_key_type = target_key.metadata["type"]
                coerced, valid = _coerce_scalar(target_key_type, value)
                if not valid:
                    issues.append(
                        ValidationIssue(
                            "type",
                            f"{field_name} must be a {target_key_type} reference value",
                            (field_name,),
                        )
                    )
                    continue
                values[field_name] = coerced
                if not self.repository.exists(field.target_entity, coerced):
                    issues.append(
                        ValidationIssue(
                            "reference",
                            f"{field_name} must reference an existing {field.target_entity}",
                            (field_name,),
                        )
                    )
                continue
            if field_type == "collection":
                if not isinstance(value, list):
                    issues.append(
                        ValidationIssue(
                            "type", f"{field_name} must be a list of records", (field_name,)
                        )
                    )
                    continue
                if field.target_entity:
                    for item in value:
                        if not isinstance(item, dict):
                            issues.append(
                                ValidationIssue(
                                    "type",
                                    f"{field_name} items must be records",
                                    (field_name,),
                                )
                            )
                            continue
                        issues.extend(
                            self._coerce_values(
                                field.target_entity,
                                item,
                                owner=field.metadata.get("inverse"),
                            )
                        )
                continue
            coerced, valid = _coerce_scalar(field_type, value)
            if valid:
                values[field_name] = coerced
            else:
                issues.append(
                    ValidationIssue(
                        "type", f"{field_name} must be a {field_type} value", (field_name,)
                    )
                )
        return issues

    def _apply_generators(self, entity: NormalizedEntity, values: dict[str, Any], context: RequestContext) -> None:
        for field_name, field in entity.fields.items():
            reference = field.metadata.get("generated_by")
            if reference and values.get(field_name) in {None, ""}:
                generator = self._generators.get(reference)
                if generator is None:
                    raise RuntimeError(f"no generator registered for {reference}")
                values[field_name] = generator(values, context, self.repository)

    def _assign_generated_identity(
        self, entity: NormalizedEntity, values: dict[str, Any]
    ) -> None:
        """Give a new record its uuid key here, before anything is written.

        An integer key is allocated by the database and read back afterwards,
        but a uuid needs no round trip -- and having it up front is what lets a
        master-detail write point child rows at a parent row that does not
        exist yet.

        A field declaring a ``server_default`` is deferring to the database's
        own generator instead. That is how a legacy ``NEWSEQUENTIALID()``
        column keeps its sequential keys, and with them the clustered index
        that random values would fragment, so that one is left alone and read
        back like an integer.
        """

        field = entity.field(_primary_key(entity))
        if field.metadata.get("type") != "uuid":
            return
        if field.metadata.get("server_default") is not None:
            return
        if values.get(field.name) is None:
            values[field.name] = uuid4()

    def _compute_entity(
        self,
        entity_name: str,
        values: dict[str, Any],
        context: RequestContext,
    ) -> None:
        """Work out the stored calculated fields of a record being saved.

        An owned row's are worked out first, each reading its owner through
        its reference as the owner stands in this save, and the row itself
        keeps the reference it had; the write assigns it. A field walking a
        reference reads the row it reaches as a rule does -- loaded once
        for every row of the save, held to its read criteria -- and the
        reference is left an identity: the walk is laid on a copy.
        """

        self._compute_rows(self.model.entity(entity_name), [values], context)

    def _compute_rows(
        self,
        entity: NormalizedEntity,
        rows: Sequence[dict[str, Any]],
        context: RequestContext,
        *,
        owner: tuple[str, NormalizedEntity, Sequence[dict[str, Any]]]
        | None = None,
    ) -> None:
        for field_name, field in entity.fields.items():
            if field.metadata["type"] != "collection" or not field.target_entity:
                continue
            inverse = field.metadata.get("inverse")
            items: list[dict[str, Any]] = []
            owners: list[dict[str, Any]] = []
            for row in rows:
                for item in row.get(field_name) or []:
                    items.append(item)
                    owners.append(row)
            if items:
                self._compute_rows(
                    self.model.entity(field.target_entity),
                    items,
                    context,
                    owner=(inverse, entity, owners) if inverse else None,
                )
        remaining = {
            name
            for name, field in entity.fields.items()
            if field.metadata.get("computed", {}).get("materialization") == "stored"
        }
        if not remaining:
            return
        walks = self._stored_walks(entity)
        subjects: Sequence[dict[str, Any]] = rows
        if walks:
            # Copies, so a walk never lays a row where an identity is
            # saved; one copy of each owner, shared by its rows.
            held: dict[int, dict[str, Any]] = {}
            subjects = [self._held(entity, row) for row in rows]
            if owner is not None:
                inverse, owner_entity, owner_rows = owner
                for subject, owner_row in zip(subjects, owner_rows):
                    subject[inverse] = held.setdefault(
                        id(owner_row), self._held(owner_entity, owner_row)
                    )
            self._lay_walks(subjects, walks, context, masked=False)
        elif owner is not None:
            inverse, _owner_entity, owner_rows = owner
            subjects = [
                {**row, inverse: owner_row}
                for row, owner_row in zip(rows, owner_rows)
            ]
        while remaining:
            progressed = False
            for field_name in tuple(remaining):
                field = entity.fields[field_name]
                local_dependencies = {dependency.split(".", 1)[0] for dependency in field.dependencies}
                if local_dependencies & remaining:
                    continue
                for row, subject in zip(rows, subjects):
                    value = evaluate_expression(
                        field.metadata["computed"]["expression"], subject
                    )
                    row[field_name] = value
                    subject[field_name] = value
                remaining.remove(field_name)
                progressed = True
            if not progressed:
                raise RuntimeError(f"computed dependency cycle in {entity.name}")

    def _held(
        self, entity: NormalizedEntity, row: Mapping[str, Any]
    ) -> dict[str, Any]:
        return held_copy(self.model.entities, entity, row)

    def _reference_filter_issues(
        self,
        entity: NormalizedEntity,
        session: RecordSession,
        values: dict[str, Any],
        context: RequestContext,
        *,
        rules: Mapping[str, Any],
        original_rules: Mapping[str, Any],
    ) -> list[ValidationIssue]:
        """Refuse newly chosen rows a reference's lookup_filter excludes.

        The choosing moment is gated: a value that arrives unchanged
        never re-fires, whoever wrote it -- TIDE tolerates rows it did not
        write, and a history referencing a since-retired row stays editable.
        The one exception is a filter that reads its record (``$this``):
        when what it reads changed, the stored choice is chosen again,
        under the record it now belongs to (ruled 2026-12-11, "D2 A").
        ``rules`` and ``original_rules`` are the record as saved and as it
        was, with what their rules walk to laid on -- a line's owner as
        edited. A target that does not load keeps the repository's own
        behaviour; eligibility is a question about rows that exist.
        """

        issues: list[ValidationIssue] = []
        original: Mapping[str, Any] = {} if session.is_new else session.original
        self._collect_reference_filter_issues(
            entity, values, original, issues, context, rules, original_rules
        )
        return issues

    def _collect_reference_filter_issues(
        self,
        entity: NormalizedEntity,
        values: Mapping[str, Any],
        original: Mapping[str, Any],
        issues: list[ValidationIssue],
        context: RequestContext,
        held: Mapping[str, Any],
        held_original: Mapping[str, Any],
    ) -> None:
        for field_name, field in entity.fields.items():
            metadata = field.metadata
            if metadata["type"] == "reference" and field.target_entity:
                declared = metadata.get("lookup_filter")
                live = self.security.soft_delete_criteria(field.target_entity)
                value = values.get(field_name)
                if not (declared or live) or value is None:
                    continue
                reads = tuple(metadata.get("lookup_this") or ())
                bindings = {
                    f"this.{path}": held_this_value(
                        self.model.entities, entity, held, path
                    )
                    for path in reads
                }
                changed: tuple[str, ...] = ()
                if original.get(field_name) == value:
                    changed = tuple(
                        path
                        for path in reads
                        if bindings[f"this.{path}"]
                        != held_this_value(
                            self.model.entities, entity, held_original, path
                        )
                    )
                    if not changed:
                        continue
                try:
                    # A model-level read: eligibility is the model's rule
                    # about the row, so the writer's row policies on the
                    # target do not participate.
                    target_row = self.repository.get(field.target_entity, value)
                except NotFoundError:
                    continue
                if not changed and not all(
                    bool(evaluate_expression(criterion, target_row))
                    for criterion in live
                ):
                    # The same rule as the lookup filter: a deleted row may
                    # not be newly chosen, while a stored reference to one
                    # that arrives unchanged is history and is left alone.
                    issues.append(
                        ValidationIssue(
                            "deleted_reference",
                            f"{field_name} references a deleted record",
                            (field_name,),
                        )
                    )
                    continue
                if declared and not (
                    # A filter counting the target's associated rows is the
                    # picker's question, asked of the repository as it was.
                    self._repository_admits(
                        field.target_entity,
                        value,
                        (str(declared),),
                        context,
                        bindings,
                    )
                    if self.security.reads_associated(
                        field.target_entity, str(declared)
                    )
                    else evaluate_expression(
                        str(declared), target_row, parameters=bindings
                    )
                ):
                    issues.append(
                        ValidationIssue(
                            "lookup_filter",
                            (
                                f"{field_name} no longer fits its lookup filter "
                                f"now that {' and '.join(changed)} changed"
                                if changed
                                else f"{field_name} references a row its lookup "
                                "filter excludes"
                            ),
                            (field_name,),
                        )
                    )
            elif metadata["type"] == "collection" and field.target_entity:
                child_entity = self.model.entity(field.target_entity)
                child_key = _primary_key(child_entity)
                original_children: dict[Any, Mapping[str, Any]] = {}
                for item in original.get(field_name) or ():
                    identity = item.get(child_key)
                    if identity is not None:
                        original_children[identity] = item
                held_children: dict[Any, Mapping[str, Any]] = {}
                for item in held_original.get(field_name) or ():
                    if isinstance(item, Mapping) and item.get(child_key) is not None:
                        held_children[item.get(child_key)] = item
                held_items = held.get(field_name)
                items = values.get(field_name) or ()
                for index, item in enumerate(items):
                    # The held copy keeps the list's order: item for item,
                    # each naming its owner as it stands in hand.
                    held_item = (
                        held_items[index]
                        if isinstance(held_items, list) and index < len(held_items)
                        else item
                    )
                    self._collect_reference_filter_issues(
                        child_entity,
                        item,
                        original_children.get(item.get(child_key), {}),
                        issues,
                        context,
                        held_item,
                        held_children.get(item.get(child_key), {}),
                    )

    def _validate_entity(
        self,
        entity_name: str,
        values: dict[str, Any],
        *,
        context: RequestContext,
        stored: Mapping[str, Any] | None,
        rules: Mapping[str, Any] | None = None,
        skip_fields: frozenset[str] = frozenset(),
    ) -> list[ValidationIssue]:
        """Check each field's value, then the entity's rules, and each owned row's.

        The fields are checked as they will be saved; the rules read
        ``rules``, the values worked out for them -- calculated fields, the
        rows they walk to, an owned row's owner -- where a reference may
        hold the row it names, or nothing for a row its reader may not
        see, and is no longer the value to check. A rule answered by the
        application's Python is handed the record as saved, a copy, and
        ``stored``: the row as stored, None for one not stored yet.
        """

        entity = self.model.entity(entity_name)
        issues: list[ValidationIssue] = []
        for field_name, field in entity.fields.items():
            if field_name in skip_fields:
                continue
            metadata = field.metadata
            if (metadata.get("computed") or {}).get("materialization") == "virtual":
                # Worked out, never entered: a value a rule below may read,
                # not an input to check.
                continue
            if metadata.get("concurrency_token"):
                # The write assigns the token itself: a NULL one TIDE did
                # not write is healed by the commit, so validating its
                # stored value would refuse the very edit that fixes it.
                continue
            value = values.get(field_name)
            if metadata.get("required") and (value is None or value == ""):
                issues.append(ValidationIssue("required", f"{field_name} is required", (field_name,)))
                continue
            if value is not None and metadata.get("minimum") is not None and value < metadata["minimum"]:
                issues.append(ValidationIssue("minimum", f"{field_name} is below its minimum", (field_name,)))
            if value is not None and metadata.get("maximum") is not None and value > metadata["maximum"]:
                issues.append(ValidationIssue("maximum", f"{field_name} exceeds its maximum", (field_name,)))
            if value is not None and metadata["type"] == "choice" and value not in metadata.get("choices", ()):
                issues.append(ValidationIssue("choice", f"{field_name} has an invalid choice", (field_name,)))
            if value is not None and not _value_is_captioned(value, metadata):
                # A captioned field stores a code that stands for something.
                # Refusing an uncaptioned one is what makes the map a contract
                # rather than a display convenience, and it applies on every
                # surface because it is enforced here.
                issues.append(
                    ValidationIssue(
                        "value",
                        f"{field_name} is not one of its declared values",
                        (field_name,),
                    )
                )
            if value is not None and metadata["type"] == "decimal":
                issues.extend(_decimal_shape_issues(field_name, value, metadata))
            edit_mask = metadata.get("edit_mask")
            if (
                value is not None
                and metadata["type"] == "string"
                and isinstance(edit_mask, Mapping)
                and re.fullmatch(str(edit_mask["regex"]), value) is None
            ):
                issues.append(
                    ValidationIssue(
                        "edit_mask",
                        f"{field_name} does not match its required format",
                        (field_name,),
                    )
                )
            if metadata["type"] == "collection" and field.target_entity:
                inverse = metadata.get("inverse")
                held = rules.get(field_name) if rules is not None else None
                key = _primary_key(self.model.entity(field.target_entity))
                stored_lines = {
                    line.get(key): line
                    for line in ((stored or {}).get(field_name) or ())
                    if isinstance(line, Mapping) and line.get(key) is not None
                }
                for index, item in enumerate(value or []):
                    issues.extend(
                        self._validate_entity(
                            field.target_entity,
                            item,
                            context=context,
                            stored=(
                                stored_lines.get(item.get(key))
                                if isinstance(item, Mapping) and item.get(key) is not None
                                else None
                            ),
                            rules=(
                                held[index]
                                if isinstance(held, list) and index < len(held)
                                else None
                            ),
                            skip_fields=frozenset({inverse}) if inverse else frozenset(),
                        )
                    )
        subject = values if rules is None else rules
        for rule in entity.metadata.get("validations", ()):
            when = rule.get("when")
            if when and not evaluate_expression(when, subject):
                continue
            assertion = rule.get("assert")
            if assertion:
                holds = bool(evaluate_expression(assertion, subject))
            else:
                holds = self._answer_validation(
                    entity, str(rule["handler"]), values, stored, context
                )
            if not holds:
                issues.append(
                    ValidationIssue(
                        rule["id"],
                        rule["message"],
                        tuple(rule.get("fields", ())),
                        rule.get("severity", "error"),
                    )
                )
        return issues

    def _answer_validation(
        self,
        entity: NormalizedEntity,
        reference: str,
        values: Mapping[str, Any],
        stored: Mapping[str, Any] | None,
        context: RequestContext,
    ) -> bool:
        handler = self._validations.get(reference)
        if handler is None:
            raise RuntimeError(f"no validation handler registered for {reference}")
        return bool(
            handler(
                SaveEvent(
                    entity=entity.name,
                    record=deepcopy(dict(values)),
                    stored=None if stored is None else deepcopy(stored),
                    context=context,
                    read=self._read_as_stored,
                )
            )
        )

    def _unique_conflicts(
        self, entity: NormalizedEntity, values: dict[str, Any], identity: Any
    ) -> list[ValidationIssue]:
        """Name the unique fields whose value another record already holds.

        A null never collides, matching the database: SQL uniqueness ignores
        NULL, so two customers may both omit an email.
        """

        issues: list[ValidationIssue] = []
        for field_name, field in entity.fields.items():
            if not field.metadata.get("unique") or values.get(field_name) is None:
                continue
            if self.repository.unique_conflict(
                entity.name,
                field_name,
                values[field_name],
                exclude_identity=identity,
                live=_soft_delete_markers(self.model).get(entity.name),
            ):
                issues.append(
                    ValidationIssue(
                        "unique",
                        f"{field_name} must be unique",
                        (field_name,),
                    )
                )
        return issues

    def _attachment_plan(
        self,
        entity: NormalizedEntity,
        session: RecordSession,
        values: Mapping[str, Any],
    ) -> tuple[tuple[str, str], ...]:
        original: Mapping[str, Any] = {} if session.is_new else session.original
        return claim_plan(entity, values, original)

    def _attachment_issues(
        self,
        entity: NormalizedEntity,
        session: RecordSession,
        values: Mapping[str, Any],
        context: RequestContext,
    ) -> list[ValidationIssue]:
        plan = self._attachment_plan(entity, session, values)
        if not plan:
            return []
        if self.attachments is None:
            # Said in the field's own words rather than raised as a server
            # fault: a deployment that never configured a file store is a
            # misconfiguration, and the person holding the form should be
            # told which field cannot be saved.
            return [
                ValidationIssue(
                    "attachment",
                    "this server has nowhere to keep files",
                    (field_name,),
                )
                for field_name, _ in plan
            ]
        issues: list[ValidationIssue] = []
        for field_name, guid in plan:
            issues.extend(
                self.attachments.claim_issues(
                    entity.name,
                    field_name,
                    guid,
                    principal=context.principal.identifier,
                )
            )
        return issues

    def _claim_attachments(
        self,
        plan: Sequence[tuple[str, str]],
        record_id: str,
        claimed: list[str],
    ) -> None:
        """Attach each named upload to this record, remembering what stuck.

        Claiming before the write where the identity is already known, so a
        crash in between leaves a claimed row a reconciliation can see rather
        than bytes the sweep would reclaim out from under a written record.
        A create cannot do that -- its identity does not exist until the row
        does -- so it claims immediately afterwards instead, which is why the
        caller passes the list to compensate from.
        """

        if self.attachments is None:
            return
        for _, guid in plan:
            self.attachments.claim(guid, record_id)
            claimed.append(guid)

    def _release_claims(self, claimed: Sequence[str]) -> None:
        if self.attachments is None or not claimed:
            return
        self.attachments.release(claimed)

    def _release_replaced_attachments(
        self,
        entity: NormalizedEntity,
        session: RecordSession,
        values: Mapping[str, Any],
    ) -> None:
        """Let go of what a save replaced or cleared, once it is durable.

        After the write, never before: a save that failed must leave the
        record holding exactly the file it held.
        """

        if self.attachments is None or session.is_new:
            return
        replaced = released_guids(entity, values, session.original)
        if replaced:
            self.attachments.release(replaced)

    def _validate_uniqueness(self, entity: NormalizedEntity, values: dict[str, Any], identity: Any) -> None:
        issues = self._unique_conflicts(entity, values, identity)
        if issues:
            raise ValidationFailed(issues)

    def calculated_field_readable(
        self,
        entity_name: str,
        field_name: str,
        context: RequestContext,
    ) -> bool:
        """Whether this principal may read every entity a calculated
        field walks into.

        The security engine already answers for *fields*: a computed field
        is readable only if everything it is made of is, however far the
        expression walks. What it does not look at is the entity -- a
        principal with no read permission on customers at all holds no
        field policy against a customer's name. This is that half, and a
        caller asks both.
        """

        return all(
            self.security.can_access_entity(
                self.model.entity(target), "read", context
            )
            for target in entities_reached(
                self.model.entity(entity_name).fields[field_name].metadata
            )
        )

    def _calculated_fields(self, entity: NormalizedEntity) -> tuple[CalculatedField, ...]:
        cached = self._calculated_cache.get(entity.name)
        if cached is None:
            cached = calculated_fields(entity, self.model.entities)
            self._calculated_cache[entity.name] = cached
        return cached

    def _calculated_values(
        self,
        entity: NormalizedEntity,
        records: Sequence[Mapping[str, Any]],
        context: RequestContext,
        *,
        masked: bool = True,
        only: frozenset[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Work out every queryable calculated field for ``records``.

        The references the fields walk are loaded once for the whole batch
        and laid onto a copy of each row; the fields are then worked out on
        that copy. The same authority a direct read would have: a field the
        principal may not read end to end projects as protected, and a row
        the target's read criteria refuse -- a policy, or a deleted marker
        -- is as absent as one that was never there, which is exactly what
        the SQL adapter's subquery answers when the field is filtered or
        sorted.
        """

        fields = self._calculated_fields(entity)
        if only is not None:
            fields = tuple(field for field in fields if field.name in only)
        resolved: list[dict[str, Any]] = [{} for _ in records]
        if not fields:
            return resolved
        readable = []
        for field in fields:
            # Unmasked is a rule's reading: the model's, not the reader's.
            if not masked or self.calculated_field_readable(
                entity.name, field.name, context
            ):
                readable.append(field)
                continue
            for values in resolved:
                values[field.name] = PROTECTED
        subjects: list[dict[str, Any]] = [dict(record) for record in records]
        # The walks every field reads through, each row put on the copy
        # once however many fields pass through it. The rows are laid as
        # stored: a field's own readability was settled above.
        self._lay_walks(
            subjects,
            {
                walk[: depth + 1]: frozenset()
                for field in readable
                for walk in field.walks
                for depth in range(len(walk))
            },
            context,
            masked=False,
        )
        self._lay_database_answers(entity, readable, subjects, context)
        for values, subject in zip(resolved, subjects):
            for field in readable:
                values[field.name] = calculate(
                    field, subject, database_answered=True
                )
        return resolved

    def _lay_walks(
        self,
        subjects: Sequence[dict[str, Any]],
        walks: Mapping[Walk, frozenset[str]],
        context: RequestContext,
        *,
        masked: bool,
    ) -> None:
        """Follow ``walks`` on ``subjects``, each row laid where its identity was.

        Shortest walk first, so a row is on its holder before anything is
        walked from it; an owned collection's rows are in hand and are
        walked on from each, and a row already laid -- an owned row's
        owner -- is walked on as it stands. Each target is read once for
        the whole batch and held to its read criteria: a row a policy
        hides, or a deleted one, is as absent as one never there, which
        is what the SQL adapter's join answers. A reached row's virtual
        calculated fields that a walk reads are worked out on it.

        ``masked`` lays rows as this principal reads them -- a field it may
        not read is withheld, and a reference into an entity it may not
        read is withheld whole -- for a verdict a reader is shown.
        Unmasked is a rule's reading: the model's, not the reader's.
        """

        if not walks or not subjects:
            return
        parameters = self.security.policy_parameters(context)
        loaded: dict[tuple[str, Any], Mapping[str, Any] | None] = {}
        for edge in sorted(walks, key=len):
            *before, (hop, target) = edge
            target_entity = self.model.entity(target)
            nodes = rows_reached(subjects, before)
            holders = [node for node in nodes if unfollowed(node.get(hop))]
            if holders and masked and not self.security.can_access_entity(
                target_entity, "read", context
            ):
                for node in holders:
                    node[hop] = PROTECTED
                holders = []
            missing = list(
                {
                    node[hop]
                    for node in holders
                    if (target, node[hop]) not in loaded
                }
            )
            if missing:
                read_criteria = self.security.row_criteria(target, "read")
                rows = self.repository.get_many(
                    target,
                    missing,
                    row_criteria=read_criteria,
                    criteria_parameters=parameters,
                    relationships=self._criteria_plan(target, read_criteria, context),
                )
                for identity in missing:
                    row = rows.get(identity)
                    if row is not None and not self.security.row_allowed(
                        target,
                        "read",
                        self._policy_values(target, row, "read", context),
                        context,
                    ):
                        row = None
                    loaded[(target, identity)] = row
            for node in holders:
                reached = loaded[(target, node[hop])]
                if reached is None:
                    node[hop] = None
                elif masked:
                    node[hop] = {
                        name: (
                            value
                            if self.security.can_read_field(target, name, context)
                            else PROTECTED
                        )
                        for name, value in reached.items()
                    }
                else:
                    node[hop] = dict(reached)
            if walks[edge]:
                self._lay_walked_calculations(
                    target_entity,
                    rows_reached(nodes, [(hop, target)]),
                    walks[edge],
                    context,
                    masked=masked,
                )

    def _lay_walked_calculations(
        self,
        entity: NormalizedEntity,
        rows: Sequence[dict[str, Any]],
        names: frozenset[str],
        context: RequestContext,
        *,
        masked: bool,
    ) -> None:
        """Work out on rows a walk reached the virtual fields it reads there.

        A stored row holds no virtual field, and a row in hand holds the
        ones its own rules read; the rest are worked out as a read works
        them out, in declaration order, each able to read the ones before.
        """

        virtual = [
            name
            for name, field in entity.fields.items()
            if name in names
            and (field.metadata.get("computed") or {}).get("materialization")
            == "virtual"
        ]
        unique = list({id(row): row for row in rows}.values())
        pending = [row for row in unique if any(name not in row for name in virtual)]
        if not virtual or not pending:
            return
        queryable = frozenset(virtual) & {
            field.name for field in self._calculated_fields(entity)
        }
        if queryable:
            answers = self._calculated_values(
                entity, pending, context, masked=masked, only=queryable
            )
            for row, answered in zip(pending, answers):
                for name, value in answered.items():
                    row.setdefault(name, value)
        for row in pending:
            for name in virtual:
                if name in row or name in queryable:
                    continue
                if masked and not self.security.can_read_field(
                    entity.name, name, context
                ):
                    row[name] = PROTECTED
                    continue
                try:
                    row[name] = evaluate_expression(
                        entity.fields[name].metadata["computed"]["expression"],
                        GuardedConditionValues(row) if masked else row,
                    )
                except EVALUATION_ERRORS:
                    row[name] = None

    def _lay_database_answers(
        self,
        entity: NormalizedEntity,
        fields: Sequence[CalculatedField],
        subjects: Sequence[dict[str, Any]],
        context: RequestContext,
    ) -> None:
        """Put the database's answers on ``subjects``, one ask for them all.

        A field counting rows its record does not hold is answered for the
        stored row by the repository; the rest of the field, and every
        field built from it, is then worked out on the subject as usual. A
        row the store does not hold -- a record being created -- holds none
        of the rows counted, and answers as an empty list does.
        """

        answered = tuple(
            dict.fromkeys(
                step.name
                for field in fields
                for step in field.steps
                if step.database and not step.prefix
            )
        )
        if not answered:
            return
        key = _primary_key(entity)
        plan = RelationshipLoadPlan(
            entity_criteria=self._entity_read_criteria(),
            calculated=self._calculated_fields(entity),
            criteria_parameters=self.security.policy_parameters(context),
        )
        answers = self.repository.calculate(
            entity.name,
            [subject[key] for subject in subjects if subject.get(key) is not None],
            answered,
            relationships=plan,
        )
        by_name = {field.name: field for field in plan.calculated}
        for subject in subjects:
            found = answers.get(subject.get(key))
            for name in answered:
                if found is not None:
                    subject[name] = found.get(name)
                    continue
                unstored: dict[str, Any] = {
                    collection.field: [] for collection in by_name[name].collections
                }
                subject[name] = calculate(by_name[name], {**subject, **unstored})

    def rule_values(
        self,
        entity_name: str,
        values: Mapping[str, Any],
        context: RequestContext,
    ) -> dict[str, Any]:
        """``values`` with the calculated fields the entity's rules read.

        A virtual calculated field has no column, so a record in hand -- a
        session's values, its original -- holds none, and a validation, an
        ``immutable_when``, an appearance rule or an action's condition
        reading one saw nothing. They are worked out onto a copy as the
        record a person reads shows them, but never withheld: a rule is the
        model's, not the reader's. A count is the stored row's; a record
        not yet stored holds none of the rows it counts. Owned rows get
        the same, for their own entity's rules -- and each holds its owner
        through its reference as the owner stands in ``values``, unsaved
        changes included, so a line's rule reading ``invoice.currency``
        reads the currency being saved. A record not yet stored has no
        stored owner to read; this one is there either way.
        """

        entity = self.model.entity(entity_name)
        held = self._held(entity, values)
        self._work_rule_values(entity, [held], context)
        return held

    def walked_values(
        self,
        entity_name: str,
        records: Sequence[Mapping[str, Any]],
        expressions: Iterable[object],
        context: RequestContext,
    ) -> list[dict[str, Any]]:
        """Copies of ``records`` as read, with the rows ``expressions`` walk to.

        For what a reader is shown -- a verdict on the record, a report's
        line -- so each row is laid as this principal reads it: a value
        withheld from them is withheld there too, and a condition reading
        it cannot be evaluated for them (``GuardedConditionValues``). Read
        once for all of ``records``. The records themselves are untouched.
        """

        entity = self.model.entity(entity_name)
        return self._walked(
            entity,
            records,
            expression_walks(entity, self.model.entities, expressions),
            context,
        )

    def state_values(
        self,
        entity_name: str,
        records: Sequence[Mapping[str, Any]],
        context: RequestContext,
    ) -> list[dict[str, Any]]:
        """``walked_values`` for what a record's state is judged by.

        Its appearance rules, its fields' ``immutable_when`` and its
        actions' conditions: the verdicts REST sends beside a record and a
        page, read by every renderer.
        """

        entity = self.model.entity(entity_name)
        walks = self._state_walk_cache.get(entity.name)
        if walks is None:
            walks = state_walks(entity, self.model.entities)
            self._state_walk_cache[entity.name] = walks
        return self._walked(entity, records, walks, context)

    def _walked(
        self,
        entity: NormalizedEntity,
        records: Sequence[Mapping[str, Any]],
        walks: Mapping[Walk, frozenset[str]],
        context: RequestContext,
    ) -> list[dict[str, Any]]:
        if not walks:
            return [dict(record) for record in records]
        copies = [self._held(entity, record) for record in records]
        self._lay_walks(copies, walks, context, masked=True)
        return copies

    def _work_rule_values(
        self,
        entity: NormalizedEntity,
        result: Sequence[dict[str, Any]],
        context: RequestContext,
    ) -> None:
        """Lay on held rows what their rules read, and on their owned rows.

        The rows each rule walks to, first, so a calculated field built
        on a walk reads it too; then the virtual calculated fields; then
        the same for every owned row of the batch, in one batch per level.
        """

        self._lay_walks(result, self._rule_walks(entity), context, masked=False)
        needed = self._rule_calculations(entity)
        if needed and result:
            queryable = needed & {
                field.name for field in self._calculated_fields(entity)
            }
            if queryable:
                answers = self._calculated_values(
                    entity, result, context, masked=False, only=queryable
                )
                for row, answered in zip(result, answers):
                    row.update(answered)
            # The rest in declaration order, as a read projects them: each
            # may read the ones before it.
            for row in result:
                for name, field in entity.fields.items():
                    if name not in needed or name in queryable:
                        continue
                    try:
                        row[name] = evaluate_expression(
                            field.metadata["computed"]["expression"], row
                        )
                    except EVALUATION_ERRORS:
                        row[name] = None
        for name, field in entity.fields.items():
            if not (collection_is_owned(field) and field.target_entity):
                continue
            items = [
                item
                for row in result
                if isinstance(row.get(name), list)
                for item in row[name]
                if isinstance(item, dict)
            ]
            if items:
                self._work_rule_values(
                    self.model.entity(field.target_entity), items, context
                )

    def _rule_walks(self, entity: NormalizedEntity) -> dict[Walk, frozenset[str]]:
        """The references the rules checked on a record in hand walk.

        Its validations, locks, appearance rules and action conditions,
        and the virtual calculated fields they read that are worked out
        over the row in hand rather than queried.
        """

        cached = self._rule_walk_cache.get(entity.name)
        if cached is None:
            queryable = {field.name for field in self._calculated_fields(entity)}
            cached = expression_walks(
                entity,
                self.model.entities,
                [
                    *_rule_expressions(entity),
                    *(
                        entity.fields[name].metadata["computed"]["expression"]
                        for name in self._rule_calculations(entity)
                        if name not in queryable
                    ),
                ],
            )
            self._rule_walk_cache[entity.name] = cached
        return cached

    def _stored_walks(self, entity: NormalizedEntity) -> dict[Walk, frozenset[str]]:
        """The references the stored calculated fields walk."""

        cached = self._stored_walk_cache.get(entity.name)
        if cached is None:
            cached = expression_walks(
                entity,
                self.model.entities,
                [
                    computed["expression"]
                    for field in entity.fields.values()
                    if (computed := field.metadata.get("computed"))
                    and computed.get("materialization") == "stored"
                ],
            )
            self._stored_walk_cache[entity.name] = cached
        return cached

    def _rule_calculations(self, entity: NormalizedEntity) -> frozenset[str]:
        """The virtual calculated fields the entity's own rules read.

        Only these are worked out for a rule, so an entity whose rules read
        none pays nothing.
        """

        cached = self._rule_calculation_cache.get(entity.name)
        if cached is not None:
            return cached
        expressions = _rule_expressions(entity)
        virtual = {
            name
            for name, field in entity.fields.items()
            if (field.metadata.get("computed") or {}).get("materialization")
            == "virtual"
        }
        needed: set[str] = set()
        pending = [
            path[0]
            for expression in expressions
            if expression
            for path in expression_paths(str(expression))
        ]
        while pending:
            name = pending.pop()
            if name in needed or name not in virtual:
                continue
            needed.add(name)
            pending.extend(
                dependency.split(".", 1)[0]
                for dependency in entity.fields[name].dependencies
            )
        result = frozenset(needed)
        self._rule_calculation_cache[entity.name] = result
        return result

    def _entity_read_criteria(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """Every entity's read criteria for this principal, as a plan carries them."""

        return tuple(
            (candidate, read_criteria)
            for candidate in self.model.entities
            if (read_criteria := self.security.row_criteria(candidate, "read"))
        )

    def _entity_criteria_reach(
        self, entity_criteria: tuple[tuple[str, tuple[str, ...]], ...]
    ) -> tuple[
        tuple[tuple[str, tuple[CriteriaWalk, ...]], ...],
        frozenset[tuple[str, str]],
    ]:
        """What each entity's own criteria read beyond its row.

        The references they walk, by entity, and every associated
        collection they count. A repository holding plain rows holds a row
        a walk reaches, a counted row or an owned row to its entity's
        criteria, as SQL does, and has to be told what those read.
        """

        cached = self._criteria_reach_cache.get(entity_criteria)
        if cached is None:
            paths = tuple(
                (entity, walks)
                for entity, criteria in entity_criteria
                if (walks := _criteria_reference_walks(self.model, entity, criteria))
            )
            edges = frozenset(
                edge
                for entity, criteria in entity_criteria
                for edge in _criteria_collection_edges(self.model, entity, criteria)
            )
            cached = self._criteria_reach_cache[entity_criteria] = (paths, edges)
        return cached

    def _relationship_plan(
        self,
        entity_name: str,
        context: RequestContext,
        *,
        operations: tuple[str, ...],
        criteria: tuple[str, ...] = (),
    ) -> RelationshipLoadPlan:
        """What a read of ``entity_name`` loads beside its own rows.

        ``criteria`` are the declared rules this one query added by name --
        a lookup filter, a view's named filter. An associated collection
        they count is named, the way a policy's is, and the references they
        walk too, so a repository holding plain rows can follow them; an
        owned one a rule needs is loaded whoever is asking.
        """

        loads: dict[tuple[str, str], RelationshipLoad] = {}
        visited: set[tuple[str, tuple[str, ...], bool]] = set()
        # Every (entity, collection) a rule on the way down passes through.
        # A path is rooted where its rule is declared but may reach several
        # levels, so the edges gather across the whole walk rather than per
        # entity -- `count(invoices.lines)` on a customer needs the lines of
        # rows that are loaded only for it.
        required = set(_criteria_collection_edges(self.model, entity_name, criteria))
        # The references the root's criteria walk: the declared rules and
        # its row policies for these operations alike.
        root_walks = _criteria_reference_walks(
            self.model,
            entity_name,
            (
                *criteria,
                *(
                    expression
                    for operation in operations
                    for expression in self.security.row_criteria(entity_name, operation)
                ),
            ),
        )

        def visit(
            current_name: str, policy_operations: tuple[str, ...], shown: bool
        ) -> None:
            visit_key = current_name, policy_operations, shown
            if visit_key in visited:
                return
            visited.add(visit_key)
            current = self.model.entity(current_name)
            required.update(
                _policy_collection_edges(
                    self.model,
                    self.security,
                    current_name,
                    policy_operations,
                )
            )
            if shown:
                # A shown record's virtual calculated fields are worked out
                # from the rows in hand, however far down they count.
                required.update(_virtual_collection_edges(self.model, current))
            for field_name, field in current.fields.items():
                if field.metadata["type"] != "collection" or not field.target_entity:
                    continue
                target = self.model.entity(field.target_entity)
                needed = (current_name, field_name) in required
                if collection_is_owned(field):
                    visible = (
                        shown
                        and self.security.can_read_field(
                            current_name,
                            field_name,
                            context,
                        )
                        and self.security.can_access_entity(target, "read", context)
                    )
                    if not visible and not needed:
                        continue
                    loads[(current_name, field_name)] = RelationshipLoad(
                        source_entity=current_name,
                        field=field_name,
                        target_entity=target.name,
                        order_by=field.metadata.get("order_by"),
                        inverse=field.metadata.get("inverse"),
                        key=_primary_key(current),
                    )
                    visit(target.name, ("read",), visible)
                    continue
                # Associated rows are never part of a record: a rule that
                # counts them is answered by the repository, which the plan
                # names them to (`associated`) and nothing loads.

        # A rule declared further down can name an edge of an entity the
        # walk has already passed; walk again until nothing new is loaded.
        while True:
            before = set(loads)
            visited.clear()
            visit(entity_name, operations, True)
            if set(loads) == before:
                break
        entity_criteria = self._entity_read_criteria()
        entity_paths, entity_edges = self._entity_criteria_reach(entity_criteria)
        return RelationshipLoadPlan(
            loads=tuple(loads.values()),
            entity_criteria=entity_criteria,
            associated=self._associated_rows(required | entity_edges),
            calculated=self._calculated_fields(self.model.entity(entity_name)),
            criteria_paths=root_walks,
            entity_paths=entity_paths,
            criteria_parameters=self.security.policy_parameters(context),
            max_depth=self.relationship_max_depth,
            max_items=self.relationship_max_items,
        )

    def _project(
        self,
        entity: NormalizedEntity,
        source: Mapping[str, Any],
        context: RequestContext,
        *,
        depth: int = 0,
        path_values: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        values = deepcopy(dict(source))
        withheld: set[str] = set()
        # The queryable calculated fields first, worked out on a copy of
        # the row with its references followed -- a page hands its batch
        # in, a single record walks alone. Whatever is left is a value over
        # the record in hand, and may read these.
        if path_values is None:
            path_values = self._calculated_values(entity, [values], context)[0]
        for field_name, value in path_values.items():
            values[field_name] = value
            if value is PROTECTED:
                # Named here so the sentinel itself is what the record
                # carries: everything downstream tests it by identity, and
                # a copied value would pass as data.
                withheld.add(field_name)
        for field_name, field in entity.fields.items():
            computed = field.metadata.get("computed")
            if computed and computed.get("materialization") == "virtual":
                if field_name in path_values:
                    continue
                try:
                    values[field_name] = evaluate_expression(
                        computed["expression"], values
                    )
                except EVALUATION_ERRORS:
                    # A value this record's stored fields defeat -- a zero
                    # divisor in a row TIDE did not write -- projects as
                    # empty, the same answer the editor's preview gives.
                    values[field_name] = None
        result: dict[str, Any] = {}
        for field_name, field in entity.fields.items():
            if collection_is_associated(field):
                # Not part of the record (D4): absent, not empty -- an empty
                # list would claim there are no rows. The calculated fields
                # above have already read it, if a rule needed it loaded.
                continue
            if field_name in withheld or not self.security.can_read_field(
                entity.name, field_name, context
            ):
                result[field_name] = PROTECTED
                continue
            value = values.get(field_name)
            if field.metadata["type"] == "collection" and field.target_entity:
                target = self.model.entity(field.target_entity)
                if not self.security.can_access_entity(target, "read", context):
                    result[field_name] = PROTECTED
                    continue
                items = value or []
                if not isinstance(items, (list, tuple)):
                    raise ValueError(
                        f"relationship {entity.name}.{field_name!s} is not a collection"
                    )
                if not all(isinstance(item, Mapping) for item in items):
                    raise ValueError(
                        f"relationship {entity.name}.{field_name!s} contains an invalid record"
                    )
                visible_items = [
                    item
                    for item in items
                    if self.security.row_allowed(
                        target.name,
                        "read",
                        self._policy_values(target.name, item, "read", context),
                        context,
                    )
                ]
                relationship = f"{entity.name}.{field_name}"
                if visible_items and depth >= self.relationship_max_depth:
                    raise RelationshipExpansionLimit(relationship, "depth")
                if len(visible_items) > self.relationship_max_items:
                    raise RelationshipExpansionLimit(relationship, "item")
                result[field_name] = [
                    self._project(target, item, context, depth=depth + 1)
                    for item in visible_items
                ]
            else:
                result[field_name] = deepcopy(value)
        return result

    def _policy_values(
        self,
        entity_name: str,
        source: Mapping[str, Any],
        operation: str,
        context: RequestContext,
        *,
        cache: PolicyRowCache | None = None,
    ) -> dict[str, Any]:
        entity = self.model.entity(entity_name)
        paths = {
            path
            for criteria in self.security.row_criteria(entity_name, operation)
            for path in expression_paths(criteria)
            if path and path[0] in entity.fields
        }
        if not paths:
            # Nothing to graft means nothing gets mutated: evaluation only
            # reads, so the page-sized deepcopy would buy nothing. Most
            # entities declare no row policy at all.
            return dict(source)
        values = deepcopy(dict(source))
        relationship_cache = cache if cache is not None else {}
        for path in paths:
            self._expand_policy_path(
                entity,
                values,
                path,
                relationship_cache,
                context,
                frozenset({entity_name}),
            )
        return values

    def _expand_policy_path(
        self,
        entity: NormalizedEntity,
        values: dict[str, Any],
        path: tuple[str, ...],
        cache: PolicyRowCache,
        context: RequestContext,
        stack: frozenset[str],
    ) -> None:
        """Lay the row ``path`` walks to on ``values``, as the statement read it.

        The statement holds a row a walk reaches to its own entity's read
        criteria, unless that entity's criteria are already being answered
        -- ``stack`` -- when it reads the row as stored: a rule that reaches
        a row of the kind it is judging does not judge it again. A row its
        criteria refuse, or one that is not there, reads as a row with
        nothing in it, as the statement's join reads it. This check must
        read every row the way the statement did, or it refuses a row the
        statement rightly returned.
        """

        field = entity.fields.get(path[0])
        if field is None or len(path) == 1 or field.target_entity is None:
            return
        value = values.get(field.name)
        if value is None:
            return
        target = self.model.entity(field.target_entity)
        remainder = path[1:]

        if field.metadata["type"] == "collection":
            if not isinstance(value, (list, tuple)):
                raise ValueError(
                    f"collection {entity.name}.{field.name} is not available for policy evaluation"
                )
            expanded: list[dict[str, Any]] = []
            for item in value:
                if not isinstance(item, Mapping):
                    raise ValueError(
                        f"collection {entity.name}.{field.name} contains an invalid policy value"
                    )
                related = deepcopy(dict(item))
                self._expand_policy_path(
                    target,
                    related,
                    remainder,
                    cache,
                    context,
                    stack,
                )
                expanded.append(related)
            values[field.name] = expanded
            return

        if field.metadata["type"] != "reference":
            return
        judged = target.name not in stack
        if isinstance(value, Mapping):
            related = deepcopy(dict(value))
            if judged and not self.security.row_allowed(
                target.name, "read", related, context
            ):
                related = {}
        else:
            key = (target.name, value, stack if judged else None)
            if key not in cache:
                cache[key] = self._walked_policy_row(
                    target.name, value, context, stack if judged else None
                )
            related = deepcopy(cache[key])
        if related:
            self._expand_policy_path(
                target,
                related,
                remainder,
                cache,
                context,
                stack | {target.name} if judged else stack,
            )
        values[field.name] = related

    def _walked_policy_row(
        self,
        entity_name: str,
        identity: Any,
        context: RequestContext,
        stack: frozenset[str] | None,
    ) -> dict[str, Any]:
        """The row a policy walk reaches: judged inside ``stack``, or as stored.

        ``None`` means the row's own kind is already being judged, and it
        is read as stored. Judged, its criteria start inside the ones
        being answered, as they did in the statement.
        """

        try:
            if stack is None:
                return self.repository.get(entity_name, identity)
            return self.repository.get(
                entity_name,
                identity,
                row_criteria=self.security.row_criteria(entity_name, "read"),
                criteria_parameters=self.security.policy_parameters(context),
                relationships=replace(
                    self._relationship_plan(
                        entity_name, context, operations=("read",)
                    ),
                    policy_stack=stack,
                ),
            )
        except (RowPolicyMismatch, NotFoundError):
            return {}


@dataclass(frozen=True, slots=True)
class DistinctValues:
    """A column's bounded distinct values, each beside its display name.

    The display is None for anything that is not a resolvable reference;
    ``truncated`` says the column held more than the answer carries.
    """

    values: tuple[tuple[Any, str | None], ...]
    truncated: bool


def _primary_key(entity: NormalizedEntity) -> str:
    return entity.primary_key.name


def _summary_scale(metadata: Mapping[str, Any]) -> int:
    """The scale an average carries: the field's own, or two places.

    Two is the fallback for integer fields -- a mean of integers is still a
    mean -- and for a decimal that declared no scale.
    """

    scale = metadata.get("scale")
    return scale if isinstance(scale, int) else 2


def _summary_average(total: Any, count: Any, *, scale: int) -> Decimal | None:
    """Exact sum over count, in the rounding the expression engine uses."""

    if not count or total is None:
        return None
    quantum = Decimal(1).scaleb(-scale)
    return (Decimal(total) / Decimal(count)).quantize(
        quantum, rounding=ROUND_HALF_EVEN
    )


def _audit_changes(
    model: ApplicationModel,
    entity: NormalizedEntity,
    operation: RecordAuditOperation,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> tuple[AuditFieldChange, ...]:
    changes: list[AuditFieldChange] = []
    for field_name, field in entity.fields.items():
        capture = str(field.metadata.get("audit", "changes"))
        if capture == "none" or collection_is_associated(field):
            # Rows that point at a record are not part of it: they are
            # audited as records of their own entity.
            continue
        before_present = (
            operation is not RecordAuditOperation.CREATE and field_name in before
        )
        after_present = (
            operation is not RecordAuditOperation.DELETE and field_name in after
        )
        before_value = before.get(field_name)
        after_value = after.get(field_name)
        if (
            before_present == after_present
            and before_value == after_value
        ):
            continue

        value_mode = AuditValueMode.FIELD_ONLY
        if capture == "values":
            if _field_has_restricted_read(model, entity.name, field_name):
                value_mode = AuditValueMode.REDACTED
            elif field.metadata["type"] != "collection" and _audit_values_fit(
                before_value if before_present else None,
                after_value if after_present else None,
            ):
                value_mode = AuditValueMode.RECORDED
        changes.append(
            AuditFieldChange(
                field=field_name,
                before_present=before_present,
                after_present=after_present,
                value_mode=value_mode,
                before=(deepcopy(before_value) if value_mode is AuditValueMode.RECORDED else None),
                after=(deepcopy(after_value) if value_mode is AuditValueMode.RECORDED else None),
            )
        )
    return tuple(changes)


def _audit_values_fit(before: Any, after: Any) -> bool:
    try:
        return all(
            len(serialize_action_value(value).encode("utf-8"))
            <= _MAX_AUDIT_VALUE_BYTES
            for value in (before, after)
        )
    except (TypeError, ValueError):
        return False


def _field_has_restricted_read(
    model: ApplicationModel,
    entity_name: str,
    field_name: str,
    visited: frozenset[tuple[str, str]] = frozenset(),
) -> bool:
    key = entity_name, field_name
    if key in visited:
        return False
    if any(
        policy["entity"] == entity_name
        and policy["field"] == field_name
        and policy.get("read") is not None
        for policy in model.field_policies
    ):
        return True
    field = model.entity(entity_name).field(field_name)
    if not field.metadata.get("computed"):
        return False
    visited = visited | {key}
    for dependency in field.dependencies:
        current = model.entity(entity_name)
        for part in dependency.split("."):
            if _field_has_restricted_read(model, current.name, part, visited):
                return True
            dependency_field = current.field(part)
            if dependency_field.target_entity is None:
                break
            current = model.entity(dependency_field.target_entity)
    return False


def _delete_references(model: ApplicationModel) -> tuple[DeleteReference, ...]:
    return tuple(
        DeleteReference(
            source_entity=entity.name,
            source_field=field.name,
            source_primary_key=_primary_key(entity),
            target_entity=field.target_entity,
            on_delete=str(field.metadata.get("on_delete") or "restrict"),
        )
        for entity in model.entities.values()
        for field in entity.fields.values()
        if field.metadata["type"] == "reference" and field.target_entity is not None
    )


def _soft_delete_markers(model: ApplicationModel) -> dict[str, SoftDeleteMarker]:
    """Each soft-deleting entity's marker, as the repository needs it."""

    markers: dict[str, SoftDeleteMarker] = {}
    for entity in model.entities.values():
        marker = soft_delete_marker(entity)
        if marker is not None:
            markers[entity.name] = marker
    return markers


def _delete_collections(model: ApplicationModel) -> tuple[DeleteCollection, ...]:
    return tuple(
        DeleteCollection(
            parent_entity=entity.name,
            parent_field=field.name,
            child_entity=field.target_entity,
            child_primary_key=_primary_key(model.entity(field.target_entity)),
            inverse=field.metadata.get("inverse"),
        )
        for entity in model.entities.values()
        for field in entity.fields.values()
        if field.metadata["type"] == "collection" and field.target_entity is not None
    )


def _virtual_collection_edges(
    model: ApplicationModel, entity: NormalizedEntity
) -> set[tuple[str, str]]:
    """Every owned (entity, collection) this entity's virtual calculated
    fields pass through, however many levels down.

    An associated collection is not among them: a field counting one is
    answered by the repository (``Repository.calculate``), and no rows of
    it are read to show the field.
    """

    return {
        (source, name)
        for source, name in _criteria_collection_edges(
            model,
            entity.name,
            [
                dependency
                for field in entity.fields.values()
                if (field.metadata.get("computed") or {}).get("materialization")
                == "virtual"
                for dependency in field.dependencies
            ],
        )
        if collection_is_owned(model.entity(source).fields[name])
    }


def _policy_collection_edges(
    model: ApplicationModel,
    security: SecurityEngine,
    entity_name: str,
    operations: tuple[str, ...],
) -> set[tuple[str, str]]:
    edges: set[tuple[str, str]] = set()
    for operation in operations:
        edges |= _criteria_collection_edges(
            model, entity_name, security.row_criteria(entity_name, operation)
        )
    return edges


def _criteria_collection_edges(
    model: ApplicationModel,
    entity_name: str,
    criteria: Sequence[str],
) -> set[tuple[str, str]]:
    """Every (entity, collection field) these expressions pass through."""

    edges: set[tuple[str, str]] = set()
    for expression in criteria:
        for path in expression_paths(expression):
            current = model.entity(entity_name)
            for part in path:
                field = current.fields.get(part)
                if field is None:
                    break
                if field.metadata["type"] == "collection":
                    edges.add((current.name, field.name))
                if field.target_entity is None:
                    break
                current = model.entity(field.target_entity)
    return edges


def _criteria_reference_walks(
    model: ApplicationModel,
    entity_name: str,
    criteria: Sequence[str],
) -> tuple[tuple[tuple[str, str], ...], ...]:
    """The relationship hops each expression makes past a reference.

    Only a walk that goes *through* a reference is worth naming: a
    collection is already loaded as rows, and a reference that is merely
    compared is read as the identity it stores.
    """

    walks: set[tuple[tuple[str, str], ...]] = set()
    for expression in criteria:
        for path in expression_paths(expression):
            current = model.entity(entity_name)
            hops: list[tuple[str, str]] = []
            through_reference = False
            for part in path[:-1]:
                field = current.fields.get(part)
                if field is None or field.target_entity is None:
                    break
                hops.append((field.name, field.target_entity))
                through_reference = (
                    through_reference or field.metadata["type"] == "reference"
                )
                current = model.entity(field.target_entity)
            if through_reference:
                walks.add(tuple(hops))
    return tuple(sorted(walks))


def _field_duplicates(field: NormalizedField) -> bool:
    """Whether a duplicate draft carries this field of the original.

    The line each exclusion draws: a person could not have typed it on a
    new record. Identity and system/action-written values are allocated,
    computed values are derived, and a file's bytes belong to the record
    that received them. A collection travels only when this record owns
    row creation -- the same `cascade` that lets a create carry rows.
    """

    metadata = field.metadata
    if metadata.get("primary_key") or metadata.get("readonly"):
        return False
    if metadata.get("write", "normal") != "normal":
        return False
    if metadata.get("computed"):
        return False
    kind = str(metadata["type"])
    if kind == "file":
        return False
    if kind == "collection":
        return "create" in tuple(metadata.get("cascade") or ())
    return True


def _version_field(entity: NormalizedEntity) -> str | None:
    field = entity.version_field
    return None if field is None else field.name


def _coerce_scalar(field_type: str, value: Any) -> tuple[Any, bool]:
    if field_type == "decimal":
        decimal_value = _as_decimal(value)
        return (decimal_value, True) if decimal_value is not None else (value, False)
    if field_type == "integer":
        return value, isinstance(value, int) and not isinstance(value, bool)
    if field_type in {"string", "choice"}:
        return value, isinstance(value, str)
    if field_type == "boolean":
        return value, isinstance(value, bool)
    if field_type == "date":
        return value, isinstance(value, date) and not isinstance(value, datetime)
    if field_type == "datetime":
        return value, isinstance(value, datetime)
    if field_type == "time":
        return value, isinstance(value, time)
    if field_type == "duration":
        return value, isinstance(value, timedelta)
    if field_type == "uuid":
        return value, isinstance(value, UUID)
    if field_type == "file":
        # The stored value is an attachment's key, not its contents: 36
        # characters of `uuid4`. Whether that key is one this record may
        # claim is the attachment service's question, not this one's.
        return value, isinstance(value, str) and len(value) == 36
    return value, True


def _rule_expressions(entity: NormalizedEntity) -> list[Any]:
    """Every condition checked on a record of ``entity`` in hand."""

    return [
        *(
            rule.get(part)
            for rule in entity.metadata.get("validations", ())
            for part in ("when", "assert")
        ),
        *(field.metadata.get("immutable_when") for field in entity.fields.values()),
        *(rule.get("when") for rule in entity.metadata.get("appearance") or ()),
        *(
            action.get(part)
            for action in entity.actions.values()
            for part in ("visible_when", "enabled_when")
        ),
        # What each lookup filter reads of the record: the save asks the
        # filter again of a choice whose record changed under it.
        *(
            path
            for field in entity.fields.values()
            for path in field.metadata.get("lookup_this") or ()
        ),
    ]


def _value_is_captioned(value: Any, metadata: Mapping[str, Any]) -> bool:
    """True when a field declares no value map, or the code is in it."""

    captions = declared_values(metadata)
    return not captions or any(
        code == value and type(code) is type(value) for code, _ in captions
    )


def _decimal_shape_issues(
    field_name: str,
    value: Decimal,
    metadata: Mapping[str, Any],
) -> list[ValidationIssue]:
    digits, exponent = value.as_tuple().digits, value.as_tuple().exponent
    if not isinstance(exponent, int):
        return [
            ValidationIssue(
                "decimal",
                f"{field_name} must be a finite decimal value",
                (field_name,),
            )
        ]
    issues: list[ValidationIssue] = []
    fractional_digits = max(-exponent, 0)
    scale = metadata.get("scale")
    if scale is not None and fractional_digits > int(scale):
        issues.append(
            ValidationIssue(
                "scale",
                f"{field_name} allows at most {scale} decimal places",
                (field_name,),
            )
        )
    precision = metadata.get("precision")
    if precision is not None:
        integer_digits = 0 if value.is_zero() else max(len(digits) + exponent, 0)
        allowed_integer_digits = int(precision) - int(scale or 0)
        if integer_digits > allowed_integer_digits:
            issues.append(
                ValidationIssue(
                    "precision",
                    f"{field_name} allows at most {allowed_integer_digits} "
                    "integer digits",
                    (field_name,),
                )
            )
    return issues


def _normalize_filter(
    model: ApplicationModel,
    entity: NormalizedEntity,
    condition: FilterCondition,
) -> FilterCondition:
    field = entity.fields[condition.field]
    operator = condition.operator
    if operator not in FILTER_OPERATORS:
        raise ValueError(f"unsupported filter operator {operator!r}")
    field_type = field.metadata["type"]
    if operator == "in":
        values = condition.value
        if not isinstance(values, (list, tuple)) or len(values) == 0:
            raise ValueError(
                "in filters require a non-empty list of values"
            )
        element_type = field_type
        if field_type == "reference" and field.target_entity:
            target = model.entity(field.target_entity)
            element_type = target.field(_primary_key(target)).metadata["type"]
        coerced: list[Any] = []
        for element in values:
            if element is None:
                # The blank entry: unset counts as chosen.
                coerced.append(None)
                continue
            value, valid = _coerce_scalar(element_type, element)
            if not valid:
                raise ValueError(
                    f"filter value for {condition.field!r} must be a "
                    f"{element_type} value"
                )
            coerced.append(value)
        return FilterCondition(condition.field, "in", tuple(coerced))
    if operator in {"contains", "icontains"}:
        if field_type not in {"string", "choice"} or not isinstance(
            condition.value, str
        ):
            raise ValueError(
                f"{operator} filters require a string field and value"
            )
        return condition
    if condition.value is None:
        if operator not in {"eq", "ne"}:
            raise ValueError("null supports only eq and ne filters")
        return condition
    if field_type == "reference" and field.target_entity:
        target = model.entity(field.target_entity)
        field_type = target.field(_primary_key(target)).metadata["type"]
    coerced, valid = _coerce_scalar(field_type, condition.value)
    if not valid:
        raise ValueError(
            f"filter value for {condition.field!r} must be a {field_type} value"
        )
    if field_type == "boolean" and operator not in {"eq", "ne"}:
        raise ValueError("boolean fields support only eq and ne filters")
    return FilterCondition(condition.field, operator, coerced)


def _as_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        candidate = value
    elif isinstance(value, int):
        candidate = Decimal(value)
    elif isinstance(value, float):
        candidate = Decimal(str(value))
    elif isinstance(value, str):
        try:
            candidate = Decimal(value.strip())
        except InvalidOperation:
            return None
    else:
        return None
    return candidate if candidate.is_finite() else None
