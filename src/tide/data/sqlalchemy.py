"""Synchronous SQLAlchemy Core persistence for compiled TIDE models."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from datetime import time, timedelta
from decimal import Decimal
import re
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Unicode,
    Uuid,
    and_,
    case,
    create_engine,
    delete,
    event,
    false,
    Float,
    func,
    inspect,
    insert,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects import mssql
from sqlalchemy.engine import Connection, Engine, URL, make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select
from sqlalchemy.sql.type_api import TypeEngine
from sqlalchemy.types import Time, TypeDecorator

from tide.compiler.expressions import POLICY_PARAMETERS
from tide.compiler.normalized import (
    ApplicationModel,
    NormalizedEntity,
    NormalizedField,
    collection_is_owned,
)
from tide.data.repository import (
    BATCH_IDENTITY_LIMIT,
    DeleteCollection,
    DeleteReference,
    DeletedRecord,
    NO_PARAMETERS,
    NO_SOFT_DELETES,
    SoftDeleteMarker,
    soft_delete_marker,
    FilterCondition,
    QuerySpec,
    RelationshipLoadPlan,
    OnDeleted,
    OnWritten,
    RowPolicyMismatch,
    DuplicateIdentityError,
    UnitOfWorkBypassed,
    UnitOfWorkClosed,
    UnitOfWorkFailed,
    scoped,
    SummaryRequest,
    WriteIntegrityError,
    SortField,
)
from tide.data.sql_expressions import (
    QueryTranslationError,
    translate_expression,
    translate_value,
)
from tide.temporal import seconds_from_time, time_from_seconds
from tide.runtime.errors import (
    ConcurrencyError,
    DeleteRestricted,
    NotFoundError,
    RelationshipExpansionLimit,
    TideRuntimeError,
)


_EXACT_DOUBLE_DIGITS = 15
"""Significant decimal digits an IEEE 754 double represents without loss."""


def _binds_decimal_natively(dialect: Any) -> bool:
    """Report whether this dialect sends a Decimal without a float hop.

    ``supports_native_decimal`` is not sufficient on its own: the psycopg2
    dialect reports ``False`` yet still binds Decimal values, so ask the type's
    bind processor what it actually produces.
    """

    processor = Numeric(38, 18).dialect_impl(dialect).bind_processor(dialect)
    if processor is None:
        return True
    return isinstance(processor(Decimal("0.1")), Decimal)


class SchemaManagementError(TideRuntimeError):
    code = "schema_management_forbidden"


class DatabaseDriverError(TideRuntimeError):
    code = "database_driver_unavailable"


@dataclass(frozen=True, slots=True)
class SchemaIssue:
    entity: str
    object_name: str
    message: str

    def __str__(self) -> str:
        return f"{self.entity} ({self.object_name}): {self.message}"


class SchemaCompatibilityError(TideRuntimeError):
    code = "schema_incompatible"

    def __init__(self, issues: Iterable[SchemaIssue]):
        self.issues = tuple(issues)
        super().__init__("; ".join(str(issue) for issue in self.issues))



@dataclass
class _SqlScope:
    """One SQL unit of work: the connection its calls share, and its verdict."""

    connection: Connection
    doomed: bool = False
    closed: bool = False


class SQLAlchemyRepository:
    """Dictionary repository backed by a synchronous SQLAlchemy engine.

    Construction never performs DDL. Managed applications must call
    :meth:`create_schema` explicitly. Legacy applications cannot call it.
    """

    def __init__(self, model: ApplicationModel, bind: str | URL | Engine):
        self.model = model
        self.mode = str(model.database["mode"])
        self.engine = bind if isinstance(bind, Engine) else _create_engine(bind)
        _enable_sqlite_foreign_keys(self.engine)
        self.metadata = MetaData()
        self._tables = _build_tables(
            model,
            self.metadata,
            dialect_name=self.engine.dialect.name,
        )
        self._scope: _SqlScope | None = None
        self._scope_open = ContextVar(
            f"tide_sql_scope_open_{id(self)}",
            default=False,
        )
        self._sequence_table = Table(
            "tide_sequence",
            self.metadata,
            Column("name", Unicode(255), primary_key=True),
            Column("value", BigInteger().with_variant(Integer(), "sqlite"), nullable=False),
        )

    @contextmanager
    def transaction(self) -> Iterator[SQLAlchemyRepository]:
        """Open a scope whose reads and writes share one connection.

        The scope yields a repository bound to that connection -- a shallow
        copy, because everything else on this object is fixed once it is
        built. Calls on the copy join the transaction and calls on the
        original do not, which is the distinction a `unit=` keyword would
        leave to the caller to remember at every site.
        """

        if self._scope is not None:
            # Joining rather than nesting: an operation built from two smaller
            # ones is still one commit, and only the outermost scope decides.
            with self._joined():
                yield self
            return
        if self._scope_open.get():
            raise UnitOfWorkBypassed(
                "this repository has an open unit of work; call the "
                "repository that scope yielded"
            )
        with self.engine.connect() as connection:
            scope = _SqlScope(connection=connection)
            unit = copy(self)
            unit._scope = scope
            handle = connection.begin()
            owner = self._scope_open.set(True)
            try:
                yield unit
            except BaseException:
                handle.rollback()
                raise
            else:
                if scope.doomed:
                    handle.rollback()
                    raise UnitOfWorkFailed(
                        "a failed write left this unit of work unable to commit"
                    )
                handle.commit()
            finally:
                scope.closed = True
                self._scope_open.reset(owner)

    @contextmanager
    def _joined(self) -> Iterator[None]:
        """Run inside the scope already open, without deciding its outcome."""

        try:
            yield
        except BaseException:
            self._doom()
            raise

    @contextmanager
    def _reading(self) -> Iterator[Connection]:
        """Read on the scope's connection, or on one of this call's own.

        A read inside a scope has to use its connection, not a fresh one:
        another connection cannot see the scope's uncommitted writes, so an
        operation that writes a record and then reads it back would find
        nothing.
        """

        scope = self._active_scope()
        if scope is not None:
            yield scope.connection
            return
        with self.engine.connect() as connection:
            yield connection

    @contextmanager
    def _writing(self) -> Iterator[Connection]:
        """Write on the scope's transaction, or in one of this call's own."""

        scope = self._active_scope()
        if scope is not None:
            yield scope.connection
            return
        with self.engine.begin() as connection:
            yield connection

    def _active_scope(self) -> _SqlScope | None:
        scope = self._scope
        if scope is None:
            if self._scope_open.get():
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

    def table(self, entity: str) -> Table:
        return self._tables[entity]

    def create_schema(self) -> None:
        if self.mode != "managed":
            raise SchemaManagementError(
                "legacy database mode forbids creating or changing schema objects"
            )
        self.metadata.create_all(self.engine)

    def check_readiness(self) -> None:
        """Verify connectivity, mapped schema compatibility, and SQL policy support."""
        with self.engine.connect() as connection:
            connection.execute(select(1)).scalar_one()
        self.validate_schema()
        self.validate_decimal_support()
        self.validate_query_support()

    def decimal_issues(self) -> tuple[SchemaIssue, ...]:
        """Report decimal fields this dialect cannot store at their declared size.

        Exact decimal storage is a property of the driver, not of TIDE. SQLite
        binds a `Decimal` through a C double, so a value wider than a double
        represents loses digits on the way in with nothing raised. Dialects that
        bind decimals natively, such as `mssql+pyodbc`, keep the declared
        precision.
        """

        if self.engine.dialect.supports_native_decimal:
            return ()
        if _binds_decimal_natively(self.engine.dialect):
            return ()
        issues: list[SchemaIssue] = []
        for entity in self.model.entities.values():
            table = self._tables.get(entity.name)
            if table is None:
                continue
            for field in entity.fields.values():
                if field.metadata.get("type") != "decimal":
                    continue
                precision = field.metadata.get("precision")
                if precision is None or int(precision) <= _EXACT_DOUBLE_DIGITS:
                    continue
                issues.append(
                    SchemaIssue(
                        entity.name,
                        f"{_qualified_name(table.schema, table.name)}.{field.name}",
                        f"declared precision {precision} exceeds the "
                        f"{_EXACT_DOUBLE_DIGITS} digits the "
                        f"{self.engine.dialect.name} driver stores exactly; "
                        "values would be rounded through a float",
                    )
                )
        return tuple(issues)

    def validate_decimal_support(self) -> None:
        issues = self.decimal_issues()
        if issues:
            raise SchemaCompatibilityError(issues)

    def schema_issues(self) -> tuple[SchemaIssue, ...]:
        inspector = inspect(self.engine)
        issues: list[SchemaIssue] = []
        for entity_name, table in self._tables.items():
            object_name = _qualified_name(table.schema, table.name)
            if not inspector.has_table(table.name, schema=table.schema):
                issues.append(
                    SchemaIssue(entity_name, object_name, "mapped table does not exist")
                )
                continue

            actual_columns = {
                column["name"]: column
                for column in inspector.get_columns(table.name, schema=table.schema)
            }
            for expected in table.columns:
                actual = actual_columns.get(expected.name)
                if actual is None:
                    issues.append(
                        SchemaIssue(
                            entity_name,
                            f"{object_name}.{expected.name}",
                            "mapped column does not exist",
                        )
                    )
                    continue
                if not _types_compatible(
                    expected.type, actual["type"], self.engine.dialect.name
                ):
                    issues.append(
                        SchemaIssue(
                            entity_name,
                            f"{object_name}.{expected.name}",
                            f"incompatible type {actual['type']}; expected {expected.type}",
                        )
                    )
                else:
                    capacity_issue = _type_capacity_issue(expected.type, actual["type"])
                    if capacity_issue:
                        issues.append(
                            SchemaIssue(
                                entity_name,
                                f"{object_name}.{expected.name}",
                                capacity_issue,
                            )
                        )
                if expected.nullable and not actual.get("nullable", True) and not _has_default(actual):
                    issues.append(
                        SchemaIssue(
                            entity_name,
                            f"{object_name}.{expected.name}",
                            "database requires a value but the TIDE field is optional",
                        )
                    )

            mapped_names = {column.name for column in table.columns}
            for name, actual in actual_columns.items():
                if name in mapped_names or actual.get("nullable", True) or _has_default(actual):
                    continue
                issues.append(
                    SchemaIssue(
                        entity_name,
                        f"{object_name}.{name}",
                        "unmapped database column requires a value",
                    )
                )

            expected_primary_key = [column.name for column in table.primary_key.columns]
            actual_primary_key = inspector.get_pk_constraint(
                table.name, schema=table.schema
            ).get("constrained_columns") or []
            if actual_primary_key != expected_primary_key:
                issues.append(
                    SchemaIssue(
                        entity_name,
                        object_name,
                        "primary key mismatch: "
                        f"database has {actual_primary_key}, expected {expected_primary_key}",
                    )
                )
        return tuple(issues)

    def validate_schema(self) -> None:
        issues = self.schema_issues()
        if issues:
            raise SchemaCompatibilityError(issues)

    def validate_query_support(self) -> None:
        relationship_criteria = _model_read_criteria(self.model)
        for policy in self.model.row_policies:
            entity = self.model.entity(str(policy["entity"]))
            table = self.table(entity.name)
            try:
                translate_expression(
                    str(policy["criteria"]),
                    model=self.model,
                    entity=entity,
                    columns=table.c,
                    tables=self._tables,
                    relationship_criteria=relationship_criteria,
                    parameters=dict.fromkeys(POLICY_PARAMETERS, ""),
                )
            except QueryTranslationError as error:
                raise QueryTranslationError(
                    f"row policy {policy['id']!r} cannot run in SQL: {error}"
                ) from error
        # A view's named filter is the other declared expression that runs
        # inside a query. Preflighting it here turns "the first person to
        # pick it gets an error" into "the server says so before it starts".
        for view in self.model.views.values():
            if view.kind != "browse":
                continue
            entity = self.model.entity(str(view.entity))
            table = self.table(entity.name)
            for name, declared in view.data.get("filters", {}).items():
                try:
                    translate_expression(
                        str(declared["criteria"]),
                        model=self.model,
                        entity=entity,
                        columns=table.c,
                        tables=self._tables,
                        relationship_criteria=relationship_criteria,
                    )
                except QueryTranslationError as error:
                    raise QueryTranslationError(
                        f"filter {name!r} of view {view.name} cannot run in "
                        f"SQL: {error}"
                    ) from error
        # And a calculated field the compiler marked queryable is an
        # expression any grid may sort or filter by.
        for entity in self.model.entities.values():
            table = self.table(entity.name)
            for field in entity.fields.values():
                if field.metadata.get("queryable") is None:
                    continue
                try:
                    translate_value(
                        field.name,
                        model=self.model,
                        entity=entity,
                        columns=table.c,
                        tables=self._tables,
                        relationship_criteria=relationship_criteria,
                    )
                except QueryTranslationError as error:
                    raise QueryTranslationError(
                        f"calculated field {entity.name}.{field.name} cannot "
                        f"run in SQL: {error}"
                    ) from error

    @scoped(writes=True)
    def seed(
        self,
        entity: str,
        records: Iterable[dict[str, Any]],
        *,
        primary_key: str = "id",
    ) -> None:
        expected_key = _primary_key(self.model.entity(entity))
        if primary_key != expected_key:
            raise ValueError(
                f"seed primary key {primary_key!r} does not match {expected_key!r}"
            )
        with self._writing() as connection:
            for values in records:
                self._write_entity(
                    connection,
                    entity,
                    dict(values),
                    expected_version=None,
                    is_new=True,
                )

    @scoped(writes=False)
    def all(self, entity: str) -> list[dict[str, Any]]:
        table = self.table(entity)
        normalized = self.model.entity(entity)
        primary_key = _primary_key(normalized)
        with self._reading() as connection:
            rows = (
                connection.execute(select(table).order_by(table.c[primary_key]))
                .mappings()
                .all()
            )
            return self._hydrate_many(
                connection,
                entity,
                [_stored_values(normalized, table.c, row) for row in rows],
            )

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
        statement = self._query_statement(
            entity,
            query,
            row_criteria=row_criteria,
            criteria_parameters=criteria_parameters,
            relationships=relationships,
        )
        table = self.table(entity)
        calculated = [
            (sort.field, _sort_label(index))
            for index, sort in enumerate(query.sort)
            if sort.field not in table.c
        ]
        normalized = self.model.entity(entity)
        with self._reading() as connection:
            rows = connection.execute(statement).mappings().all()
            records = self._hydrate_many(
                connection,
                entity,
                [_stored_values(normalized, table.c, row) for row in rows],
                relationships=relationships,
            )
        for record, row in zip(records, rows):
            for name, label in calculated:
                record[name] = row[label]
        return records

    def _query_statement(
        self,
        entity: str,
        query: QuerySpec,
        *,
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
    ) -> Any:
        if query.cursor is not None:
            raise ValueError("opaque cursors must be resolved by RecordsService")
        if query.limit < 1 or query.limit > 501:
            raise ValueError("repository query limit must be between 1 and 501")
        if query.after is not None and not query.sort:
            raise ValueError("query cursor boundary requires an effective sort")
        if query.after is not None and len(query.after) != len(query.sort):
            raise ValueError("query cursor boundary does not match the effective sort")
        table = self.table(entity)
        predicates = self._criteria_predicates(
            entity,
            table,
            query.filters,
            row_criteria=row_criteria,
            criteria_parameters=criteria_parameters,
            relationships=relationships,
        )
        resolve = self._field_resolver(
            entity, table, relationships, criteria_parameters
        )
        if query.after is not None:
            predicates.append(
                _cursor_predicate(table, query.sort, query.after, resolve)
            )
        statement = select(table)
        if predicates:
            statement = statement.where(and_(*predicates))
        for index, sort in enumerate(query.sort):
            column = resolve(sort.field)
            if column is None:
                raise QueryTranslationError(
                    f"field {entity}.{sort.field} is not stored and cannot be sorted in SQL"
                )
            if sort.field not in table.c:
                # What the rows were ordered by comes back beside them: a
                # page boundary must be the database's own answer, not a
                # second calculation hoped to agree with it.
                statement = statement.add_columns(
                    column.label(_sort_label(index))
                )
            null_rank = _sort_null_rank(column, sort.descending)
            statement = statement.order_by(
                null_rank,
                column.desc() if sort.descending else column.asc(),
            )
        return statement.limit(query.limit)

    def _criteria_predicates(
        self,
        entity: str,
        table: Any,
        filters: tuple[FilterCondition, ...],
        *,
        row_criteria: tuple[str, ...],
        criteria_parameters: Mapping[str, Any],
        relationships: RelationshipLoadPlan | None,
    ) -> list[Any]:
        """The WHERE a query and its summaries share, built in one place."""

        normalized_entity = self.model.entity(entity)
        predicates = [
            translate_expression(
                criteria,
                model=self.model,
                entity=normalized_entity,
                columns=table.c,
                tables=self._tables,
                relationship_criteria=_plan_relationship_criteria(relationships),
                parameters=criteria_parameters,
                policy_stack=_plan_policy_stack(entity, relationships),
            )
            for criteria in row_criteria
        ]
        resolve = self._field_resolver(
            entity, table, relationships, criteria_parameters
        )
        predicates.extend(
            _filter_predicate(normalized_entity, table, condition, resolve)
            for condition in filters
        )
        return predicates

    def _field_resolver(
        self,
        entity: str,
        table: Any,
        relationships: RelationshipLoadPlan | None,
        criteria_parameters: Mapping[str, Any],
    ) -> Any:
        """Name a query field's SQL: its column, or its calculation.

        A calculated field the compiler marked queryable is its expression,
        translated by the same translator row policies use -- so a row it
        walks to through a reference is held to its own read criteria, and
        one that fails them reads as null.
        """

        normalized = self.model.entity(entity)

        def resolve(name: str) -> Any:
            column = table.c.get(name)
            if column is not None:
                return column
            field = normalized.fields.get(name)
            if field is None or field.metadata.get("queryable") is None:
                return None
            return translate_value(
                name,
                model=self.model,
                entity=normalized,
                columns=table.c,
                tables=self._tables,
                relationship_criteria=_plan_relationship_criteria(relationships),
                parameters=criteria_parameters,
            )

        return resolve

    def _aggregate_statement(
        self,
        entity: str,
        summaries: tuple[SummaryRequest, ...],
        *,
        filters: tuple[FilterCondition, ...] = (),
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
    ) -> Select[Any]:
        """One row answering every request, over a derived table of values.

        Each summarized field is selected once, as its column or as its
        calculation, from the rows the page's criteria admit; the
        aggregates are taken over that. SQL Server refuses an aggregate
        of an expression holding a subquery (error 130), and a walked or
        counted calculation is one -- over a derived table it is a column
        like any other, on every dialect.
        """

        table = self.table(entity)
        resolve = self._field_resolver(
            entity, table, relationships, criteria_parameters
        )
        labels: dict[str, str] = {}
        values = []
        for request in summaries:
            if request.field in labels:
                continue
            value = resolve(request.field)
            if value is None:
                raise QueryTranslationError(
                    f"field {entity}.{request.field} is not stored and "
                    "cannot be summarized in SQL"
                )
            labels[request.field] = f"tide_value_{len(labels)}"
            values.append(value.label(labels[request.field]))
        # The root table is named outright: a select of nothing but
        # correlated subqueries has no FROM of its own to correlate with.
        inner = select(*values).select_from(table)
        predicates = self._criteria_predicates(
            entity,
            table,
            filters,
            row_criteria=row_criteria,
            criteria_parameters=criteria_parameters,
            relationships=relationships,
        )
        if predicates:
            inner = inner.where(and_(*predicates))
        derived = inner.subquery("tide_summary")
        aggregates = []
        for request in summaries:
            expression = self._SUMMARY_EXPRESSIONS.get(request.function)
            if expression is None:
                raise ValueError(
                    f"unknown summary function {request.function!r}"
                )
            aggregates.append(expression(derived.c[labels[request.field]]))
        return select(*aggregates)

    _SUMMARY_EXPRESSIONS = {
        "sum": func.sum,
        "count": func.count,
        "min": func.min,
        "max": func.max,
    }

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
        statement = self._distinct_statement(
            entity,
            field,
            filters=filters,
            row_criteria=row_criteria,
            criteria_parameters=criteria_parameters,
            relationships=relationships,
            limit=limit,
        )
        with self._reading() as connection:
            values = [row[0] for row in connection.execute(statement)]
        return tuple(values[:limit]), len(values) > limit

    def _distinct_statement(
        self,
        entity: str,
        field: str,
        *,
        filters: tuple[FilterCondition, ...] = (),
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
        limit: int = 200,
    ) -> Select[Any]:
        table = self.table(entity)
        column = self._field_resolver(
            entity, table, relationships, criteria_parameters
        )(field)
        if column is None:
            raise QueryTranslationError(
                f"field {entity}.{field} is not stored and cannot be "
                "enumerated in SQL"
            )
        if field not in table.c:
            # A path field: grouped through a derived table, because SQL
            # Server refuses a subquery in a GROUP BY list.
            # The root table is named outright: a statement selecting only
            # a correlated subquery has no FROM of its own to correlate with.
            inner = select(column.label("tide_value")).select_from(table)
            path_predicates = self._criteria_predicates(
                entity,
                table,
                filters,
                row_criteria=row_criteria,
                criteria_parameters=criteria_parameters,
                relationships=relationships,
            )
            if path_predicates:
                inner = inner.where(and_(*path_predicates))
            values = inner.subquery("tide_values")
            value = values.c.tide_value
            return (
                select(value)
                .group_by(value)
                .order_by(_sort_null_rank(value, False), value.asc())
                .limit(limit + 1)
            )
        # GROUP BY, not DISTINCT: the null-rank CASE below is not in the
        # select list, and SQL Server refuses that combination outright
        # (error 145). Grouping yields the identical value set -- NULLs
        # collapse into one group the way DISTINCT collapses them -- and
        # makes the rank a legal ORDER BY on both dialects.
        statement = select(column).group_by(column)
        predicates = self._criteria_predicates(
            entity,
            table,
            filters,
            row_criteria=row_criteria,
            criteria_parameters=criteria_parameters,
            relationships=relationships,
        )
        if predicates:
            statement = statement.where(and_(*predicates))
        return statement.order_by(
            _sort_null_rank(column, False), column.asc()
        ).limit(limit + 1)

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
        statement = self._aggregate_statement(
            entity,
            summaries,
            filters=filters,
            row_criteria=row_criteria,
            criteria_parameters=criteria_parameters,
            relationships=relationships,
        )
        with self._reading() as connection:
            row = connection.execute(statement).one()
        return {request: row[index] for index, request in enumerate(summaries)}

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
        with self._reading() as connection:
            return self._get(
                connection,
                entity,
                identity,
                row_criteria=row_criteria,
                criteria_parameters=criteria_parameters,
                relationships=relationships,
            )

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
        """Read the rows for ``identities`` with one statement per batch.

        A criterion counting rows of another table counts the ones the
        plan's entity criteria admit, as every other read of this row does.
        """

        wanted = list(dict.fromkeys(identities))
        if not wanted:
            return {}
        normalized_entity = self.model.entity(entity)
        table = self.table(entity)
        primary_key = _primary_key(normalized_entity)
        criteria_predicates = [
            translate_expression(
                criteria,
                model=self.model,
                entity=normalized_entity,
                columns=table.c,
                tables=self._tables,
                relationship_criteria=_plan_relationship_criteria(relationships),
                parameters=criteria_parameters,
                policy_stack=_plan_policy_stack(entity, relationships),
            )
            for criteria in row_criteria
        ]
        columns = [
            field_name
            for field_name, field in normalized_entity.fields.items()
            if _is_persisted(field)
        ]
        result: dict[Any, dict[str, Any]] = {}
        with self._reading() as connection:
            for start in range(0, len(wanted), BATCH_IDENTITY_LIMIT):
                batch = wanted[start : start + BATCH_IDENTITY_LIMIT]
                statement = select(table).where(
                    and_(table.c[primary_key].in_(batch), *criteria_predicates)
                )
                for row in connection.execute(statement).mappings():
                    values = {name: row[table.c[name]] for name in columns}
                    result[values[primary_key]] = values
        return result

    @scoped(writes=False)
    def calculate(
        self,
        entity: str,
        identities: Sequence[Any],
        fields: tuple[str, ...],
        *,
        relationships: RelationshipLoadPlan,
    ) -> dict[Any, dict[str, Any]]:
        """Answer the fields with one statement per batch of rows.

        Each is the correlated subquery a sort or a filter by it orders and
        compares, so the value a person reads is the value those answer.
        """

        wanted = list(dict.fromkeys(identities))
        if not wanted or not fields:
            return {}
        normalized = self.model.entity(entity)
        table = self.table(entity)
        key = table.c[_primary_key(normalized)]
        resolve = self._field_resolver(
            entity, table, relationships, relationships.criteria_parameters
        )
        answers = []
        for index, name in enumerate(fields):
            expression = resolve(name)
            if expression is None or name in table.c:
                raise QueryTranslationError(
                    f"field {entity}.{name} is not a calculated field to answer"
                )
            # Typed by the translator as the field declares it: a sort and a
            # filter compare the same value.
            answers.append(expression.label(f"tide_answer_{index}"))
        result: dict[Any, dict[str, Any]] = {}
        with self._reading() as connection:
            for start in range(0, len(wanted), BATCH_IDENTITY_LIMIT):
                batch = wanted[start : start + BATCH_IDENTITY_LIMIT]
                statement = select(key, *answers).where(key.in_(batch))
                for row in connection.execute(statement):
                    result[row[0]] = {
                        name: row[index + 1] for index, name in enumerate(fields)
                    }
        return result

    @scoped(writes=False)
    def exists(self, entity: str, identity: Any) -> bool:
        table = self.table(entity)
        primary_key = _primary_key(self.model.entity(entity))
        statement = select(table.c[primary_key]).where(
            table.c[primary_key] == identity
        )
        with self._reading() as connection:
            return connection.execute(statement).first() is not None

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
        """Ask the index whether another row already holds ``value``.

        One indexed lookup, bounded by the answer rather than by the table.
        The result is still only true at the moment it is read -- the write
        transaction has not opened yet -- so the unique index remains the
        guard and this only buys the caller a field-shaped error.
        """

        table = self.table(entity)
        primary_key = _primary_key(self.model.entity(entity))
        statement = select(table.c[primary_key]).where(table.c[field] == value)
        if exclude_identity is not None:
            statement = statement.where(table.c[primary_key] != exclude_identity)
        if live is not None:
            # A deleted row holds no claim on its value, matching the
            # indexes an owning application builds over the marker.
            statement = statement.where(_live_predicate(table, live))
        with self._reading() as connection:
            return connection.execute(statement.limit(1)).first() is not None

    @scoped(writes=False)
    def peek_next_identity(self, entity: str) -> int:
        table = self.table(entity)
        primary_key = _primary_key(self.model.entity(entity))
        statement = select(func.max(table.c[primary_key]))
        with self._reading() as connection:
            current = connection.execute(statement).scalar_one_or_none()
        return int(current or 0) + 1

    def next_sequence_value(self, name: str) -> int:
        """Claim the next value of a named sequence, once.

        The increment and the read happen in one transaction, so the row lock
        the update takes is what serialises concurrent callers: each leaves
        with a different number. Committing immediately -- rather than holding
        with the claim until the caller's own write lands -- means an abandoned
        write leaves a gap. That is the accepted trade: a gap is a number
        nobody used, while a shared lock held across an unrelated write would
        serialise every create in the application.

        Except on SQLite inside a unit of work, where the claim joins the
        unit. SQLite admits one writer at a time, so a second connection
        would wait on the very transaction it serves -- and on an in-memory
        database, which shares one connection, its commit would end that
        transaction early. There the claim lands or rolls back with the unit
        (no gap), and holding it costs nothing: the unit already holds the
        only write lock there is.
        """

        table = self._sequence_table
        scope = self._active_scope() if self.engine.dialect.name == "sqlite" else None
        for _ in range(2):
            if scope is not None:
                claimed = self._increment_sequence(scope.connection, name)
                if claimed is not None:
                    return claimed
                try:
                    scope.connection.execute(insert(table).values(name=name, value=1))
                    return 1
                except IntegrityError:
                    continue
            with self.engine.begin() as connection:
                claimed = self._increment_sequence(connection, name)
                if claimed is not None:
                    return claimed
            try:
                with self.engine.begin() as connection:
                    connection.execute(insert(table).values(name=name, value=1))
                return 1
            except IntegrityError:
                # Another caller created the row first; take the update path.
                continue
        raise WriteIntegrityError("tide_sequence")

    def _increment_sequence(self, connection: Connection, name: str) -> int | None:
        """Raise a sequence by one and read it back; None when it has no row."""

        table = self._sequence_table
        claimed = connection.execute(
            update(table).where(table.c.name == name).values(value=table.c.value + 1)
        )
        if not claimed.rowcount:
            return None
        return int(
            connection.execute(
                select(table.c.value).where(table.c.name == name)
            ).scalar_one()
        )

    def reserve_sequence_value(self, name: str, value: int) -> int:
        """Raise this sequence's floor to ``value``, never lower it.

        `GREATEST` is not portable, so the raise is expressed as a `WHERE
        value < ?` on the update: a floor already past the requested one simply
        matches no rows. That matters because adoption code runs more than once
        -- a re-import, a retried migration step -- and lowering a floor would
        reissue numbers already handed out.
        """

        floor = int(value)
        table = self._sequence_table
        for _ in range(2):
            with self.engine.begin() as connection:
                connection.execute(
                    update(table)
                    .where(table.c.name == name, table.c.value < floor)
                    .values(value=floor)
                )
                current = connection.execute(
                    select(table.c.value).where(table.c.name == name)
                ).scalar_one_or_none()
                if current is not None:
                    return int(current)
            try:
                with self.engine.begin() as connection:
                    connection.execute(
                        insert(table).values(name=name, value=floor)
                    )
                return floor
            except IntegrityError:
                # Another caller created the row first; take the update path.
                continue
        raise WriteIntegrityError("tide_sequence")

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
        # Children are rows in their own table, so the database allocates their
        # keys; only the document-shaped adapter has to assign them itself.
        # The criteria are answered in SQL, collections and all, so the
        # read plan an adapter holding plain rows needs is not needed here.
        del collections, relationships
        expected_key = _primary_key(self.model.entity(entity))
        expected_version_field = _version_field(self.model.entity(entity))
        if primary_key != expected_key or version_field != expected_version_field:
            raise ValueError("repository write metadata does not match the compiled entity")
        try:
            with self._writing() as connection:
                stored = self._write_entity(
                    connection,
                    entity,
                    dict(values),
                    expected_version=expected_version,
                    is_new=is_new,
                    row_criteria=row_criteria,
                    criteria_parameters=criteria_parameters,
                    references=references,
                )
                if on_written is not None:
                    # Runs before the commit, so anything it writes on this
                    # connection lands with the record -- and its failure takes
                    # the record with it rather than leaving it unaccounted for.
                    on_written(connection, stored)
                return stored
        except IntegrityError as error:
            # Which constraint failed is asked, not parsed: the driver's message
            # is dialect-specific, but "is that identity taken now?" is a plain
            # query every backend answers the same way. The transaction has
            # rolled back, so this runs on a fresh connection and could in
            # principle miss a row deleted in between -- in which case the write
            # keeps the general error rather than claiming the wrong cause.
            #
            # Inside a unit of work there is no rolled-back transaction to ask
            # around: the scope's connection is still open and, on a backend
            # that aborts a transaction after a failed statement, the probe
            # would raise over the error it was sent to explain. The scope is
            # doomed either way, so it keeps the general error rather than
            # buying a subclass with a query that is not portable here.
            identity = values.get(primary_key)
            if (
                self._scope is None
                and is_new
                and identity is not None
                and self.exists(entity, identity)
            ):
                raise DuplicateIdentityError(entity, identity) from error
            raise WriteIntegrityError(entity) from error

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
        del collections, relationships
        removed: list[DeletedRecord] = []
        normalized = self.model.entity(entity)
        expected_key = _primary_key(normalized)
        expected_version_field = _version_field(normalized)
        if primary_key != expected_key or version_field != expected_version_field:
            raise ValueError("repository delete metadata does not match the compiled entity")
        table = self.table(entity)
        policy_predicates = tuple(
            translate_expression(
                policy,
                model=self.model,
                entity=normalized,
                columns=table.c,
                tables=self._tables,
                relationship_criteria=_model_read_criteria(self.model),
                parameters=criteria_parameters,
            )
            for policy in row_criteria
        )
        try:
            with self._writing() as connection:
                current = connection.execute(
                    select(
                        table.c[primary_key],
                        *((table.c[version_field],) if version_field else ()),
                    ).where(table.c[primary_key] == identity)
                ).first()
                if current is None:
                    raise NotFoundError(f"{entity} {identity!r} was not found")
                if policy_predicates and connection.execute(
                    select(table.c[primary_key]).where(
                        table.c[primary_key] == identity,
                        and_(*policy_predicates),
                    )
                ).first() is None:
                    raise RowPolicyMismatch
                actual_version = (
                    current._mapping[version_field] if version_field else None
                )
                if version_field and expected_version != actual_version:
                    raise ConcurrencyError(expected_version, actual_version)

                root_criteria = table.c[primary_key] == identity
                if policy_predicates:
                    root_criteria = root_criteria & and_(*policy_predicates)
                if version_field:
                    root_criteria = root_criteria & (
                        table.c[version_field] == expected_version
                    )
                self._delete_entity(
                    connection,
                    entity,
                    identity,
                    references=references,
                    visited=set(),
                    removed=removed,
                    root_criteria=root_criteria,
                    expected_version=expected_version,
                    soft_delete=soft_delete,
                )
                if on_deleted is not None:
                    # Before the commit, so whatever it writes goes with the
                    # rows that went -- and takes them back if it cannot.
                    on_deleted(connection, tuple(removed))
        except DeleteRestricted:
            raise
        except IntegrityError as error:
            raise DeleteRestricted(entity, identity) from error
        return tuple(removed)

    def dispose(self) -> None:
        self.engine.dispose()

    def _delete_entity(
        self,
        connection: Connection,
        entity: str,
        identity: Any,
        *,
        references: tuple[DeleteReference, ...],
        visited: set[tuple[str, Any]],
        removed: list[DeletedRecord],
        root_criteria: ColumnElement[bool] | None = None,
        expected_version: int | None = None,
        soft_delete: Mapping[str, SoftDeleteMarker] = NO_SOFT_DELETES,
    ) -> None:
        key = entity, identity
        if key in visited:
            return
        visited.add(key)
        for reference in references:
            if reference.target_entity != entity:
                continue
            source = self.table(reference.source_entity)
            referencing = source.c[reference.source_field] == identity
            source_marker = soft_delete.get(reference.source_entity)
            if source_marker is not None:
                # A referencer that is itself deleted neither restricts nor
                # cascades: it is already gone.
                referencing = referencing & _live_predicate(source, source_marker)
            related = tuple(
                connection.execute(
                    select(source.c[reference.source_primary_key]).where(
                        referencing
                    )
                ).scalars()
            )
            if not related:
                continue
            relationship = f"{reference.source_entity}.{reference.source_field}"
            if reference.on_delete == "restrict":
                raise DeleteRestricted(entity, identity, relationship)
            if reference.on_delete == "set_null":
                connection.execute(
                    update(source)
                    .where(referencing)
                    .values({reference.source_field: None})
                )
                continue
            for related_identity in related:
                self._delete_entity(
                    connection,
                    reference.source_entity,
                    related_identity,
                    references=references,
                    visited=visited,
                    removed=removed,
                    soft_delete=soft_delete,
                )

        normalized = self.model.entity(entity)
        table = self.table(entity)
        primary_key = _primary_key(normalized)
        criteria = (
            root_criteria
            if root_criteria is not None
            else table.c[primary_key] == identity
        )
        # Read the row before it goes, so the caller can audit what was lost.
        doomed = connection.execute(select(table).where(criteria)).mappings().first()
        marker = soft_delete.get(entity)
        if marker is None:
            result = connection.execute(delete(table).where(criteria))
        else:
            # The row stays: the marker is what the owning application
            # reads as "deleted", and the token moves as it would on a save.
            marked: dict[str, Any] = {marker.field: marker.deleted_value()}
            token = _version_field(normalized)
            if token:
                marked[token] = func.coalesce(table.c[token], 0) + 1
            result = connection.execute(
                update(table).where(criteria).values(marked)
            )
        if result.rowcount == 1:
            removed.append(
                DeletedRecord(
                    entity=entity,
                    identity=identity,
                    values=dict(doomed) if doomed is not None else {},
                )
            )
        if result.rowcount == 1 or root_criteria is None:
            return
        version_field = _version_field(normalized)
        current = connection.execute(
            select(
                table.c[primary_key],
                *((table.c[version_field],) if version_field else ()),
            ).where(table.c[primary_key] == identity)
        ).first()
        if current is None:
            raise NotFoundError(f"{entity} {identity!r} was not found")
        actual_version = current._mapping[version_field] if version_field else None
        if actual_version == expected_version:
            raise RowPolicyMismatch
        raise ConcurrencyError(expected_version, actual_version)

    def _write_entity(
        self,
        connection: Connection,
        entity_name: str,
        values: dict[str, Any],
        *,
        expected_version: int | None,
        is_new: bool,
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        references: tuple[DeleteReference, ...] = (),
    ) -> dict[str, Any]:
        entity = self.model.entity(entity_name)
        table = self.table(entity_name)
        primary_key = _primary_key(entity)
        version_field = _version_field(entity)
        scalar_values = _scalar_values(entity, values)

        if is_new:
            if scalar_values.get(primary_key) is None:
                scalar_values.pop(primary_key, None)
            if version_field:
                scalar_values[version_field] = 1
            result = connection.execute(insert(table).values(**scalar_values))
            if primary_key not in scalar_values:
                scalar_values[primary_key] = result.inserted_primary_key[0]
            identity = scalar_values[primary_key]
        else:
            identity = scalar_values.get(primary_key)
            if identity is None:
                raise ValueError(f"{entity_name} update requires {primary_key!r}")
            update_values = dict(scalar_values)
            update_values.pop(primary_key, None)
            criteria = table.c[primary_key] == identity
            policy_predicates = [
                translate_expression(
                    policy,
                    model=self.model,
                    entity=entity,
                    columns=table.c,
                    tables=self._tables,
                    relationship_criteria=_model_read_criteria(self.model),
                    parameters=criteria_parameters,
                )
                for policy in row_criteria
            ]
            if policy_predicates:
                criteria = criteria & and_(*policy_predicates)
            if version_field:
                criteria = criteria & (table.c[version_field] == expected_version)
                update_values[version_field] = int(expected_version or 0) + 1
            result = connection.execute(
                update(table).where(criteria).values(**update_values)
            )
            if result.rowcount != 1:
                current = connection.execute(
                    select(table.c[primary_key], *(
                        (table.c[version_field],) if version_field else ()
                    )).where(table.c[primary_key] == identity)
                ).first()
                if current is None:
                    raise NotFoundError(f"{entity_name} {identity!r} was not found")
                if policy_predicates and connection.execute(
                    select(table.c[primary_key]).where(
                        table.c[primary_key] == identity,
                        and_(*policy_predicates),
                    )
                ).first() is None:
                    raise RowPolicyMismatch
                actual = current._mapping[version_field] if version_field else None
                raise ConcurrencyError(expected_version, actual)

        for field_name, field in entity.fields.items():
            if field.metadata["type"] != "collection" or field_name not in values:
                continue
            self._sync_collection(
                connection,
                entity,
                field,
                identity,
                values.get(field_name) or [],
                references=references,
                criteria_parameters=criteria_parameters,
            )
        return self._get(connection, entity_name, identity)

    def _sync_collection(
        self,
        connection: Connection,
        parent: NormalizedEntity,
        collection: NormalizedField,
        parent_identity: Any,
        items: Iterable[Mapping[str, Any]],
        *,
        references: tuple[DeleteReference, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
    ) -> None:
        if collection.target_entity is None:
            return
        inverse_name = collection.metadata.get("inverse")
        if not inverse_name:
            raise ValueError(
                f"collection {parent.name}.{collection.name} requires an inverse reference"
            )
        target = self.model.entity(collection.target_entity)
        target_table = self.table(target.name)
        target_key = _primary_key(target)
        inverse_column = target_table.c[inverse_name]
        existing = set(
            connection.execute(
                select(target_table.c[target_key]).where(
                    inverse_column == parent_identity
                )
            ).scalars()
        )
        retained: set[Any] = set()
        for source in items:
            item = dict(source)
            item[inverse_name] = parent_identity
            identity = item.get(target_key)
            child_is_new = identity is None or identity not in existing
            stored = self._write_entity(
                connection,
                target.name,
                item,
                expected_version=(
                    item.get(_version_field(target)) if _version_field(target) else None
                ),
                is_new=child_is_new,
                criteria_parameters=criteria_parameters,
            )
            retained.add(stored[target_key])

        if collection.metadata.get("orphan_delete"):
            # The caller echoed the collection as it was hydrated -- under the
            # child's read policy -- so a drop can only be read off the rows
            # the caller could see. Diffing the echo against every stored
            # child counted each policy-hidden row as dropped and destroyed
            # it on an ordinary save. Insert-versus-update above still
            # decides on physical existence.
            visibility = [
                translate_expression(
                    policy,
                    model=self.model,
                    entity=target,
                    columns=target_table.c,
                    tables=self._tables,
                    relationship_criteria=_model_read_criteria(self.model),
                    parameters=criteria_parameters,
                )
                for policy in _model_read_criteria(self.model).get(target.name, ())
            ]
            visible = set(
                connection.execute(
                    select(target_table.c[target_key]).where(
                        inverse_column == parent_identity,
                        *visibility,
                    )
                ).scalars()
            )
            # Removing an orphan is a delete, so it runs the child's own
            # reference contract. A bulk statement would let a `restrict`
            # pointing at the row surface as the database's integrity error
            # instead of DeleteRestricted.
            for orphan in visible - retained:
                self._delete_entity(
                    connection,
                    target.name,
                    orphan,
                    references=references,
                    visited=set(),
                    removed=[],
                )

    def _get(
        self,
        connection: Connection,
        entity_name: str,
        identity: Any,
        *,
        row_criteria: tuple[str, ...] = (),
        criteria_parameters: Mapping[str, Any] = NO_PARAMETERS,
        relationships: RelationshipLoadPlan | None = None,
    ) -> dict[str, Any]:
        entity = self.model.entity(entity_name)
        table = self.table(entity_name)
        primary_key = _primary_key(entity)
        predicates = [table.c[primary_key] == identity]
        predicates.extend(
            translate_expression(
                criteria,
                model=self.model,
                entity=entity,
                columns=table.c,
                tables=self._tables,
                relationship_criteria=_plan_relationship_criteria(relationships),
                parameters=criteria_parameters,
                policy_stack=_plan_policy_stack(entity_name, relationships),
            )
            for criteria in row_criteria
        )
        row = connection.execute(
            select(table).where(and_(*predicates))
        ).mappings().first()
        if row is None:
            if row_criteria and connection.execute(
                select(table.c[primary_key]).where(table.c[primary_key] == identity)
            ).first() is not None:
                raise RowPolicyMismatch
            raise NotFoundError(f"{entity_name} {identity!r} was not found")
        return self._hydrate_many(
            connection,
            entity_name,
            [_stored_values(entity, table.c, row)],
            relationships=relationships,
        )[0]

    def _hydrate_many(
        self,
        connection: Connection,
        entity_name: str,
        records: list[dict[str, Any]],
        *,
        relationships: RelationshipLoadPlan | None = None,
        depth: int = 0,
    ) -> list[dict[str, Any]]:
        """Fill the collections of ``records``, a level at a time.

        One statement per collection per ``BATCH_IDENTITY_LIMIT`` parents --
        never one per row -- and then one descent over every child of that
        level, so nested collections batch the same way. ``records`` are
        stored values keyed by field name; they are filled in place and
        returned.

        Without a plan a record gets what it owns. An associated collection
        is not part of the record, so it is read only when the plan names
        it, and is otherwise absent rather than an empty list that would
        claim there are no rows.
        """

        if not records:
            return records
        entity = self.model.entity(entity_name)
        primary_key = _primary_key(entity)
        for field_name, field in entity.fields.items():
            if field.metadata["type"] != "collection" or field.target_entity is None:
                continue
            load = (
                relationships.for_field(entity_name, field_name)
                if relationships is not None
                else None
            )
            if load is None and not collection_is_owned(field):
                continue
            if (relationships is not None and load is None) or not field.metadata.get(
                "inverse"
            ):
                for record in records:
                    record[field_name] = []
                continue
            if load is not None and load.target_entity != field.target_entity:
                raise ValueError(
                    f"relationship load target for {entity_name}.{field_name!r} "
                    "does not match the model"
                )
            children = self._load_children(
                connection,
                entity_name,
                field_name,
                [record[primary_key] for record in records],
                relationships=relationships,
                depth=depth,
            )
            for record in records:
                record[field_name] = children.get(record[primary_key], [])
        return records

    def _load_children(
        self,
        connection: Connection,
        entity_name: str,
        field_name: str,
        parents: list[Any],
        *,
        relationships: RelationshipLoadPlan | None,
        depth: int,
    ) -> dict[Any, list[dict[str, Any]]]:
        """Read one collection for many parents, grouped by parent.

        Each parent's rows keep the declared ``order_by`` and then the
        primary key, and keep their reference to the parent: a row that is
        part of a record names it, and a rule on the row reads it there.
        """

        field = self.model.entity(entity_name).field(field_name)
        relationship = f"{entity_name}.{field_name}"
        inverse_name = str(field.metadata["inverse"])
        target = self.model.entity(str(field.target_entity))
        target_table = self.table(target.name)
        inverse = target_table.c[inverse_name]
        predicates = (
            []
            if relationships is None
            else [
                translate_expression(
                    criteria,
                    model=self.model,
                    entity=target,
                    columns=target_table.c,
                    tables=self._tables,
                    relationship_criteria=_plan_relationship_criteria(relationships),
                    parameters=relationships.criteria_parameters,
                )
                for criteria in relationships.criteria_for_entity(target.name)
            ]
        )
        order_by = field.metadata.get("order_by")
        ordering = [target_table.c[order_by]] if order_by else []
        ordering.append(target_table.c[_primary_key(target)])
        children: list[dict[str, Any]] = []
        for start in range(0, len(parents), BATCH_IDENTITY_LIMIT):
            selected = and_(
                inverse.in_(parents[start : start + BATCH_IDENTITY_LIMIT]),
                *predicates,
            )
            if relationships is not None and depth >= relationships.max_depth:
                if (
                    connection.execute(select(inverse).where(selected).limit(1)).first()
                    is not None
                ):
                    raise RelationshipExpansionLimit(relationship, "depth")
                continue
            columns: Mapping[str, Any]
            if relationships is None:
                statement = select(target_table).where(selected).order_by(*ordering)
                columns = target_table.c
            else:
                # The cap stays per parent and inside the statement: a parent
                # past it costs max_items + 1 rows before it is refused,
                # never every row it has.
                ranked = (
                    select(
                        target_table,
                        func.row_number()
                        .over(partition_by=inverse, order_by=ordering)
                        .label(_RANK),
                    )
                    .where(selected)
                    .subquery()
                )
                statement = (
                    select(ranked)
                    .where(ranked.c[_RANK] <= relationships.max_items + 1)
                    .order_by(ranked.c[_RANK])
                )
                columns = {
                    name: ranked.corresponding_column(column)
                    for name, column in target_table.c.items()
                }
            batch = [
                _stored_values(target, columns, row)
                for row in connection.execute(statement).mappings()
            ]
            if relationships is not None and any(
                count > relationships.max_items
                for count in Counter(child[inverse_name] for child in batch).values()
            ):
                raise RelationshipExpansionLimit(relationship, "item")
            children.extend(batch)
        self._hydrate_many(
            connection,
            target.name,
            children,
            relationships=relationships,
            depth=depth + 1,
        )
        grouped: dict[Any, list[dict[str, Any]]] = {}
        for child in children:
            grouped.setdefault(child[inverse_name], []).append(child)
        return grouped

_RANK = "__tide_rank"
"""The label a batched collection read ranks each parent's rows under."""


def _stored_values(
    entity: NormalizedEntity, columns: Mapping[str, Any], row: Mapping[Any, Any]
) -> dict[str, Any]:
    """Return a row's stored fields keyed by field name."""

    return {
        name: row[columns[name]]
        for name, field in entity.fields.items()
        if _is_persisted(field)
    }

def _create_engine(url: str | URL) -> Engine:
    parsed = make_url(url)
    options: dict[str, Any] = {"future": True}
    if parsed.get_backend_name() == "sqlite" and parsed.database in {
        None,
        "",
        ":memory:",
    }:
        options.update(
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    elif parsed.get_backend_name() == "mssql":
        options["pool_pre_ping"] = True
    try:
        return create_engine(url, **options)
    except ModuleNotFoundError as error:
        if parsed.get_backend_name() == "mssql" and error.name == "pyodbc":
            raise DatabaseDriverError(
                "SQL Server requires the optional 'sqlserver' dependency and "
                "Microsoft ODBC Driver 17 or later; install "
                "tide-framework[sqlserver]"
            ) from error
        raise


def _enable_sqlite_foreign_keys(engine: Engine) -> None:
    if engine.dialect.name != "sqlite":
        return

    @event.listens_for(engine, "connect")
    def _set_foreign_keys(dbapi_connection: Any, _: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()


def _build_tables(
    model: ApplicationModel,
    metadata: MetaData,
    *,
    dialect_name: str,
) -> dict[str, Table]:
    tables: dict[str, Table] = {}
    physical_names: set[tuple[str | None, str]] = set()
    for entity_name, entity in model.entities.items():
        storage = entity.metadata.get("storage") or {}
        table_name = storage.get("table") or _managed_table_name(entity_name)
        schema = storage.get("schema")
        physical_name = (schema, table_name)
        if physical_name in physical_names:
            raise ValueError(f"multiple entities map to {_qualified_name(schema, table_name)}")
        physical_names.add(physical_name)

        marker = soft_delete_marker(entity)
        columns = [
            _build_column(
                model,
                field,
                filtered_unique=_requires_filtered_unique(field, dialect_name)
                or _is_live_unique(field, marker),
            )
            for field in entity.fields.values()
            if _is_persisted(field)
        ]
        table = Table(table_name, metadata, *columns, schema=schema)
        for field in entity.fields.values():
            if not _is_persisted(field):
                continue
            column = table.c[field.name]
            not_null = _requires_filtered_unique(field, dialect_name)
            if marker is not None and _is_live_unique(field, marker):
                # A deleted row holds no claim on its value, so the index
                # covers live rows only -- what an owning application gets
                # by putting the marker in its own unique indexes.
                live = _live_predicate(table, marker)
                Index(
                    f"ux_{table_name}_{column.name}_live"[:128],
                    column,
                    unique=True,
                    sqlite_where=live,
                    mssql_where=(column.is_not(None) & live) if not_null else live,
                )
            elif not_null:
                Index(
                    _filtered_unique_index_name(table_name, column.name),
                    column,
                    unique=True,
                    mssql_where=column.is_not(None),
                )
        tables[entity_name] = table
    return tables


def _build_column(
    model: ApplicationModel,
    field: NormalizedField,
    *,
    filtered_unique: bool = False,
) -> Column[Any]:
    data_type = _sql_type(model, field)
    arguments: list[Any] = []
    if field.metadata["type"] == "reference" and field.target_entity:
        target = model.entity(field.target_entity)
        target_key = target.field(_primary_key(target))
        target_storage = target.metadata.get("storage") or {}
        target_table = target_storage.get("table") or _managed_table_name(target.name)
        target_schema = target_storage.get("schema")
        target_column = _column_name(target_key)
        arguments.append(
            ForeignKey(
                _qualified_name(target_schema, target_table, target_column),
                ondelete=_sql_on_delete(field.metadata.get("on_delete")),
                link_to_name=True,
            )
        )
    return Column(
        _column_name(field),
        data_type,
        *arguments,
        key=field.name,
        primary_key=bool(field.metadata.get("primary_key")),
        nullable=not bool(field.metadata.get("required") or field.metadata.get("primary_key")),
        unique=bool(field.metadata.get("unique")) and not filtered_unique,
    )


def _requires_filtered_unique(field: NormalizedField, dialect_name: str) -> bool:
    return bool(
        dialect_name == "mssql"
        and field.metadata.get("unique")
        and not field.metadata.get("required")
        and not field.metadata.get("primary_key")
    )


def _is_live_unique(field: NormalizedField, marker: SoftDeleteMarker | None) -> bool:
    return bool(
        marker is not None
        and field.metadata.get("unique")
        and not field.metadata.get("primary_key")
    )


def _filtered_unique_index_name(table_name: str, column_name: str) -> str:
    return f"ux_{table_name}_{column_name}_not_null"[:128]


def _sql_type(model: ApplicationModel, field: NormalizedField) -> TypeEngine[Any]:
    metadata = field.metadata
    field_type = metadata["type"]
    if field_type == "reference" and field.target_entity:
        target = model.entity(field.target_entity)
        return _sql_type(model, target.field(_primary_key(target)))
    if field_type == "integer":
        return Integer()
    if field_type == "decimal":
        precision = metadata.get("precision")
        scale = metadata.get("scale")
        return Numeric(precision=precision, scale=scale, asdecimal=True)
    if field_type == "boolean":
        return Boolean()
    if field_type == "date":
        return Date()
    if field_type == "datetime":
        return DateTime(timezone=True)
    if field_type == "time":
        if metadata.get("stored_as") == "seconds":
            return SecondsTime()
        # Named for SQL Server: the generic type renders as DATETIME for a
        # dialect that has not yet learned its server's version.
        return Time().with_variant(mssql.TIME(), "mssql")
    if field_type == "duration":
        # Seconds everywhere: SQL Server has no interval, and the emulated
        # one is a datetime offset from the epoch.
        return SecondsDuration()
    if field_type == "uuid":
        # UNIQUEIDENTIFIER on SQL Server, CHAR(32) on SQLite: one declared type
        # reaching both supported dialects is the point of having it.
        return Uuid()
    if field_type == "choice":
        length = metadata.get("length") or max(
            (len(choice) for choice in metadata.get("choices", ())), default=255
        )
        return Unicode(length)
    if field_type == "file":
        # An attachment key: `str(uuid4())`, always 36 ASCII characters. A
        # plain `String` rather than `Uuid()` because nothing compares it as
        # a UUID -- it is a store key the row carries, and a fixed narrow
        # column is what a legacy varchar could one day be mapped onto.
        return String(36)
    return Unicode(metadata.get("length") or 255)


def _scalar_values(entity: NormalizedEntity, values: Mapping[str, Any]) -> dict[str, Any]:
    return {
        field_name: value
        for field_name, value in values.items()
        if field_name in entity.fields and _is_persisted(entity.fields[field_name])
    }


def _sort_label(index: int) -> str:
    return f"tide_sort_{index}"


def _filter_predicate(
    entity: NormalizedEntity,
    table: Table,
    condition: FilterCondition,
    resolve: Any = None,
) -> ColumnElement[bool]:
    column = (
        resolve(condition.field)
        if resolve is not None
        else table.c.get(condition.field)
    )
    if column is None:
        raise QueryTranslationError(
            f"field {entity.name}.{condition.field} is not stored and cannot be filtered in SQL"
        )
    value = condition.value
    if condition.operator == "eq":
        return column.is_(None) if value is None else column == value
    if condition.operator == "ne":
        return column.is_not(None) if value is None else column != value
    if condition.operator == "lt":
        return column < value
    if condition.operator == "lte":
        return column <= value
    if condition.operator == "gt":
        return column > value
    if condition.operator == "gte":
        return column >= value
    if condition.operator == "contains":
        # autoescape keeps `%`, `_` (and `[` on SQL Server) literal, which
        # is what the shared matches_condition has always done in Python.
        return column.contains(value, autoescape=True)
    if condition.operator == "icontains":
        return func.lower(column).contains(value.casefold(), autoescape=True)
    if condition.operator == "in":
        chosen = tuple(value)
        present = tuple(item for item in chosen if item is not None)
        branches: list[ColumnElement[bool]] = []
        if present:
            branches.append(column.in_(present))
        if len(present) != len(chosen):
            # SQL's IN never matches NULL, and the blank entry in a column
            # filter means exactly "rows where this is empty".
            branches.append(column.is_(None))
        return branches[0] if len(branches) == 1 else or_(*branches)
    raise ValueError(f"unsupported filter operator {condition.operator!r}")


def _cursor_predicate(
    table: Table,
    sort_fields: tuple[SortField, ...],
    boundary: tuple[Any, ...],
    resolve: Any = None,
) -> ColumnElement[bool]:
    prefix: list[ColumnElement[bool]] = []
    branches: list[ColumnElement[bool]] = []
    for sort, boundary_value in zip(sort_fields, boundary):
        column = (
            resolve(sort.field) if resolve is not None else table.c.get(sort.field)
        )
        if column is None:
            raise QueryTranslationError(
                f"field {table.name}.{sort.field} is not stored and cannot be paged in SQL"
            )
        null_rank = _sort_null_rank(column, sort.descending)
        boundary_rank = _cursor_null_rank(boundary_value, sort.descending)
        branches.append(and_(*prefix, null_rank > boundary_rank))
        prefix.append(null_rank == boundary_rank)
        if boundary_value is None:
            prefix.append(column.is_(None))
            continue
        if isinstance(boundary_value, bool):
            # A bare True is a constant to SQLAlchemy, and a constant may
            # only be tested for equality; as a bound value it orders.
            boundary_value = literal(boundary_value)
        comparison = (
            column < boundary_value
            if sort.descending
            else column > boundary_value
        )
        branches.append(and_(*prefix, comparison))
        prefix.append(column == boundary_value)
    return or_(*branches)


def _sort_null_rank(
    column: ColumnElement[Any],
    descending: bool,
) -> ColumnElement[int]:
    return case(
        (column.is_(None), 0 if descending else 1),
        else_=1 if descending else 0,
    )


def _cursor_null_rank(value: Any, descending: bool) -> int:
    if descending:
        return 0 if value is None else 1
    return 1 if value is None else 0


def _plan_policy_stack(
    entity: str, plan: RelationshipLoadPlan | None
) -> frozenset[str] | None:
    """Where the root's criteria start: inside the caller's, if it is answering some."""

    if plan is None or not plan.policy_stack:
        return None
    return plan.policy_stack | {entity}


def _plan_relationship_criteria(
    plan: RelationshipLoadPlan | None,
) -> dict[str, tuple[str, ...]]:
    if plan is None:
        return {}
    return dict(plan.entity_criteria)


class SecondsTime(TypeDecorator[time]):
    """A wall-clock time held as seconds since midnight in a float column."""

    impl = Float
    cache_ok = True

    def process_bind_param(self, value: time | None, dialect: Any) -> float | None:
        return None if value is None else seconds_from_time(value)

    def process_result_value(self, value: Any, dialect: Any) -> time | None:
        return None if value is None else time_from_seconds(float(value))


class SecondsDuration(TypeDecorator[timedelta]):
    """A length of time held as a float of seconds, as XPO holds a TimeSpan."""

    impl = Float
    cache_ok = True

    def process_bind_param(
        self, value: timedelta | None, dialect: Any
    ) -> float | None:
        return None if value is None else value.total_seconds()

    def process_result_value(self, value: Any, dialect: Any) -> timedelta | None:
        return None if value is None else timedelta(seconds=float(value))


def _live_predicate(table: Table, marker: SoftDeleteMarker) -> ColumnElement[bool]:
    """The SQL spelling of `SoftDeleteMarker.is_live`."""

    column = table.c[marker.field]
    if marker.kind == "boolean":
        return or_(column.is_(None), column == false())
    return column.is_(None)


def _model_read_criteria(
    model: ApplicationModel,
) -> dict[str, tuple[str, ...]]:
    return {
        entity_name: tuple(
            str(policy["criteria"])
            for policy in model.row_policies
            if policy["entity"] == entity_name and "read" in policy["operations"]
        )
        for entity_name in model.entities
    }


def _is_persisted(field: NormalizedField) -> bool:
    if field.metadata["type"] == "collection":
        return False
    computed = field.metadata.get("computed")
    return not computed or computed.get("materialization") != "virtual"


def _column_name(field: NormalizedField) -> str:
    if field.metadata["type"] == "reference":
        return str(field.metadata.get("storage") or f"{field.name}_id")
    return str(field.metadata.get("column") or field.name)


def _primary_key(entity: NormalizedEntity) -> str:
    return entity.primary_key.name


def _version_field(entity: NormalizedEntity) -> str | None:
    field = entity.version_field
    return None if field is None else field.name


def _qualified_name(schema: str | None, table: str, column: str | None = None) -> str:
    parts = [part for part in (schema, table, column) if part]
    return ".".join(parts)


def _managed_table_name(entity_name: str) -> str:
    return "_".join(
        re.sub(r"(?<!^)(?=[A-Z])", "_", part).lower()
        for part in entity_name.split(".")
    )


def _sql_on_delete(value: Any) -> str:
    action = str(value or "restrict").lower()
    return {
        "restrict": "NO ACTION",
        "cascade": "CASCADE",
        "set_null": "SET NULL",
    }[action]


def _has_default(column: Mapping[str, Any]) -> bool:
    return any(
        column.get(name) is not None
        for name in ("default", "computed", "identity")
    ) or bool(column.get("autoincrement"))


# SQL Server money columns are decimals with a capacity the type object does
# not carry: reflection yields a MONEY with no precision and no scale, so the
# ordinary numeric checks can neither recognise it nor measure it. Stating the
# fixed capacities once lets both checks below judge a money column exactly as
# they judge any other decimal, rather than each learning about it separately.
_FIXED_CAPACITY_TYPES: tuple[tuple[type[TypeEngine[Any]], int, int], ...] = (
    (mssql.MONEY, 19, 4),
    (mssql.SMALLMONEY, 10, 4),
)


def _as_comparable(actual: TypeEngine[Any]) -> TypeEngine[Any]:
    """Restate a vendor type as the general type whose capacity it matches."""

    for vendor_type, precision, scale in _FIXED_CAPACITY_TYPES:
        if isinstance(actual, vendor_type):
            return Numeric(precision=precision, scale=scale)
    return actual


def _types_compatible(
    expected: TypeEngine[Any], actual: TypeEngine[Any], dialect: str
) -> bool:
    actual = _as_comparable(actual)
    if isinstance(expected, String):
        return isinstance(actual, String)
    if isinstance(expected, Numeric):
        return isinstance(actual, Numeric)
    if isinstance(expected, Boolean):
        return isinstance(actual, Boolean) or (
            dialect == "sqlite" and isinstance(actual, Integer)
        )
    if isinstance(expected, DateTime):
        return isinstance(actual, DateTime)
    if isinstance(expected, Date):
        return isinstance(actual, Date) and not isinstance(actual, DateTime)
    if isinstance(expected, Integer):
        return isinstance(actual, Integer) and not isinstance(actual, Boolean)
    with suppress(AttributeError):
        return expected._type_affinity is actual._type_affinity
    return type(expected) is type(actual)


def _type_capacity_issue(
    expected: TypeEngine[Any], actual: TypeEngine[Any]
) -> str | None:
    actual = _as_comparable(actual)
    if isinstance(expected, String) and isinstance(actual, String):
        if expected.length and actual.length and actual.length < expected.length:
            return (
                f"database length {actual.length} is smaller than required "
                f"length {expected.length}"
            )
    if isinstance(expected, Numeric) and isinstance(actual, Numeric):
        if expected.precision and actual.precision and actual.precision < expected.precision:
            return (
                f"database precision {actual.precision} is smaller than required "
                f"precision {expected.precision}"
            )
        if expected.scale is not None and actual.scale is not None and actual.scale < expected.scale:
            return (
                f"database scale {actual.scale} is smaller than required scale {expected.scale}"
            )
    return None
