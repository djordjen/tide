"""Persistence contract consumed by application services."""

from __future__ import annotations

from contextlib import AbstractContextManager
import secrets
from dataclasses import KW_ONLY, dataclass, field
from functools import wraps
from types import MappingProxyType
from typing import (
    Any,
    Callable,
    Iterable,
    Mapping,
    Protocol,
    Sequence,
    TypeVar,
    runtime_checkable,
)

from tide.calculated import AssociatedRows, CalculatedField


NO_PARAMETERS: Mapping[str, Any] = MappingProxyType({})
"""Empty binding set for row criteria that name no ``$`` parameter."""

BATCH_IDENTITY_LIMIT = 500
"""How many identities one batched load may name in a single statement.

Every driver caps bound parameters -- SQLite at 999 by default, SQL Server at
2,100 -- and a page of records with several reference columns can ask about
more identities than that. Batches split at this width, so the cap is the
adapter's business and not the caller's.
"""


@dataclass(frozen=True, slots=True)
class FilterCondition:
    field: str
    operator: str
    value: Any


@dataclass(frozen=True, slots=True)
class SortField:
    field: str
    descending: bool = False


@dataclass(frozen=True, slots=True)
class SummaryRequest:
    """One aggregate over one stored field of the filtered set.

    Repositories answer for ``sum``, ``count``, ``min`` and ``max`` -- the
    functions a database computes natively and identically. ``avg`` is the
    records service dividing sum by count, so its null handling and rounding
    are written once instead of per dialect.
    """

    field: str
    function: str


@dataclass(frozen=True, slots=True)
class QuerySpec:
    filters: tuple[FilterCondition, ...] = ()
    sort: tuple[SortField, ...] = ()
    limit: int = 100
    cursor: str | None = None
    after: tuple[Any, ...] | None = field(default=None, repr=False, compare=False)
    summaries: tuple[SummaryRequest, ...] = ()
    # The reference edge this query serves, as (owner entity, field name).
    # The service resolves it to the edge's declared lookup_filter and
    # narrows the query; expressions themselves never ride a QuerySpec, so
    # a remote service can forward the edge and let the server's own model
    # answer for the rule.
    lookup_source: tuple[str, str] | None = None
    # What the edge's lookup filter reads of the record being edited --
    # ``$this.customer`` -- as (path, value) pairs, each path the whole
    # ``$this`` path or a prefix of it the caller holds; the service walks
    # the rest. Values, never the rule: the edge still names it.
    lookup_this: tuple[tuple[str, Any], ...] = ()
    # A view's declared filter, as (view name, filter name). Resolved the
    # same way and for the same reason: what a caller chooses is which
    # declared rule applies, never the rule's text.
    named_filter: tuple[str, str] | None = None
    # The rows an associated collection holds for one owner, as (owner
    # entity, collection field, owner identity). The service checks the
    # owner may be read and turns the edge into ``inverse == identity``;
    # a remote service forwards the edge as it forwards the two above.
    related: tuple[str, str, Any] | None = None


@dataclass(frozen=True, slots=True)
class RelationshipLoad:
    """One owned collection read with its record: ``source.field``.

    Every row it reads carries ``inverse``, its reference to the record
    that holds it, as that record's ``key``. A row that is part of a record
    names the record on every adapter -- the database's column on one, the
    record the row is kept in on the other.
    """

    source_entity: str
    field: str
    target_entity: str
    order_by: str | None = None
    _: KW_ONLY
    inverse: str | None
    key: str


# One relationship walk as its (field, target entity) hops.
CriteriaWalk = tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class RelationshipLoadPlan:
    # Owned collections only: an associated one is never part of a record.
    loads: tuple[RelationshipLoad, ...] = ()
    entity_criteria: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # The associated collections the criteria read. A SQL adapter answers
    # them inside the statement and needs nothing here; an adapter holding
    # plain rows lays them on the copy it evaluates a criterion over --
    # held to the target's entity criteria, never capped, never returned.
    associated: tuple[AssociatedRows, ...] = ()
    # The root entity's queryable calculated fields. A SQL adapter
    # translates one from the model when a query names it; an adapter
    # holding plain rows works each out, so a filter, a sort, a page
    # boundary or a distinct list naming one finds a value there.
    calculated: tuple[CalculatedField, ...] = ()
    # Every relationship walk the root query's criteria make -- its row
    # policies and the declared rules it added -- each as its (field,
    # target entity) hops. A SQL adapter joins from the expression itself;
    # an adapter evaluating a stored row needs to be told which identities
    # to follow before the expression reads them.
    criteria_paths: tuple[CriteriaWalk, ...] = ()
    # The same for each entity's own criteria (`entity_criteria`), by
    # entity. A row a walk reaches, a counted row and an owned row are held
    # to their entity's criteria, which may read through a reference too;
    # SQL translates them from the model, a plain-row adapter follows these.
    entity_paths: tuple[tuple[str, tuple[CriteriaWalk, ...]], ...] = ()
    # Bindings for any ``$`` parameter the entity criteria name, carried with
    # them so hydration evaluates the same predicate the root query did.
    criteria_parameters: Mapping[str, Any] = field(
        default_factory=lambda: NO_PARAMETERS
    )
    # The entities whose criteria the caller is already answering when it
    # asks for these rows -- the service reading a row a rule walks to,
    # to check that rule again. A walk from here into one of them reads
    # the row as stored, as the statement the rule came from did: a rule
    # that reaches a row of the kind it is judging does not judge it again.
    policy_stack: frozenset[str] = frozenset()
    max_depth: int = 3
    max_items: int = 1_000

    def __post_init__(self) -> None:
        if self.max_depth < 1:
            raise ValueError("relationship expansion depth must be positive")
        if self.max_items < 1:
            raise ValueError("relationship expansion item limit must be positive")
        keys = [(load.source_entity, load.field) for load in self.loads]
        if len(set(keys)) != len(keys):
            raise ValueError("relationship load fields must not be repeated")
        criteria_entities = [entity for entity, _criteria in self.entity_criteria]
        if len(set(criteria_entities)) != len(criteria_entities):
            raise ValueError("relationship criteria entities must not be repeated")

    def for_field(
        self,
        source_entity: str,
        field: str,
    ) -> RelationshipLoad | None:
        return next(
            (
                load
                for load in self.loads
                if load.source_entity == source_entity and load.field == field
            ),
            None,
        )

    def criteria_for_entity(self, entity: str) -> tuple[str, ...]:
        return next(
            (
                criteria
                for criteria_entity, criteria in self.entity_criteria
                if criteria_entity == entity
            ),
            (),
        )

    def paths_for_entity(self, entity: str) -> tuple[CriteriaWalk, ...]:
        return next(
            (walks for path_entity, walks in self.entity_paths if path_entity == entity),
            (),
        )


@dataclass(frozen=True, slots=True)
class DeleteReference:
    """One stored reference that can affect deletion of its target record."""

    source_entity: str
    source_field: str
    source_primary_key: str
    target_entity: str
    on_delete: str


@dataclass(frozen=True, slots=True)
class SoftDeleteMarker:
    """How one entity marks a row deleted instead of removing it.

    An integer marker is live while null and takes a random positive value
    on delete -- random because the owning application's unique indexes
    include the marker, so two deleted rows sharing a code must not share
    one. A boolean marker is live while null or false.
    """

    field: str
    kind: str

    def is_live(self, record: Mapping[str, Any]) -> bool:
        value = record.get(self.field)
        if self.kind == "boolean":
            return value is None or value is False
        return value is None

    def deleted_value(self) -> Any:
        if self.kind == "boolean":
            return True
        return secrets.randbelow(2**31 - 2) + 1


NO_SOFT_DELETES: Mapping[str, SoftDeleteMarker] = MappingProxyType({})


def soft_delete_marker(entity: Any) -> SoftDeleteMarker | None:
    """The marker a compiled entity declares, or None.

    Takes the normalized entity untyped: this module sits below the
    compiler's types and only reads the two facts the declaration carries.
    """

    declared = entity.metadata.get("soft_delete")
    if not declared:
        return None
    field = entity.field(str(declared["field"]))
    return SoftDeleteMarker(field=field.name, kind=str(field.metadata["type"]))


@dataclass(frozen=True, slots=True)
class DeleteCollection:
    """One embedded collection used by document-shaped repositories.

    ``inverse`` is the child's reference to its parent. A store that keeps
    a child inside its parent writes it from there: the parent a child is
    kept in is the parent it belongs to.
    """

    parent_entity: str
    parent_field: str
    child_entity: str
    child_primary_key: str
    inverse: str | None


@dataclass(frozen=True, slots=True)
class DeletedRecord:
    """One row a delete removed, including rows it reached through a cascade.

    Only the repository knows what a delete actually touched: the caller's
    loaded copy is bounded and policy-filtered, so auditing from it would
    under-report. Reporting removals keeps the trail complete.
    """

    entity: str
    identity: Any
    values: Mapping[str, Any]


FILTER_OPERATORS = frozenset(
    {"eq", "ne", "lt", "lte", "gt", "gte", "contains", "icontains", "in"}
)


def matches_filter(record: Mapping[str, Any], condition: FilterCondition) -> bool:
    """Apply one filter with the null semantics the SQL adapter produces.

    SQL evaluates every comparison involving NULL as unknown and drops the row,
    so a stored null matches nothing here either. Only a null *criterion* asks
    about presence, which SQL spells `IS NULL` / `IS NOT NULL` -- and inside
    an `in` list, a null element, which the adapter spells `OR IS NULL`.
    """

    if condition.operator not in FILTER_OPERATORS:
        raise ValueError(f"unsupported filter operator {condition.operator!r}")
    value = record.get(condition.field)
    if condition.operator == "in":
        chosen = tuple(condition.value)
        if value is None:
            return None in chosen
        return value in chosen
    if condition.value is None:
        if condition.operator == "eq":
            return value is None
        if condition.operator == "ne":
            return value is not None
        return False
    if value is None:
        return False
    operations = {
        "eq": lambda: value == condition.value,
        "ne": lambda: value != condition.value,
        "lt": lambda: value < condition.value,
        "lte": lambda: value <= condition.value,
        "gt": lambda: value > condition.value,
        "gte": lambda: value >= condition.value,
        "contains": lambda: condition.value in value,
        "icontains": lambda: condition.value.casefold() in value.casefold(),
    }
    return bool(operations[condition.operator]())


def query_sort_key(value: Any) -> tuple[bool, Any]:
    return value is None, value


OnWritten = Callable[[Any, Mapping[str, Any]], None]
"""Called inside a write's transaction, with its connection and stored values.

Whatever it writes commits with the record or not at all. The first argument is
the adapter's transaction handle -- a SQLAlchemy `Connection`, or `None` for an
adapter that has none -- and is only meaningful to something that already knows
which adapter it is talking to.
"""


OnDeleted = Callable[[Any, tuple["DeletedRecord", ...]], None]
"""Called inside a delete's transaction, with its connection and what it removed.

The counterpart of `OnWritten`, and needed for the same reason: a record that
is gone and a record of its going have to land together. It matters more here,
because a create that is not audited can still be inspected afterwards and a
delete that is not audited leaves nothing to inspect. A cascade removes several
rows in one call, so the callback is handed all of them at once rather than
one at a time.
"""


def sequence_name(entity: str, field: str) -> str:
    """Name the sequence a generated field allocates from.

    The name is a plain string the repository knows nothing about, and three
    different places have to arrive at the same one: the generator that hands
    out values, the seeding or import that puts existing rows in, and whatever
    raises the floor when TIDE is adopted over a database that already has
    them. Deriving it from the entity and field is what stops those three
    remembering a string separately.

    A field that wants a sequence of its own name -- two fields sharing one, or
    a name that should outlive a rename -- would declare it, and this becomes
    the default rather than the rule. Nothing needs that yet.
    """

    return f"{entity}.{field}"


class RowPolicyMismatch(Exception):
    """A row exists, but it does not satisfy repository-supplied criteria."""


class WriteIntegrityError(Exception):
    """The database refused a write for an integrity constraint.

    Raised instead of letting a driver-specific error escape, so the service
    can decide what the constraint means -- a duplicate a caller can fix reads
    very differently from a foreign key the caller cannot see. The original
    error stays attached as the cause.
    """

    def __init__(self, entity: str, message: str | None = None) -> None:
        super().__init__(message or f"{entity} write violated a database constraint")
        self.entity = entity


class DuplicateIdentityError(WriteIntegrityError):
    """A new record was written under an identity another record already holds.

    A `WriteIntegrityError` because that is what it is -- a constraint the
    store refused -- but the one constraint worth naming, because it says
    which record and which number rather than that something went wrong.

    Nothing a client sends can cause this: the service refuses a caller-supplied
    primary key before any repository sees it. So reaching here means identity
    allocation issued a number twice, which is the server's fault and stays a
    server error; it was previously reported as a stale version, which told the
    caller to refresh and retry a write that can only fail again.
    """

    def __init__(self, entity: str, identity: Any) -> None:
        super().__init__(entity, f"{entity} {identity!r} already exists")
        self.identity = identity


class UnitOfWorkClosed(Exception):
    """A unit of work was used after the scope that owns it ended.

    The scope is the lifetime: once it commits or rolls back there is no
    transaction left to join, so a call arriving late would land outside the
    atomicity the caller asked for. Refusing is the only honest answer --
    silently running it is exactly the bug this whole contract exists to
    remove.
    """


class UnitOfWorkBypassed(Exception):
    """The repository a scope came from was used while that scope was open.

    What such a call does is not something the adapters can agree on, which
    is why it is refused rather than defined. The document store holds one
    lock and one snapshot, so a write that slips past the scope on the same
    thread is undone with it; a database hands out a second connection that
    commits on its own -- unless the pool is handing back the same one, as
    SQLite in memory does, in which case it joins after all. Three answers to
    one question is not a contract.

    A caller that meant to write outside the scope wants a second repository;
    a caller that meant to write inside it wants the object the scope yielded,
    which is the one thing it had to be holding to reach here.
    """


class UnitOfWorkFailed(Exception):
    """A scope was left in a state its own failure had already condemned.

    A failed write inside a unit of work dooms the whole scope, because
    without savepoints there is no way to undo just that write. Catching the
    error and carrying on would otherwise commit whatever ran before it,
    which is a partial write wearing a transaction's clothes.
    """



_Method = TypeVar("_Method", bound=Callable[..., Any])


def scoped(*, writes: bool) -> Callable[[_Method], _Method]:
    """Bind one repository method to the unit of work it is called on.

    Two lines every method in both adapters would otherwise repeat: refuse a
    scope that has already ended, and -- for a write -- condemn the scope when
    the call fails, because there is no savepoint to undo just that write
    with. A read that fails changes nothing, so it leaves the scope alone.

    It reaches for `_active_scope` and `_doom` on whatever it decorates, which
    is the only thing the two adapters' scopes have in common: one holds a
    dictionary snapshot and the other a database connection.
    """

    def decorate(method: _Method) -> _Method:
        @wraps(method)
        def guarded(self: Any, *args: Any, **kwargs: Any) -> Any:
            self._active_scope()
            try:
                return method(self, *args, **kwargs)
            except BaseException:
                if writes:
                    self._doom()
                raise

        return guarded  # type: ignore[return-value]

    return decorate


@runtime_checkable
class Repository(Protocol):
    def transaction(self) -> AbstractContextManager[Repository]:
        """Open a scope several reads and writes commit or roll back together.

        The scope yields a repository of its own; calls on *that* object join
        it, and calls on the original do not::

            with repository.transaction() as unit:
                unit.write(...)
                unit.write(...)

        Writing it this way rather than passing a `unit=` to every method is
        deliberate. A parameter can be forgotten at one call site out of ten,
        and the result is a write that quietly commits on its own inside what
        the reader takes to be a transaction; an object cannot be forgotten,
        because there is nothing else to call.

        Four rules, and both adapters keep all four:

        * a clean exit commits, and an exception rolls back;
        * a failed **write** dooms the scope: the unit refuses further work
          and the exit rolls back even if the caller swallowed the error.
          There are no savepoints to undo one write with, and how much of a
          refused statement survives is the backend's business -- some abort
          everything after it, SQLite carries on. A failed *read*
          changes nothing and does not doom, so a `NotFoundError` a caller
          means to handle stays handleable;
        * `transaction()` on a unit *joins* the scope it is already in rather
          than nesting a new one, so an operation built from two smaller ones
          is still a single commit. Only the outermost scope decides;
        * using a unit after its scope has ended raises `UnitOfWorkClosed`.

        Sequence allocation deliberately stays outside any scope it is called
        from -- see `next_sequence_value`, which commits its claim immediately
        so that an abandoned write leaves a gap rather than a held lock. The
        one exception is SQLite, whose single writer is the scope itself: there
        the claim joins the scope and lands or rolls back with it.
        """
        ...

    def check_readiness(self) -> None:
        """Raise when the persistence dependency cannot safely serve requests."""
        ...

    def seed(
        self,
        entity: str,
        records: Iterable[dict[str, Any]],
        *,
        primary_key: str = "id",
    ) -> None: ...

    def all(self, entity: str) -> list[dict[str, Any]]: ...

    def query(
        self,
        entity: str,
        query: QuerySpec,
        *,
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
    ) -> list[dict[str, Any]]: ...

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
        """Answer each request over the whole filtered set.

        The same filters, row criteria and parameters as the page query --
        and none of its sort, limit or cursor boundary, because a summary
        describes the set, not the slice. SQL semantics for absence: an
        aggregate over no values is None, except ``count``, which is 0.
        """
        ...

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
        """The column's distinct values under the same criteria a page has.

        Ascending, nulls last -- the ordering pages use -- deduplicated,
        and cut at ``limit`` with the second element saying whether it was:
        a legacy column can hold more distinct values than any list should
        receive.
        """
        ...

    def get(
        self,
        entity: str,
        identity: Any,
        *,
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
    ) -> dict[str, Any]: ...

    def get_many(
        self,
        entity: str,
        identities: Sequence[Any],
        *,
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
    ) -> dict[Any, dict[str, Any]]:
        """Return the stored rows for ``identities``, keyed by identity.

        ``relationships`` says what the criteria read beyond the row: the
        entity criteria a counted target is held to, and the associated
        rows an adapter holding plain rows must lay on to evaluate them.

        An identity the criteria refuse and an identity that is not there
        are both simply absent: the caller asked about rows it already holds
        references to, and telling those two apart would answer a question
        the row policy exists to refuse.

        Only stored scalar values come back. Child collections are left out
        rather than returned unfiltered, so nothing here can widen what a
        policy-filtered read would have shown.
        """
        ...

    def calculate(
        self,
        entity: str,
        identities: Sequence[Any],
        fields: tuple[str, ...],
        *,
        relationships: RelationshipLoadPlan,
    ) -> dict[Any, dict[str, Any]]:
        """Answer calculated ``fields`` for the stored rows ``identities`` name.

        Each field is one the compiler marked ``queryable.database``: it
        folds rows its record does not hold, so it is answered where those
        rows are -- for the stored row, over the related rows the plan's
        entity criteria admit, however many there are. No related row comes
        back, only the answers, keyed by identity; an identity that is not
        stored is absent.
        """
        ...

    def exists(self, entity: str, identity: Any) -> bool: ...

    def unique_conflict(
        self,
        entity: str,
        field: str,
        value: Any,
        *,
        exclude_identity: Any,
        live: SoftDeleteMarker | None = None,
    ) -> bool: ...

    def peek_next_identity(self, entity: str) -> int: ...

    def next_sequence_value(self, name: str) -> int: ...

    def reserve_sequence_value(self, name: str, value: int) -> int: ...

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
    ) -> dict[str, Any]: ...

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
    ) -> tuple[DeletedRecord, ...]: ...
