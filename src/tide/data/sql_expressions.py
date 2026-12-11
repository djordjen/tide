"""Translate validated TIDE record expressions into SQLAlchemy clauses."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import operator
import re
from typing import Any, Mapping

from sqlalchemy import (
    Date,
    Numeric,
    String,
    Unicode,
    and_,
    case,
    cast,
    exists,
    extract,
    false,
    func,
    literal,
    not_,
    or_,
    select,
    true,
)
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.elements import Case, ColumnElement
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.selectable import FromClause, ScalarSelect

from tide.compiler.normalized import (
    ApplicationModel,
    NormalizedEntity,
    NormalizedField,
)
from tide.runtime.errors import TideRuntimeError

PARAMETER_PATTERN = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")


class QueryTranslationError(TideRuntimeError):
    code = "query_not_translatable"


class _TideCurrentDate(FunctionElement[date]):
    type = Date()
    inherit_cache = True


@compiles(_TideCurrentDate)
def _compile_current_date_default(
    _element: _TideCurrentDate,
    _compiler: Any,
    **_kwargs: Any,
) -> str:
    return "CURRENT_DATE"


@compiles(_TideCurrentDate, "mssql")
def _compile_current_date_mssql(
    _element: _TideCurrentDate,
    _compiler: Any,
    **_kwargs: Any,
) -> str:
    return "CAST(GETDATE() AS DATE)"


class _TideAddDays(FunctionElement[date]):
    """`add_days(date, days)`: the date that many days later."""

    type = Date()
    inherit_cache = True


@compiles(_TideAddDays)
def _compile_add_days_default(element: _TideAddDays, compiler: Any, **kwargs: Any) -> str:
    day, days = (compiler.process(clause, **kwargs) for clause in element.clauses)
    return f"date({day}, CAST({days} AS TEXT) || ' days')"


@compiles(_TideAddDays, "mssql")
def _compile_add_days_mssql(element: _TideAddDays, compiler: Any, **kwargs: Any) -> str:
    day, days = (compiler.process(clause, **kwargs) for clause in element.clauses)
    return f"DATEADD(day, {days}, {day})"


class _TideToDate(FunctionElement[date]):
    """`to_date(value)`: the calendar day of a datetime."""

    type = Date()
    inherit_cache = True


@compiles(_TideToDate)
def _compile_to_date_default(element: _TideToDate, compiler: Any, **kwargs: Any) -> str:
    (value,) = (compiler.process(clause, **kwargs) for clause in element.clauses)
    return f"date({value})"


@compiles(_TideToDate, "mssql")
def _compile_to_date_mssql(element: _TideToDate, compiler: Any, **kwargs: Any) -> str:
    (value,) = (compiler.process(clause, **kwargs) for clause in element.clauses)
    return f"CAST({value} AS DATE)"


class _TideStartOfWeek(FunctionElement[date]):
    """`start_of_week(date)`: the Monday on or before it."""

    type = Date()
    inherit_cache = True


@compiles(_TideStartOfWeek)
def _compile_start_of_week_default(
    element: _TideStartOfWeek, compiler: Any, **kwargs: Any
) -> str:
    (day,) = (compiler.process(clause, **kwargs) for clause in element.clauses)
    # `weekday 0` moves forward to Sunday (staying put on one), and the
    # Monday of that week is six days before it.
    return f"date({day}, 'weekday 0', '-6 days')"


@compiles(_TideStartOfWeek, "mssql")
def _compile_start_of_week_mssql(
    element: _TideStartOfWeek, compiler: Any, **kwargs: Any
) -> str:
    (day,) = (compiler.process(clause, **kwargs) for clause in element.clauses)
    # Days since 1900-01-01, a Monday: the answer does not depend on the
    # session's DATEFIRST the way DATEPART(weekday, ...) does.
    since_monday = f"((DATEDIFF(day, '19000101', {day}) % 7) + 7) % 7"
    return f"DATEADD(day, -({since_monday}), {day})"


class _TideRight(FunctionElement[str]):
    """The last `count` characters of a text."""

    type = Unicode()
    inherit_cache = True


@compiles(_TideRight)
def _compile_right_default(element: _TideRight, compiler: Any, **kwargs: Any) -> str:
    value, count = (compiler.process(clause, **kwargs) for clause in element.clauses)
    return f"substr({value}, -({count}))"


@compiles(_TideRight, "mssql")
def _compile_right_mssql(element: _TideRight, compiler: Any, **kwargs: Any) -> str:
    value, count = (compiler.process(clause, **kwargs) for clause in element.clauses)
    return f"RIGHT({value}, {count})"


def translate_expression(
    expression: str,
    *,
    model: ApplicationModel,
    entity: NormalizedEntity,
    columns: Mapping[str, ColumnElement[Any]],
    tables: Mapping[str, FromClause] | None = None,
    parameters: Mapping[str, Any] | None = None,
    relationship_criteria: Mapping[str, tuple[str, ...]] | None = None,
    policy_stack: frozenset[str] | None = None,
    _alias_prefix: str = "tide_rel",
) -> ColumnElement[bool]:
    """A boolean expression as a predicate a WHERE clause can hold.

    ``policy_stack`` names the entities whose criteria are already being
    answered: a walk into one of them reads the row as stored. It starts
    with ``entity`` when not given.
    """

    result = _translate(
        expression,
        model=model,
        entity=entity,
        columns=columns,
        tables=tables,
        parameters=parameters,
        relationship_criteria=relationship_criteria,
        policy_stack=policy_stack,
        alias_prefix=_alias_prefix,
    )
    if not isinstance(result, ColumnElement):
        raise QueryTranslationError(
            f"row criteria {expression!r} did not produce a SQL predicate"
        )
    return _truth(result)


def translate_value(
    expression: str,
    *,
    model: ApplicationModel,
    entity: NormalizedEntity,
    columns: Mapping[str, ColumnElement[Any]],
    tables: Mapping[str, FromClause] | None = None,
    parameters: Mapping[str, Any] | None = None,
    relationship_criteria: Mapping[str, tuple[str, ...]] | None = None,
) -> ColumnElement[Any]:
    """An expression as a value: something to order by, compare or select.

    What a query names when it sorts or filters by a calculated field. A
    yes/no comes back as a value rather than a predicate, because SQL
    Server keeps the two apart and only a value can be ordered by.
    """

    result = _translate(
        expression,
        model=model,
        entity=entity,
        columns=columns,
        tables=tables,
        parameters=parameters,
        relationship_criteria=relationship_criteria,
        policy_stack=None,
        alias_prefix="tide_rel",
    )
    if isinstance(result, _CollectionSQL):
        raise QueryTranslationError(
            f"collection path {result.path!r} is not one value"
        )
    return result if isinstance(result, ColumnElement) else literal(result)


def _translate(
    expression: str,
    *,
    model: ApplicationModel,
    entity: NormalizedEntity,
    columns: Mapping[str, ColumnElement[Any]],
    tables: Mapping[str, FromClause] | None,
    parameters: Mapping[str, Any] | None,
    relationship_criteria: Mapping[str, tuple[str, ...]] | None,
    policy_stack: frozenset[str] | None,
    alias_prefix: str,
    calculating: frozenset[tuple[str, str]] = frozenset(),
) -> Any:
    rewritten = PARAMETER_PATTERN.sub(r"__tide_parameter_\1", expression)
    try:
        tree = ast.parse(rewritten, mode="eval")
    except SyntaxError as error:
        raise QueryTranslationError(
            f"invalid expression syntax: {error.msg}"
        ) from error
    translator = _SQLExpressionTranslator(
        source=rewritten,
        model=model,
        entity=entity,
        columns=columns,
        tables=tables,
        parameters=parameters or {},
        relationship_criteria=relationship_criteria or {},
        policy_stack=policy_stack or frozenset({entity.name}),
        alias_prefix=alias_prefix,
        calculating=calculating,
    )
    return translator.visit(tree)


def _truth(value: Any) -> Any:
    """A yes/no *value* as the predicate a boolean context needs.

    A conditional's answer and a value read through a reference are
    values; SQL Server will not take one where it wants a condition.
    """

    if isinstance(value, (Case, ScalarSelect)):
        return value == true()
    return value


@dataclass(frozen=True, slots=True)
class _CollectionSQL:
    value: ColumnElement[Any] | None
    from_clauses: tuple[FromClause, ...]
    predicates: tuple[ColumnElement[bool], ...]
    root: FromClause
    path: str


class _SQLExpressionTranslator(ast.NodeVisitor):
    def __init__(
        self,
        *,
        source: str,
        model: ApplicationModel,
        entity: NormalizedEntity,
        columns: Mapping[str, ColumnElement[Any]],
        tables: Mapping[str, FromClause] | None,
        parameters: Mapping[str, Any],
        relationship_criteria: Mapping[str, tuple[str, ...]],
        policy_stack: frozenset[str],
        alias_prefix: str,
        calculating: frozenset[tuple[str, str]] = frozenset(),
    ) -> None:
        self.calculating = calculating
        self.source = source
        self.model = model
        self.entity = entity
        self.columns = columns
        self.tables = tables
        self.parameters = parameters
        self.relationship_criteria = relationship_criteria
        self.policy_stack = policy_stack
        self.alias_prefix = alias_prefix
        self._relationship_index = 0

    def generic_visit(self, node: ast.AST) -> Any:
        raise QueryTranslationError(
            f"{type(node).__name__} cannot be translated to SQL"
        )

    def visit_Expression(self, node: ast.Expression) -> Any:
        return self.visit(node.body)

    def visit_Constant(self, node: ast.Constant) -> Any:
        # `true`, `false` and `null` are names (`visit_Name`); the compiler
        # refuses Python's `True`, `False` and `None`.
        if isinstance(node.value, float):
            literal = ast.get_source_segment(self.source, node)
            if literal is None:
                raise QueryTranslationError("decimal literal source is unavailable")
            try:
                return Decimal(literal.replace("_", ""))
            except InvalidOperation as error:
                raise QueryTranslationError(
                    f"invalid decimal literal {literal!r}"
                ) from error
        return node.value

    def visit_Name(self, node: ast.Name) -> Any:
        if node.id.startswith("__tide_parameter_"):
            parameter = node.id.removeprefix("__tide_parameter_")
            if parameter not in self.parameters:
                raise QueryTranslationError(f"unknown SQL parameter ${parameter}")
            return self.parameters[parameter]
        if node.id == "true":
            return true()
        if node.id == "false":
            return false()
        if node.id == "null":
            return None
        if node.id not in self.entity.fields:
            raise QueryTranslationError(f"unknown field {node.id!r}")
        return self._resolve_path((node.id,))

    def visit_Attribute(self, node: ast.Attribute) -> Any:
        parts = _attribute_parts(node)
        if not parts:
            raise QueryTranslationError("invalid relationship path")
        if parts[0] == "__tide_parameter_this":
            # A value of the record a picker chooses for, bound by the
            # caller like any parameter.
            key = ".".join(("this", *parts[1:]))
            if key not in self.parameters:
                raise QueryTranslationError(f"unknown SQL parameter ${key}")
            return self.parameters[key]
        return self._resolve_path(parts)

    def visit_BinOp(self, node: ast.BinOp) -> Any:
        left = self._scalar(self.visit(node.left), "binary operator")
        right = self._scalar(self.visit(node.right), "binary operator")
        operations = {
            ast.Add: operator.add,
            ast.Sub: operator.sub,
            ast.Mult: operator.mul,
            ast.Div: operator.truediv,
            ast.Mod: operator.mod,
        }
        operation = operations.get(type(node.op))
        if operation is None:
            raise QueryTranslationError(
                f"operator {type(node.op).__name__} cannot be translated to SQL"
            )
        return operation(left, right)

    def visit_BoolOp(self, node: ast.BoolOp) -> Any:
        # A yes/no value among these needs no help: SQLAlchemy compares it
        # for a dialect that keeps values and conditions apart.
        values = [
            self._scalar(self.visit(value), "boolean operator")
            for value in node.values
        ]
        if isinstance(node.op, ast.And):
            return and_(*values)
        if isinstance(node.op, ast.Or):
            return or_(*values)
        raise QueryTranslationError(
            f"boolean operator {type(node.op).__name__} cannot be translated to SQL"
        )

    def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
        value = self._scalar(self.visit(node.operand), "unary operator")
        if isinstance(node.op, ast.Not):
            return not_(_truth(value))
        if isinstance(node.op, ast.USub):
            return -value
        if isinstance(node.op, ast.UAdd):
            return +value
        raise QueryTranslationError(
            f"unary operator {type(node.op).__name__} cannot be translated to SQL"
        )

    def visit_Compare(self, node: ast.Compare) -> Any:
        comparisons = []
        left = self._scalar(self.visit(node.left), "comparison")
        for comparison, comparator in zip(node.ops, node.comparators):
            right = self._scalar(self.visit(comparator), "comparison")
            if isinstance(comparison, ast.Eq):
                if right is None and isinstance(left, ColumnElement):
                    result = left.is_(None)
                elif left is None and isinstance(right, ColumnElement):
                    result = right.is_(None)
                else:
                    result = left == right
            elif isinstance(comparison, ast.NotEq):
                if right is None and isinstance(left, ColumnElement):
                    result = left.is_not(None)
                elif left is None and isinstance(right, ColumnElement):
                    result = right.is_not(None)
                else:
                    result = left != right
            elif isinstance(comparison, ast.Lt):
                result = left < right
            elif isinstance(comparison, ast.LtE):
                result = left <= right
            elif isinstance(comparison, ast.Gt):
                result = left > right
            elif isinstance(comparison, ast.GtE):
                result = left >= right
            else:
                raise QueryTranslationError(
                    f"comparison {type(comparison).__name__} cannot be translated to SQL"
                )
            comparisons.append(result)
            left = right
        return and_(*comparisons)

    def visit_Call(self, node: ast.Call) -> Any:
        if not isinstance(node.func, ast.Name):
            raise QueryTranslationError("only named TIDE functions can be translated")
        if node.keywords:
            raise QueryTranslationError("keyword arguments cannot be translated to SQL")
        name = node.func.id
        if name == "any" and len(node.args) == 2:
            return self._filtered_any(node)
        arguments = [self.visit(argument) for argument in node.args]
        if name == "today" and not arguments:
            return _TideCurrentDate()
        if name == "iif" and len(arguments) == 3:
            condition, then, otherwise = (
                self._scalar(argument, "iif") for argument in arguments
            )
            return case((_truth(condition), then), else_=otherwise)
        if name == "concat" and arguments:
            parts = [
                _text_part(self._scalar(argument, "concat")) for argument in arguments
            ]
            joined = parts[0]
            for part in parts[1:]:
                joined = joined.concat(part)
            return joined
        if name == "pad_left" and len(arguments) in {2, 3}:
            value = self._scalar(arguments[0], "pad_left")
            width = arguments[1]
            fill = arguments[2] if len(arguments) == 3 else " "
            if not isinstance(width, int) or not isinstance(fill, str):
                raise QueryTranslationError(
                    "pad_left needs its width and fill written in place"
                )
            if value is None:
                return None
            if isinstance(value, (str, int)):
                return str(value).rjust(width, fill)
            text = value if isinstance(value.type, String) else cast(value, Unicode)
            return case(
                (func.length(text) >= width, text),
                else_=_TideRight(literal(fill * width).concat(text), literal(width)),
            )
        if name in {"year", "month", "day"} and len(arguments) == 1:
            value = self._scalar(arguments[0], name)
            return None if value is None else extract(name, value)
        if name == "add_days" and len(arguments) == 2:
            day = self._scalar(arguments[0], "add_days")
            days = self._scalar(arguments[1], "add_days")
            if day is None or days is None:
                return None
            return _TideAddDays(day, days if isinstance(days, ColumnElement) else literal(days))
        if name == "to_date" and len(arguments) == 1:
            value = self._scalar(arguments[0], "to_date")
            return None if value is None else _TideToDate(value)
        if name == "start_of_week" and len(arguments) == 1:
            value = self._scalar(arguments[0], "start_of_week")
            return None if value is None else _TideStartOfWeek(value)
        if name == "is_empty" and len(arguments) == 1:
            value = self._scalar(arguments[0], "is_empty")
            if not isinstance(value, ColumnElement):
                return true() if value is None or value == "" else false()
            if isinstance(value.type, String):
                return or_(value.is_(None), value == "")
            return value.is_(None)
        if name == "coalesce" and arguments:
            return func.coalesce(
                *(self._scalar(argument, "coalesce") for argument in arguments)
            )
        if name == "length" and len(arguments) == 1:
            if isinstance(arguments[0], _CollectionSQL):
                return self._collection_count(arguments[0])
            return func.length(self._scalar(arguments[0], "length"))
        if name == "count" and len(arguments) == 1:
            return self._collection_count(
                self._collection(arguments[0], "count")
            )
        if name == "sum" and len(arguments) == 1:
            collection = self._valued_collection(arguments[0], "sum")
            aggregate = self._collection_select(
                collection, func.sum(collection.value)
            ).scalar_subquery()
            return func.coalesce(aggregate, 0)
        if name == "average" and len(arguments) == 1:
            collection = self._valued_collection(arguments[0], "average")
            total = self._collection_select(
                collection, func.sum(collection.value)
            ).scalar_subquery()
            count = self._collection_select(
                collection, func.count(collection.value)
            ).scalar_subquery()
            divisor = cast(func.nullif(count, 0), Numeric(38, 18))
            return total / divisor
        if name in {"any", "all"} and len(arguments) == 1:
            collection = self._valued_collection(arguments[0], name)
            truth_value = func.coalesce(collection.value, false())
            predicate = (
                truth_value == true() if name == "any" else truth_value != true()
            )
            matching = self._collection_select(
                collection, 1, extra_predicates=(predicate,)
            )
            return exists(matching) if name == "any" else not_(exists(matching))
        if name in {"min", "max"} and len(arguments) == 1:
            collection = self._valued_collection(arguments[0], name)
            function = func.min if name == "min" else func.max
            return self._collection_select(
                collection, function(collection.value)
            ).scalar_subquery()
        if name == "round" and len(arguments) in {1, 2}:
            return func.round(
                *(self._scalar(argument, "round") for argument in arguments)
            )
        raise QueryTranslationError(
            f"function {name!r} is not yet translatable to SQL"
        )

    def _filtered_any(self, node: ast.Call) -> Any:
        """``any(collection, condition)`` as EXISTS over the folded rows.

        The condition is translated on the collection's own row -- the
        alias the correlated subquery reads -- so a link table's two
        references are compared where they are stored.
        """

        collection_node, condition = node.args
        field = (
            self.entity.fields.get(collection_node.id)
            if isinstance(collection_node, ast.Name)
            else None
        )
        if (
            field is None
            or field.metadata["type"] != "collection"
            or not field.target_entity
        ):
            raise QueryTranslationError(
                "any(collection, condition) folds one of the entity's own collections"
            )
        collection = self._collection(self.visit(collection_node), "any")
        target = self.model.entity(field.target_entity)
        row = collection.from_clauses[-1]
        tables = dict(self.tables or {})
        tables[target.name] = row
        self._relationship_index += 1
        rows = _SQLExpressionTranslator(
            source=self.source,
            model=self.model,
            entity=target,
            columns=row.c,
            tables=tables,
            parameters=self.parameters,
            relationship_criteria=self.relationship_criteria,
            policy_stack=self.policy_stack,
            alias_prefix=f"{self.alias_prefix}_{self._relationship_index}_row",
            calculating=self.calculating,
        )
        predicate = _truth(rows._scalar(rows.visit(condition), "any"))
        if not isinstance(predicate, ColumnElement):
            predicate = true() if predicate is True else false()
        return exists(
            self._collection_select(collection, 1, extra_predicates=(predicate,))
        )

    def _resolve_path(self, parts: tuple[str, ...]) -> Any:
        current_entity = self.entity
        root = self._root_table()
        current_from = root
        from_clauses: list[FromClause] = []
        predicates: list[ColumnElement[bool]] = []
        through_collection = False

        for index, part in enumerate(parts):
            field = current_entity.fields.get(part)
            path = ".".join(parts[: index + 1])
            if field is None:
                raise QueryTranslationError(f"unknown field path {path!r}")
            field_type = str(field.metadata["type"])
            last = index == len(parts) - 1

            if field_type == "collection":
                if through_collection:
                    raise QueryTranslationError(
                        "multiple collection traversals cannot be translated to SQL"
                    )
                target_name = field.target_entity
                inverse_name = field.metadata.get("inverse")
                if not target_name or not inverse_name:
                    raise QueryTranslationError(
                        f"collection {current_entity.name}.{part} has no SQL inverse"
                    )
                target_entity = self.model.entity(target_name)
                target_from = self._relationship_table(target_name)
                parent_key = _primary_key(current_entity)
                parent_column = self._column(current_entity, current_from, parent_key)
                inverse_column = self._column(
                    target_entity, target_from, str(inverse_name)
                )
                predicates.append(inverse_column == parent_column)
                predicates.extend(
                    self._relationship_policy_predicates(
                        target_entity,
                        target_from,
                    )
                )
                from_clauses.append(target_from)
                current_entity = target_entity
                current_from = target_from
                through_collection = True
                if last:
                    return _CollectionSQL(
                        value=None,
                        from_clauses=tuple(from_clauses),
                        predicates=tuple(predicates),
                        root=root,
                        path=".".join(parts),
                    )
                continue

            computed = field.metadata.get("computed")
            if computed and computed.get("materialization") == "virtual":
                # A calculated field: nothing is stored, so its expression
                # is translated in place, on the row the path has reached.
                if not last:
                    raise QueryTranslationError(
                        f"field {current_entity.name}.{part} is not a relationship"
                    )
                value = self._calculated(current_entity, current_from, field)
                if through_collection:
                    return _CollectionSQL(
                        value=value,
                        from_clauses=tuple(from_clauses),
                        predicates=tuple(predicates),
                        root=root,
                        path=".".join(parts),
                    )
                if from_clauses:
                    return (
                        select(value)
                        .select_from(*from_clauses)
                        .where(and_(*predicates))
                        .correlate(root)
                        .scalar_subquery()
                    )
                return value

            column = self._column(current_entity, current_from, part)
            if field_type == "reference" and not last:
                target_name = field.target_entity
                if not target_name:
                    raise QueryTranslationError(
                        f"reference {current_entity.name}.{part} has no SQL target"
                    )
                target_entity = self.model.entity(target_name)
                target_from = self._relationship_table(target_name)
                target_key = _primary_key(target_entity)
                target_column = self._column(
                    target_entity, target_from, target_key
                )
                predicates.append(target_column == column)
                predicates.extend(
                    self._relationship_policy_predicates(
                        target_entity,
                        target_from,
                    )
                )
                from_clauses.append(target_from)
                current_entity = target_entity
                current_from = target_from
                continue

            if not last:
                raise QueryTranslationError(
                    f"field {current_entity.name}.{part} is not a relationship"
                )
            if through_collection:
                return _CollectionSQL(
                    value=column,
                    from_clauses=tuple(from_clauses),
                    predicates=tuple(predicates),
                    root=root,
                    path=".".join(parts),
                )
            if from_clauses:
                return (
                    select(column)
                    .select_from(*from_clauses)
                    .where(and_(*predicates))
                    .correlate(root)
                    .scalar_subquery()
                )
            return column

        raise QueryTranslationError("empty field path")

    def _calculated(
        self,
        entity: NormalizedEntity,
        from_clause: FromClause,
        field: NormalizedField,
    ) -> ColumnElement[Any]:
        """A calculated field's value on the row ``from_clause`` stands for."""

        key = (entity.name, field.name)
        if field.metadata.get("queryable") is None or key in self.calculating:
            raise QueryTranslationError(
                f"field {entity.name}.{field.name} is not stored and cannot be queried in SQL"
            )
        tables = dict(self.tables or {})
        tables[entity.name] = from_clause
        self._relationship_index += 1
        expression = str(field.metadata["computed"]["expression"])
        value = _translate(
            expression,
            model=self.model,
            entity=entity,
            columns=(
                self.columns
                if entity.name == self.entity.name
                and from_clause is self._root_table()
                else from_clause.c
            ),
            tables=tables,
            parameters=self.parameters,
            relationship_criteria=self.relationship_criteria,
            policy_stack=self.policy_stack,
            alias_prefix=f"{self.alias_prefix}_{self._relationship_index}_calc",
            calculating=self.calculating | {key},
        )
        if isinstance(value, _CollectionSQL):
            raise QueryTranslationError(
                f"field {entity.name}.{field.name} reads a collection"
            )
        return _shaped(field, expression, value)

    def _root_table(self) -> FromClause:
        if self.tables is not None and self.entity.name in self.tables:
            return self.tables[self.entity.name]
        for column in self.columns.values():
            table = getattr(column, "table", None)
            if isinstance(table, FromClause):
                return table
        raise QueryTranslationError("SQL table metadata is required for this expression")

    def _relationship_table(self, entity_name: str) -> FromClause:
        if self.tables is None or entity_name not in self.tables:
            raise QueryTranslationError(
                "SQL table metadata is required for relationship translation"
            )
        self._relationship_index += 1
        return self.tables[entity_name].alias(
            f"{self.alias_prefix}_{self._relationship_index}"
        )

    def _relationship_policy_predicates(
        self,
        entity: NormalizedEntity,
        from_clause: FromClause,
    ) -> tuple[ColumnElement[bool], ...]:
        if entity.name in self.policy_stack:
            return ()
        criteria = self.relationship_criteria.get(entity.name, ())
        if not criteria:
            return ()
        tables = dict(self.tables or {})
        tables[entity.name] = from_clause
        stack = self.policy_stack | {entity.name}
        return tuple(
            translate_expression(
                expression,
                model=self.model,
                entity=entity,
                columns=from_clause.c,
                tables=tables,
                parameters=self.parameters,
                relationship_criteria=self.relationship_criteria,
                policy_stack=stack,
                _alias_prefix=(
                    f"{self.alias_prefix}_{self._relationship_index}_policy"
                ),
            )
            for expression in criteria
        )

    def _column(
        self,
        entity: NormalizedEntity,
        from_clause: FromClause,
        field_name: str,
    ) -> ColumnElement[Any]:
        if entity.name == self.entity.name and from_clause is self._root_table():
            column = self.columns.get(field_name)
        else:
            column = from_clause.c.get(field_name)
        if column is None:
            raise QueryTranslationError(
                f"field {entity.name}.{field_name} is not stored and cannot be queried in SQL"
            )
        return column

    @staticmethod
    def _scalar(value: Any, context: str) -> Any:
        if isinstance(value, _CollectionSQL):
            raise QueryTranslationError(
                f"collection path {value.path!r} requires an aggregate in {context}"
            )
        return value

    @staticmethod
    def _collection(value: Any, function: str) -> _CollectionSQL:
        if not isinstance(value, _CollectionSQL):
            raise QueryTranslationError(
                f"function {function!r} requires a collection path"
            )
        return value

    def _valued_collection(self, value: Any, function: str) -> _CollectionSQL:
        collection = self._collection(value, function)
        if collection.value is None:
            raise QueryTranslationError(
                f"function {function!r} requires a collection field path"
            )
        return collection

    def _collection_select(
        self,
        collection: _CollectionSQL,
        value: Any,
        *,
        extra_predicates: tuple[ColumnElement[bool], ...] = (),
    ) -> Any:
        statement = select(value).select_from(*collection.from_clauses)
        predicates = (*collection.predicates, *extra_predicates)
        if predicates:
            statement = statement.where(and_(*predicates))
        return statement.correlate(collection.root)

    def _collection_count(self, collection: _CollectionSQL) -> ColumnElement[Any]:
        return self._collection_select(collection, func.count()).scalar_subquery()


_STORED_VALUE = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*")
_PREDICATES = (ast.Compare, ast.BoolOp)
_PREDICATE_CALLS = frozenset({"is_empty", "any", "all"})


def _shaped(field: NormalizedField, expression: str, value: Any) -> ColumnElement[Any]:
    """A calculated value in the shape its field declares.

    The Python half is ``tide.calculated.shaped``; the two must agree. A
    decimal is rounded to the declared scale, so the database orders and
    compares the number a person reads. A yes/no worked out by a
    comparison becomes a value, which is what can be ordered by and what
    a filter compares.
    """

    if not isinstance(value, ColumnElement):
        value = literal(value)
    if _STORED_VALUE.fullmatch(expression.strip()) is not None:
        # Names a value some row stores: already in its own column's shape.
        return value
    field_type = field.metadata["type"]
    scale = field.metadata.get("scale")
    if field_type == "decimal" and isinstance(scale, int):
        return cast(
            func.round(value, scale),
            Numeric(
                precision=field.metadata.get("precision"),
                scale=scale,
                asdecimal=True,
            ),
        )
    if field_type == "boolean":
        body = ast.parse(
            PARAMETER_PATTERN.sub(r"__tide_parameter_\1", expression), mode="eval"
        ).body
        if (
            isinstance(body, _PREDICATES)
            or (isinstance(body, ast.UnaryOp) and isinstance(body.op, ast.Not))
            or (
                isinstance(body, ast.Call)
                and isinstance(body.func, ast.Name)
                and body.func.id in _PREDICATE_CALLS
            )
        ):
            return case((value, true()), else_=false())
    return value


def _text_part(value: Any) -> ColumnElement[Any]:
    """One argument of `concat` as text, a missing value reading as empty.

    A number is cast to national characters: `VARCHAR` on SQL Server is
    the database's code page, and joining it to a name would be the one
    place a Cyrillic or accented surname could be damaged.
    """

    if value is None:
        return literal("")
    if isinstance(value, (str, int)):
        return literal(str(value))
    if isinstance(value.type, String):
        return func.coalesce(value, "")
    return func.coalesce(cast(value, Unicode), "")


def _attribute_parts(node: ast.Attribute) -> tuple[str, ...]:
    parts: list[str] = [node.attr]
    value = node.value
    while isinstance(value, ast.Attribute):
        parts.append(value.attr)
        value = value.value
    if not isinstance(value, ast.Name):
        return ()
    parts.append(value.id)
    return tuple(reversed(parts))


def _primary_key(entity: NormalizedEntity) -> str:
    return entity.primary_key.name
