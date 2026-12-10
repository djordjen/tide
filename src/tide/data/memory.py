"""Transactional-enough in-memory persistence for headless contract tests."""

from __future__ import annotations

from contextlib import contextmanager
from copy import copy, deepcopy
from dataclasses import dataclass
from threading import RLock, get_ident
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from tide.calculated import AssociatedRows, calculate
from tide.compiler.expressions import evaluate_expression
from tide.data.repository import (
    DeleteCollection,
    DeleteReference,
    DeletedRecord,
    DuplicateIdentityError,
    FilterCondition,
    NO_PARAMETERS,
    NO_SOFT_DELETES,
    OnDeleted,
    OnWritten,
    QuerySpec,
    RelationshipLoadPlan,
    RowPolicyMismatch,
    SoftDeleteMarker,
    SortField,
    SummaryRequest,
    UnitOfWorkBypassed,
    UnitOfWorkClosed,
    UnitOfWorkFailed,
    matches_filter,
    scoped,
    query_sort_key,
)
from tide.runtime.errors import (
    ConcurrencyError,
    DeleteRestricted,
    NotFoundError,
    RelationshipExpansionLimit,
)


@dataclass
class _Scope:
    """One in-memory unit of work: what to put back, and whether to.

    The undo is a snapshot rather than a log because that is what `write` and
    `delete` already did by hand for their single-call case, and a dictionary
    of records is small enough that copying it is cheaper than replaying an
    inverse of every mutation. Identity allocation is deliberately outside it:
    a database sequence does not give numbers back on rollback either, and a
    reused identity is worse than a gap.
    """

    snapshot: dict[str, dict[Any, dict[str, Any]]]
    doomed: bool = False
    closed: bool = False


class InMemoryRepository:
    def __init__(self) -> None:
        self._records: dict[str, dict[Any, dict[str, Any]]] = {}
        self._next_identity: dict[str, int] = {}
        self._sequences: dict[str, int] = {}
        self._lock = RLock()
        self._scope: _Scope | None = None
        self._open_on_thread: int | None = None

    @contextmanager
    def transaction(self) -> Iterator[InMemoryRepository]:
        """Open a scope whose writes land together or not at all."""

        if self._scope is not None:
            # Joining rather than nesting: an operation built from two smaller
            # ones is still one commit, and only the outermost scope decides.
            with self._joined():
                yield self
            return
        with self._lock:
            scope = _Scope(snapshot=deepcopy(self._records))
            self._open_on_thread = get_ident()
            unit = copy(self)
            unit._scope = scope
            try:
                yield unit
            except BaseException:
                self._records = scope.snapshot
                raise
            else:
                if scope.doomed:
                    self._records = scope.snapshot
                    raise UnitOfWorkFailed(
                        "a failed write left this unit of work unable to commit"
                    )
            finally:
                scope.closed = True
                self._open_on_thread = None

    @contextmanager
    def _joined(self) -> Iterator[None]:
        """Run inside the scope already open, without deciding its outcome."""

        try:
            yield
        except BaseException:
            self._doom()
            raise

    def _active_scope(self) -> _Scope | None:
        scope = self._scope
        if scope is None:
            if self._open_on_thread == get_ident():
                raise UnitOfWorkBypassed(
                    "this repository has an open unit of work; call the "
                    "repository that scope yielded"
                )
            return None
        if scope.closed:
            raise UnitOfWorkClosed(
                "this unit of work belongs to a scope that has already ended"
            )
        return scope

    def _doom(self) -> None:
        scope = self._scope
        if scope is not None:
            scope.doomed = True

    def check_readiness(self) -> None:
        """The process-local store is ready when its synchronization primitive works."""
        with self._lock:
            return

    @scoped(writes=True)
    def seed(self, entity: str, records: Iterable[dict[str, Any]], *, primary_key: str = "id") -> None:
        with self._lock:
            bucket = self._records.setdefault(entity, {})
            for source in records:
                record = deepcopy(source)
                identity = record[primary_key]
                bucket[identity] = record
                if isinstance(identity, int):
                    self._next_identity[entity] = max(
                        self._next_identity.get(entity, 1), identity + 1
                    )

    @scoped(writes=False)
    def all(self, entity: str) -> list[dict[str, Any]]:
        with self._lock:
            return [deepcopy(record) for record in self._records.get(entity, {}).values()]

    @scoped(writes=False)
    def query(
        self,
        entity: str,
        query: QuerySpec,
        *,
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
    ) -> list[dict[str, Any]]:
        if query.cursor is not None:
            raise ValueError("opaque cursors must be resolved by RecordsService")
        if query.limit < 1 or query.limit > 501:
            raise ValueError("repository query limit must be between 1 and 501")
        if query.after is not None and not query.sort:
            raise ValueError("query cursor boundary requires an effective sort")
        if query.after is not None and len(query.after) != len(query.sort):
            raise ValueError("query cursor boundary does not match the effective sort")
        records = self._visible_rows(
            entity,
            query.filters,
            row_criteria=row_criteria,
            criteria_parameters=criteria_parameters,
            relationships=relationships,
        )
        if query.after is not None:
            records = [
                record
                for record in records
                if _record_is_after(record, query.sort, query.after)
            ]
        for sort in reversed(query.sort):
            records.sort(
                key=lambda record: query_sort_key(record.get(sort.field)),
                reverse=sort.descending,
            )
        return records[: query.limit]

    def _visible_rows(
        self,
        entity: str,
        filters: tuple[FilterCondition, ...],
        *,
        row_criteria: tuple[str, ...],
        criteria_parameters: Mapping[str, Any],
        relationships: RelationshipLoadPlan | None,
    ) -> list[dict[str, Any]]:
        """The rows a query and its summaries share, selected in one place."""

        records = self.all(entity)
        if relationships is not None:
            with self._lock:
                records = [
                    _apply_relationship_plan(
                        entity,
                        record,
                        relationships,
                        depth=0,
                        admits=self._owned_admitter(relationships),
                    )
                    for record in records
                ]
        if relationships is not None and relationships.calculated:
            # Calculated fields are worked out onto each row before any
            # criterion, filter, sort or boundary reads them, so every
            # later step sees a plain value. The walks are followed on a
            # copy: the row that is returned keeps its references as
            # identities.
            for record in records:
                subject = dict(record)
                self._lay_associated(
                    subject,
                    {
                        collection
                        for field in relationships.calculated
                        for collection in field.collections
                    },
                    relationships,
                    stack=frozenset({entity}),
                )
                for field in relationships.calculated:
                    for walk in field.walks:
                        self._follow(
                            subject, walk, relationships, stack=frozenset({entity})
                        )
                for field in relationships.calculated:
                    record[field.name] = calculate(field, subject)
        if row_criteria:
            # The criteria read the row with its references followed and
            # its associated rows laid on; the row that is returned keeps
            # its references as identities and holds no associated rows.
            records = [
                record
                for record in records
                if self._meets(
                    entity, record, row_criteria, criteria_parameters, relationships
                )
            ]
        for condition in filters:
            records = [
                record for record in records if matches_filter(record, condition)
            ]
        return records

    def _meets(
        self,
        entity: str,
        record: Mapping[str, Any],
        row_criteria: tuple[str, ...],
        criteria_parameters: Mapping[str, Any],
        plan: RelationshipLoadPlan | None,
    ) -> bool:
        subject = (
            self._criteria_subject(entity, record, plan)
            if plan is not None
            else record
        )
        return all(
            bool(evaluate_expression(criteria, subject, parameters=criteria_parameters))
            for criteria in row_criteria
        )

    def _criteria_subject(
        self,
        entity: str,
        record: Mapping[str, Any],
        plan: RelationshipLoadPlan,
    ) -> Mapping[str, Any]:
        """A copy of ``record`` as the plan's criteria read it.

        A stored row holds a reference as an identity, and an expression
        that walks ``customer.name`` needs the customer. Each walk the
        criteria make is followed hop by hop -- through a loaded collection
        into every item -- and a target its read criteria refuse, or one
        that is not there, reads as a row with nothing in it, which is what
        the SQL adapter's join answers: the reference still holds its key,
        and every field read through it is missing. The plan's
        ``policy_stack`` says whose criteria the caller is already
        answering. An associated collection the criteria count is laid
        on the copy, on the row itself and on any row a walk reaches, the
        way the SQL adapter's subquery counts it.
        """

        return self._subject(
            entity, record, plan, plan.criteria_paths, plan.policy_stack | {entity}
        )

    def _subject(
        self,
        entity: str,
        record: Mapping[str, Any],
        plan: RelationshipLoadPlan,
        walks: tuple[tuple[tuple[str, str], ...], ...],
        stack: frozenset[str],
    ) -> Mapping[str, Any]:
        edges = [edge for edge in plan.associated if edge.source == entity]
        if not edges and not walks:
            return record
        subject = deepcopy(dict(record))
        self._lay_associated(subject, edges, plan, stack=stack)
        for hops in walks:
            self._follow(subject, hops, plan, stack=stack, joined=True)
        return subject

    def _admits(
        self,
        entity: str,
        row: Mapping[str, Any],
        plan: RelationshipLoadPlan,
        stack: frozenset[str],
    ) -> bool:
        """Whether a row the criteria reach meets its own entity's criteria.

        A row a walk reaches, a counted row and an owned row are held to
        their entity's read criteria, worked out over the row the way any
        criteria are -- its own walks followed, its own associated rows
        laid. ``stack`` holds the entities whose criteria are already being
        answered: one of those is not asked again, which is where the SQL
        translator stops too, so a rule cannot recurse into itself.
        """

        if entity in stack:
            return True
        criteria = plan.criteria_for_entity(entity)
        if not criteria:
            return True
        subject = self._subject(
            entity, row, plan, plan.paths_for_entity(entity), stack | {entity}
        )
        return all(
            bool(
                evaluate_expression(
                    expression, subject, parameters=plan.criteria_parameters
                )
            )
            for expression in criteria
        )

    def _owned_admitter(
        self, plan: RelationshipLoadPlan
    ) -> Callable[[str, Mapping[str, Any]], bool]:
        """How an owned row loaded with its record is held to its criteria.

        As the SQL adapter's child query holds it: the row's own entity
        starts the stack.
        """

        return lambda entity, row: self._admits(entity, row, plan, frozenset())

    def _follow(
        self,
        current: dict[str, Any],
        hops: tuple[tuple[str, str], ...],
        plan: RelationshipLoadPlan,
        *,
        stack: frozenset[str],
        joined: bool = False,
    ) -> None:
        """Lay on ``current`` the rows ``hops`` reach.

        A row the walk cannot reach -- refused, or not there -- is
        ``None`` for a calculated field, which then has nothing to work
        out; criteria (``joined``) read it as SQL's join does, a row
        with nothing in it behind a reference that still holds its key.
        """

        if not hops:
            return
        (name, target), rest = hops[0], hops[1:]
        value = current.get(name)
        if value is None:
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, dict):
                    self._follow(item, rest, plan, stack=stack, joined=joined)
            return
        if not isinstance(value, dict):
            stored = self._records.get(target, {}).get(value)
            if stored is None or not self._admits(target, stored, plan, stack):
                current[name] = {} if joined else None
                return
            value = deepcopy(stored)
            self._lay_associated(
                value,
                [edge for edge in plan.associated if edge.source == target],
                plan,
                stack=stack,
            )
            current[name] = value
        self._follow(value, rest, plan, stack=stack, joined=joined)

    @scoped(writes=False)
    def distinct(
        self,
        entity: str,
        field: str,
        *,
        filters: tuple[FilterCondition, ...] = (),
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
        limit: int = 200,
    ) -> tuple[tuple[Any, ...], bool]:
        if limit < 1:
            raise ValueError("distinct limit must be at least 1")
        rows = self._visible_rows(
            entity,
            filters,
            row_criteria=row_criteria,
            criteria_parameters=criteria_parameters,
            relationships=relationships,
        )
        seen: set[Any] = set()
        for row in rows:
            seen.add(row.get(field))
        ordered = sorted(seen, key=query_sort_key)
        return tuple(ordered[:limit]), len(ordered) > limit

    @scoped(writes=False)
    def aggregate(
        self,
        entity: str,
        summaries: tuple[SummaryRequest, ...],
        *,
        filters: tuple[FilterCondition, ...] = (),
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
    ) -> dict[SummaryRequest, Any]:
        if not summaries:
            return {}
        rows = self._visible_rows(
            entity,
            filters,
            row_criteria=row_criteria,
            criteria_parameters=criteria_parameters,
            relationships=relationships,
        )
        result: dict[SummaryRequest, Any] = {}
        for request in summaries:
            # SQL semantics on purpose: aggregates answer for values, not
            # rows, and over no values everything but count is None.
            values = [
                row[request.field]
                for row in rows
                if row.get(request.field) is not None
            ]
            if request.function == "count":
                result[request] = len(values)
            elif request.function == "sum":
                result[request] = sum(values) if values else None
            elif request.function == "min":
                result[request] = min(values) if values else None
            elif request.function == "max":
                result[request] = max(values) if values else None
            else:
                raise ValueError(
                    f"unknown summary function {request.function!r}"
                )
        return result

    @scoped(writes=False)
    def get(
        self,
        entity: str,
        identity: Any,
        *,
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            record = self._records.get(entity, {}).get(identity)
            if record is None:
                raise NotFoundError(f"{entity} {identity!r} was not found")
            result = deepcopy(record)
            if relationships is not None:
                result = _apply_relationship_plan(
                    entity,
                    result,
                    relationships,
                    depth=0,
                    admits=self._owned_admitter(relationships),
                )
            if not self._meets(
                entity, result, row_criteria, criteria_parameters, relationships
            ):
                raise RowPolicyMismatch
            return result

    @scoped(writes=False)
    def get_many(
        self,
        entity: str,
        identities: Sequence[Any],
        *,
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
    ) -> dict[Any, dict[str, Any]]:
        """Return the stored scalars for ``identities`` the criteria admit.

        This repository holds no model, so a collection is recognised by its
        shape rather than by its declared type: children are stored inline as
        a list of mappings, and no scalar field type is ever a list.
        """

        with self._lock:
            stored = self._records.get(entity, {})
            found = {
                identity: {
                    name: deepcopy(value)
                    for name, value in stored[identity].items()
                    if not isinstance(value, (list, tuple))
                }
                for identity in dict.fromkeys(identities)
                if identity in stored
            }
            return {
                identity: values
                for identity, values in found.items()
                if self._meets(
                    entity, values, row_criteria, criteria_parameters, relationships
                )
            }

    @scoped(writes=False)
    def calculate(
        self,
        entity: str,
        identities: Sequence[Any],
        fields: tuple[str, ...],
        *,
        relationships: RelationshipLoadPlan,
    ) -> dict[Any, dict[str, Any]]:
        wanted = [
            field for field in relationships.calculated if field.name in fields
        ]
        result: dict[Any, dict[str, Any]] = {}
        with self._lock:
            stored = self._records.get(entity, {})
            for identity in dict.fromkeys(identities):
                row = stored.get(identity)
                if row is None:
                    continue
                subject = deepcopy(dict(row))
                self._lay_associated(
                    subject,
                    {collection for field in wanted for collection in field.collections},
                    relationships,
                    stack=frozenset({entity}),
                )
                result[identity] = {
                    field.name: calculate(field, subject) for field in wanted
                }
        return result

    def _lay_associated(
        self,
        subject: dict[str, Any],
        edges: Iterable[AssociatedRows],
        plan: RelationshipLoadPlan,
        *,
        stack: frozenset[str],
    ) -> None:
        """Lay the associated rows ``edges`` name onto ``subject``.

        They are the target's own rows that point back at this one -- what
        the SQL adapter's subquery counts -- held to the target's entity
        criteria (``_admits``) and never capped: only an answer leaves
        here.
        """

        for associated in edges:
            owner = subject.get(associated.key)
            subject[associated.field] = [
                deepcopy(dict(row))
                for row in self._records.get(associated.target, {}).values()
                if owner is not None
                and row.get(associated.inverse) == owner
                and self._admits(associated.target, row, plan, stack)
            ]

    @scoped(writes=False)
    def exists(self, entity: str, identity: Any) -> bool:
        with self._lock:
            return identity in self._records.get(entity, {})

    @scoped(writes=False)
    def unique_conflict(
        self,
        entity: str,
        field: str,
        value: Any,
        *,
        exclude_identity: Any,
        live: SoftDeleteMarker | None = None,
    ) -> bool:
        """Report whether another record already holds ``value``.

        A dictionary has no index to ask, so this still walks the entity -- but
        it walks the stored mappings rather than hydrating copies of them with
        their child collections, which is what made the old scan expensive.
        """

        with self._lock:
            return any(
                identity != exclude_identity
                and record.get(field) == value
                # A deleted row holds no claim on its value, matching the
                # indexes an owning application builds over the marker.
                and (live is None or live.is_live(record))
                for identity, record in self._records.get(entity, {}).items()
            )

    @scoped(writes=False)
    def peek_next_identity(self, entity: str) -> int:
        with self._lock:
            return self._next_identity.get(entity, 1)

    def next_sequence_value(self, name: str) -> int:
        """Claim the next value of a named sequence, once.

        The lock is what makes it a claim rather than a reading: two callers
        that overlap leave with different numbers, which is the whole point of
        allocating from a sequence instead of from what is currently stored.
        """

        with self._lock:
            value = self._sequences.get(name, 0) + 1
            self._sequences[name] = value
            return value

    def reserve_sequence_value(self, name: str, value: int) -> int:
        """Raise this sequence's floor to ``value``, never lower it.

        Adoption code runs more than once -- a re-import, a retried migration
        step -- and lowering a floor would reissue numbers already handed out,
        which is the defect this exists to prevent.
        """

        with self._lock:
            floor = max(self._sequences.get(name, 0), int(value))
            self._sequences[name] = floor
            return floor

    @scoped(writes=True)
    def write(
        self,
        entity: str,
        values: dict[str, Any],
        *,
        primary_key: str,
        version_field: str | None,
        expected_version: int | None,
        is_new: bool,
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        references: tuple[DeleteReference, ...] = (),
        collections: tuple[DeleteCollection, ...] = (),
        on_written: OnWritten | None = None,
        relationships: RelationshipLoadPlan | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            bucket = self._records.setdefault(entity, {})
            record = deepcopy(values)
            identity = record.get(primary_key)
            if is_new:
                if identity is None:
                    identity = self._next_identity.get(entity, 1)
                    self._next_identity[entity] = identity + 1
                    record[primary_key] = identity
                if identity in bucket:
                    raise DuplicateIdentityError(entity, identity)
                if version_field:
                    record[version_field] = 1
            else:
                current = bucket.get(identity)
                if current is None:
                    raise NotFoundError(f"{entity} {identity!r} was not found")
                if not self._satisfies(
                    entity, current, row_criteria, criteria_parameters, relationships
                ):
                    raise RowPolicyMismatch
                actual_version = current.get(version_field) if version_field else None
                if version_field and expected_version != actual_version:
                    raise ConcurrencyError(expected_version, actual_version)
                if version_field:
                    # A NULL token TIDE did not write heals to 1 on its first
                    # save, the same arithmetic the SQL adapter applies.
                    record[version_field] = int(actual_version or 0) + 1
            self._settle_collection_items(entity, record, identity, collections)
            previous = bucket.get(identity)
            bucket[identity] = deepcopy(record)
            if on_written is not None:
                # There is no transaction to enlist in, so undo by hand: the
                # record and whatever accompanies it still have to land
                # together or not at all.
                try:
                    on_written(None, record)
                except Exception:
                    if previous is None:
                        bucket.pop(identity, None)
                    else:
                        bucket[identity] = previous
                    raise
            return record

    @scoped(writes=True)
    def delete(
        self,
        entity: str,
        identity: Any,
        *,
        primary_key: str,
        version_field: str | None,
        expected_version: int | None,
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        references: tuple[DeleteReference, ...] = (),
        collections: tuple[DeleteCollection, ...] = (),
        on_deleted: OnDeleted | None = None,
        soft_delete: Mapping[str, SoftDeleteMarker] = NO_SOFT_DELETES,
        relationships: RelationshipLoadPlan | None = None,
    ) -> tuple[DeletedRecord, ...]:
        with self._lock:
            current = next(
                (
                    record
                    for record in self._entity_records(entity, collections)
                    if record.get(primary_key) == identity
                ),
                None,
            )
            if current is None:
                raise NotFoundError(f"{entity} {identity!r} was not found")
            if not self._satisfies(
                entity, current, row_criteria, criteria_parameters, relationships
            ):
                raise RowPolicyMismatch
            actual_version = current.get(version_field) if version_field else None
            if version_field and expected_version != actual_version:
                raise ConcurrencyError(expected_version, actual_version)

            removed = self._removed_records(
                entity, identity, current, collections, soft_delete
            )
            snapshot = deepcopy(self._records)
            try:
                self._delete_entity(
                    entity,
                    identity,
                    primary_key=primary_key,
                    references=references,
                    collections=collections,
                    visited=set(),
                    soft_delete=soft_delete,
                )
                if entity in soft_delete and version_field:
                    # A soft delete is a save: the token moves with it.
                    current[version_field] = (actual_version or 0) + 1
                if on_deleted is not None:
                    on_deleted(None, removed)
            except Exception:
                self._records = snapshot
                raise
            return removed

    def _satisfies(
        self,
        entity: str,
        current: dict[str, Any],
        row_criteria: tuple[str, ...],
        criteria_parameters: Mapping[str, Any],
        relationships: RelationshipLoadPlan | None,
    ) -> bool:
        """Whether the stored row a write or delete targets meets its criteria.

        A criterion may count rows the stored row does not hold -- an
        associated collection lives in its own entity here -- or walk a
        reference; the plan says which, the same way a read is told.
        """

        subject: dict[str, Any] = current
        if relationships is not None:
            subject = _apply_relationship_plan(
                entity,
                current,
                relationships,
                depth=0,
                admits=self._owned_admitter(relationships),
            )
        return self._meets(
            entity, subject, row_criteria, criteria_parameters, relationships
        )

    def _delete_entity(
        self,
        entity: str,
        identity: Any,
        *,
        primary_key: str,
        references: tuple[DeleteReference, ...],
        collections: tuple[DeleteCollection, ...],
        visited: set[tuple[str, Any]],
        soft_delete: Mapping[str, SoftDeleteMarker] = NO_SOFT_DELETES,
    ) -> None:
        key = entity, identity
        if key in visited:
            return
        visited.add(key)
        for reference in references:
            if reference.target_entity != entity:
                continue
            source_marker = soft_delete.get(reference.source_entity)
            related = [
                record
                for record in self._entity_records(
                    reference.source_entity,
                    collections,
                )
                if record.get(reference.source_field) == identity
                # A referencer that is itself deleted neither restricts
                # nor cascades: it is already gone.
                and (source_marker is None or source_marker.is_live(record))
            ]
            if not related:
                continue
            relationship = f"{reference.source_entity}.{reference.source_field}"
            if reference.on_delete == "restrict":
                raise DeleteRestricted(entity, identity, relationship)
            if reference.on_delete == "set_null":
                for record in related:
                    record[reference.source_field] = None
                continue
            for record in related:
                self._delete_entity(
                    reference.source_entity,
                    record[reference.source_primary_key],
                    primary_key=reference.source_primary_key,
                    references=references,
                    collections=collections,
                    visited=visited,
                    soft_delete=soft_delete,
                )
        marker = soft_delete.get(entity)
        if marker is None:
            self._remove_entity(entity, identity, collections)
            return
        for record in self._entity_records(entity, collections):
            if record.get(primary_key) == identity:
                record[marker.field] = marker.deleted_value()

    def _entity_records(
        self,
        entity: str,
        collections: tuple[DeleteCollection, ...],
        visiting: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        if entity in visiting:
            return list(self._records.get(entity, {}).values())
        records = list(self._records.get(entity, {}).values())
        for collection in collections:
            if collection.child_entity != entity:
                continue
            for parent in self._entity_records(
                collection.parent_entity,
                collections,
                visiting | {entity},
            ):
                children = parent.get(collection.parent_field) or []
                if isinstance(children, list):
                    records.extend(
                        child for child in children if isinstance(child, dict)
                    )
        return records

    def _removed_records(
        self,
        entity: str,
        identity: Any,
        record: Mapping[str, Any],
        collections: tuple[DeleteCollection, ...],
        soft_delete: Mapping[str, SoftDeleteMarker] = NO_SOFT_DELETES,
    ) -> tuple[DeletedRecord, ...]:
        """Report a record and every embedded child that dies with it.

        Children live inside the parent here, so removing the parent destroys
        them without the reference cascade ever running. They still have to be
        reported, or the same delete would leave a different trail than it does
        against a relational schema.
        """

        removed: list[DeletedRecord] = []
        for collection in collections:
            if collection.parent_entity != entity:
                continue
            children = record.get(collection.parent_field)
            if not isinstance(children, list):
                continue
            child_marker = soft_delete.get(collection.child_entity)
            for child in children:
                if not isinstance(child, Mapping):
                    continue
                if child_marker is not None and not child_marker.is_live(child):
                    # Deleted before this delete began: not this delete's.
                    continue
                removed.extend(
                    self._removed_records(
                        collection.child_entity,
                        child.get(collection.child_primary_key),
                        child,
                        collections,
                        soft_delete,
                    )
                )
        removed.append(
            DeletedRecord(
                entity=entity,
                identity=identity,
                values=deepcopy(dict(record)),
            )
        )
        return tuple(removed)

    def _settle_collection_items(
        self,
        entity: str,
        record: dict[str, Any],
        identity: Any,
        collections: tuple[DeleteCollection, ...],
    ) -> None:
        """Give every embedded collection item its own durable key, and its owner.

        Children live inside the parent record here, so nothing else would ever
        allocate one. Without a key a commit cannot distinguish an edited row
        from a replacement, and the relational adapter -- where children are
        real rows -- would model the same data differently. Each child names
        the record it is saved in, whatever the caller's copy said, as the
        relational adapter's write sets the child's column.
        """

        for collection in collections:
            if collection.parent_entity != entity:
                continue
            children = record.get(collection.parent_field)
            if not isinstance(children, list):
                continue
            key = collection.child_primary_key
            for child in children:
                if not isinstance(child, dict):
                    continue
                if collection.inverse is not None:
                    child[collection.inverse] = identity
                if child.get(key) is not None:
                    continue
                child_identity = self._next_identity.get(collection.child_entity, 1)
                self._next_identity[collection.child_entity] = child_identity + 1
                child[key] = child_identity

    def _remove_entity(
        self,
        entity: str,
        identity: Any,
        collections: tuple[DeleteCollection, ...],
    ) -> None:
        self._records.get(entity, {}).pop(identity, None)
        for collection in collections:
            if collection.child_entity != entity:
                continue
            for parent in self._entity_records(collection.parent_entity, collections):
                children = parent.get(collection.parent_field)
                if not isinstance(children, list):
                    continue
                parent[collection.parent_field] = [
                    child
                    for child in children
                    if not (
                        isinstance(child, dict)
                        and child.get(collection.child_primary_key) == identity
                    )
                ]


def _record_is_after(
    record: dict[str, Any],
    sort_fields: tuple[SortField, ...],
    boundary: tuple[Any, ...],
) -> bool:
    for sort, boundary_value in zip(sort_fields, boundary):
        value = record.get(sort.field)
        value_rank = _null_rank(value, sort.descending)
        boundary_rank = _null_rank(boundary_value, sort.descending)
        if value_rank != boundary_rank:
            return value_rank > boundary_rank
        if value is None:
            continue
        if value == boundary_value:
            continue
        return value < boundary_value if sort.descending else value > boundary_value
    return False


def _apply_relationship_plan(
    entity: str,
    record: dict[str, Any],
    plan: RelationshipLoadPlan,
    *,
    depth: int,
    admits: Callable[[str, Mapping[str, Any]], bool],
) -> dict[str, Any]:
    result = deepcopy(record)
    for load in plan.loads:
        if load.source_entity != entity:
            continue
        relationship = f"{entity}.{load.field}"
        source_items: Any = result.get(load.field) or []
        if not isinstance(source_items, (list, tuple)):
            raise ValueError(f"relationship {relationship!r} is not a collection")
        if not all(isinstance(item, Mapping) for item in source_items):
            raise ValueError(f"relationship {relationship!r} contains an invalid record")
        owner = result.get(load.key)
        items = []
        for item in source_items:
            row = deepcopy(dict(item))
            if load.inverse is not None:
                # The record a row is kept in is the record it belongs to,
                # whatever the stored row says or leaves out; it is named
                # before the row's own criteria read it.
                row[load.inverse] = owner
            if admits(load.target_entity, row):
                items.append(row)
        if items and depth >= plan.max_depth:
            raise RelationshipExpansionLimit(relationship, "depth")
        if len(items) > plan.max_items:
            raise RelationshipExpansionLimit(relationship, "item")
        if load.order_by:
            items.sort(key=lambda item: query_sort_key(item.get(load.order_by)))
        result[load.field] = [
            _apply_relationship_plan(
                load.target_entity,
                item,
                plan,
                depth=depth + 1,
                admits=admits,
            )
            for item in items
        ]
    return result


def _null_rank(value: Any, descending: bool) -> int:
    if descending:
        return 0 if value is None else 1
    return 1 if value is None else 0
