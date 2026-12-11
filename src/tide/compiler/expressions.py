"""Typed validation and safe evaluation for TIDE expressions."""

from __future__ import annotations

import ast
import operator
import re
from dataclasses import dataclass
from functools import lru_cache
from datetime import date, datetime, timedelta, timezone
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from types import MappingProxyType
from typing import Any, Mapping

from tide.model.source import EntitySource

SCALAR_FUNCTIONS = frozenset(
    {
        "iif",
        "concat",
        "pad_left",
        "year",
        "month",
        "day",
        "add_days",
        "to_date",
        "start_of_week",
        "is_empty",
    }
)
"""Functions of the record's own values: a conditional, a little text
building, calendar arithmetic. Each has one meaning for the type check
here, the evaluator below and the SQL translator, which must agree.
"""
ALLOWED_FUNCTIONS = SCALAR_FUNCTIONS | frozenset(
    {
        "round",
        "coalesce",
        "min",
        "max",
        "today",
        "now",
        "length",
        "sum",
        "count",
        "average",
        "any",
        "all",
    }
)
_TEXT_PARTS = frozenset({"string", "integer", "null", "unknown"})
_CALENDAR_VALUES = frozenset({"date", "datetime", "null", "unknown"})
_DATES = frozenset({"date", "null", "unknown"})
ALLOWED_COMPARISONS = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)
PARAMETER_PATTERN = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
POLICY_PARAMETERS: Mapping[str, str] = MappingProxyType({"principal": "string"})
"""Values a row policy, or a default, may name with ``$``, and the type each
carries.

One declaration so the compiler validates exactly what the security engine
binds and what the SQL preflight can stand in for.
"""
NUMERIC_TYPES = frozenset({"integer", "decimal"})
_TIDE_DECIMAL_CONTEXT = Context(prec=38, rounding=ROUND_HALF_EVEN)
EVALUATION_ERRORS: tuple[type[Exception], ...] = (
    ArithmeticError,
    AttributeError,
    KeyError,
    TypeError,
    ValueError,
)
"""Everything a valid expression can raise when the values defeat it.

Declared beside the evaluator because each fail-safe caller used to keep its
own copy of this tuple, and the copies drifted: division is in the expression
subset, so `total / count` meeting a zero is one more way a condition cannot
be evaluated -- but only the computed-field preview had ``ArithmeticError``
in its list, which covers ``decimal.DivisionByZero``, ``InvalidOperation``
and plain ``ZeroDivisionError``. Callers for whom an evaluation failure is an
error, not a fallback, still catch nothing.
"""


@dataclass(frozen=True, slots=True)
class ExpressionIssue:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class ExpressionResult:
    dependencies: tuple[str, ...]
    issues: tuple[ExpressionIssue, ...]
    value_type: str = "unknown"
    # The record's own values a lookup filter reads through ``$this``, as
    # dotted paths over that record (``customer``, ``course.course_type``).
    this_paths: tuple[str, ...] = ()


THIS = "__tide_parameter_this"
"""``$this`` as a parsed expression names it: the record a lookup filter's
picker is choosing for. Only a lookup filter is handed one."""

FILTERED_FOLD_ONLY_IN_LOOKUPS = (
    "any(collection, condition) is read in a lookup_filter only"
)

NOW_ONLY_IN_DEFAULTS = "now() is read in a default only"
"""A stored value or a rule that read the moment would answer differently
each time it was asked about the same record; a default is asked once."""


def validate_expression(
    expression: str,
    *,
    entity: EntitySource,
    entities: Mapping[str, EntitySource],
    parameters: Mapping[str, str] | frozenset[str] = frozenset(),
    globals_: Mapping[str, str] | frozenset[str] = frozenset(),
    expected_type: str | None = None,
    this_entity: EntitySource | None = None,
    allow_filtered_fold: bool = False,
    default_context: bool = False,
) -> ExpressionResult:
    """Check an expression over ``entity`` and say what it reads.

    ``this_entity`` is the record ``$this`` stands for -- given to a
    lookup filter, whose criterion is over the rows a picker offers and
    may read the record they are offered to. ``allow_filtered_fold``
    admits ``any(collection, condition)``, which only a lookup filter's
    readers answer so far. ``default_context`` is a default's: worked
    out before there is a record, it reads no field, and it alone may
    ask for the moment with ``now()``.
    """

    tree, _, syntax_issue = _parse(expression)
    if syntax_issue:
        return ExpressionResult((), (syntax_issue,))
    assert tree is not None
    parameter_types = (
        dict(parameters) if isinstance(parameters, Mapping) else {name: "unknown" for name in parameters}
    )
    global_types = (
        dict(globals_) if isinstance(globals_, Mapping) else {name: "unknown" for name in globals_}
    )
    validator = _ExpressionValidator(
        entity=entity,
        entities=entities,
        parameters=parameter_types,
        globals_=global_types,
        this_entity=this_entity,
        allow_filtered_fold=allow_filtered_fold,
        default_context=default_context,
    )
    value_type = validator.visit(tree) or "unknown"
    if expected_type and not _compatible(value_type, expected_type):
        validator.issues.append(
            ExpressionIssue(
                "TIDE307",
                f"expression has type {value_type!r}; expected {_normalized_type(expected_type)!r}",
            )
        )
    return ExpressionResult(
        dependencies=tuple(sorted(validator.dependencies)),
        issues=tuple(validator.issues),
        value_type=value_type,
        this_paths=tuple(sorted(validator.this_paths)),
    )


def this_paths(expression: str) -> tuple[str, ...]:
    """The paths over the record an expression reads through ``$this``."""

    tree, _, issue = _parse(expression)
    if issue or tree is None:
        return ()
    found: set[str] = set()

    class _Collector(ast.NodeVisitor):
        def visit_Attribute(self, node: ast.Attribute) -> None:
            parts = _attribute_parts(node)
            if parts[:1] == (THIS,):
                found.add(".".join(parts[1:]))
                return
            self.generic_visit(node)

    _Collector().visit(tree)
    return tuple(sorted(found))


@dataclass(frozen=True, slots=True)
class ScalarShape:
    """What a query would have to compute to answer for an expression.

    ``refusal`` is why it cannot -- the expression is a value on a record
    in hand and nothing else -- or None. ``dependencies`` are the field
    paths it reads, as the validator names them.
    """

    refusal: str | None
    dependencies: tuple[str, ...]
    # The paths aggregated over the entity's own associated collections --
    # `invoices`, `invoices.total` -- which a database answers per row with
    # a subquery. Empty for an expression that counts nothing.
    aggregates: tuple[str, ...] = ()


AGGREGATES = frozenset({"count", "sum", "average", "min", "max", "any", "all"})
"""The functions that fold a collection's rows into one value."""


def scalar_shape(
    expression: str,
    *,
    entity: EntitySource,
    entities: Mapping[str, EntitySource],
) -> ScalarShape:
    """Say whether an expression is one value computed from one row.

    A database can compute such a value where the rows are read -- its own
    columns, a walk through references, arithmetic, the scalar functions --
    and so can order by it and compare it. One more thing it can answer
    per row is an aggregate over the entity's own associated collection,
    rows of another entity that point back: those are listed in
    ``aggregates`` for the caller to judge. What it cannot be asked for
    here is anything else read from a collection, text joined with ``+``
    (an addition to one database and a conversion error to another), or
    the several-argument ``min`` and ``max``.
    """

    tree, _, syntax_issue = _parse(expression)
    if syntax_issue or tree is None:
        return ScalarShape("it does not parse", ())
    probe = _ScalarProbe(entity=entity, entities=entities)
    probe.visit(tree)
    refusal = probe.refusal
    if refusal is None and probe.issues:
        refusal = "it does not validate"
    return ScalarShape(
        refusal,
        tuple(sorted(probe.dependencies)),
        tuple(dict.fromkeys(probe.aggregates)),
    )


def evaluate_expression(
    expression: str,
    values: Mapping[str, Any],
    *,
    parameters: Mapping[str, Any] | None = None,
    globals_: Mapping[str, Any] | None = None,
) -> Any:
    """Evaluate the validated expression subset without Python ``eval``."""

    tree, rewritten, issue = _parse(expression)
    if issue:
        raise ValueError(issue.message)
    assert tree is not None
    with localcontext(_TIDE_DECIMAL_CONTEXT):
        return _Evaluator(
            source=rewritten,
            values=values,
            parameters=parameters or {},
            globals_=globals_ or {},
        ).visit(tree)


@lru_cache(maxsize=512)
def _parse(
    expression: str,
) -> tuple[ast.Expression | None, str, ExpressionIssue | None]:
    """Parse once per distinct expression text.

    Every expression comes from a compiled model, so the set is small and
    fixed -- but row policies and appearance rules are evaluated per record
    per page, which re-parsed the same text hundreds of times per request.
    The cached tree is shared safely because every visitor only reads it.
    """

    rewritten = PARAMETER_PATTERN.sub(r"__tide_parameter_\1", expression)
    try:
        return ast.parse(rewritten, mode="eval"), rewritten, None
    except SyntaxError as error:
        return (
            None,
            rewritten,
            ExpressionIssue("TIDE300", f"invalid expression syntax: {error.msg}"),
        )


class _ExpressionValidator(ast.NodeVisitor):
    def __init__(
        self,
        *,
        entity: EntitySource,
        entities: Mapping[str, EntitySource],
        parameters: Mapping[str, str],
        globals_: Mapping[str, str],
        this_entity: EntitySource | None = None,
        allow_filtered_fold: bool = False,
        default_context: bool = False,
    ) -> None:
        self.entity = entity
        self.entities = entities
        self.parameters = parameters
        self.globals = globals_
        self.this_entity = this_entity
        self.allow_filtered_fold = allow_filtered_fold
        self.default_context = default_context
        self.dependencies: set[str] = set()
        self.this_paths: set[str] = set()
        self.issues: list[ExpressionIssue] = []

    def generic_visit(self, node: ast.AST) -> str:
        self.issues.append(
            ExpressionIssue("TIDE301", f"{type(node).__name__} is not allowed in TIDE expressions")
        )
        return "unknown"

    def visit_Expression(self, node: ast.Expression) -> str:
        return self.visit(node.body)

    def visit_Constant(self, node: ast.Constant) -> str:
        if node.value is None or isinstance(node.value, bool):
            # Python's spelling; the language has one of its own.
            spelling = "null" if node.value is None else str(node.value).lower()
            self.issues.append(
                ExpressionIssue("TIDE301", f"write {spelling}, not {node.value!r}")
            )
            return "null" if node.value is None else "boolean"
        if isinstance(node.value, int):
            return "integer"
        if isinstance(node.value, float):
            return "decimal"
        if isinstance(node.value, str):
            return "string"
        self.issues.append(ExpressionIssue("TIDE301", "unsupported literal value"))
        return "unknown"

    def visit_Name(self, node: ast.Name) -> str:
        name = node.id
        parameter_prefix = "__tide_parameter_"
        if name == THIS and self.this_entity is not None:
            self.issues.append(
                ExpressionIssue(
                    "TIDE304",
                    "$this names the record; read one of its values: $this.<field>",
                )
            )
            return "unknown"
        if name.startswith(parameter_prefix):
            parameter = name[len(parameter_prefix) :]
            if parameter not in self.parameters:
                self.issues.append(ExpressionIssue("TIDE304", f"unknown parameter ${parameter}"))
                return "unknown"
            return _normalized_type(self.parameters[parameter])
        if name == "true" or name == "false":
            return "boolean"
        if name == "null":
            return "null"
        if name in self.globals:
            return _normalized_type(self.globals[name])
        field = self.entity.fields.get(name)
        if field is None:
            self.issues.append(ExpressionIssue("TIDE303", f"unknown field {name!r}"))
            return "unknown"
        if self.default_context:
            return self._no_record(name)
        self.dependencies.add(name)
        return _field_type(field.type, field.target)

    def visit_Attribute(self, node: ast.Attribute) -> str:
        parts = _attribute_parts(node)
        if not parts:
            self.issues.append(ExpressionIssue("TIDE301", "invalid attribute path"))
            return "unknown"
        if parts[0] == THIS:
            return self._this_path(parts[1:])
        if self.default_context:
            return self._no_record(".".join(parts))
        current = self.entity
        through_collection = False
        final_type = "unknown"
        for index, part in enumerate(parts):
            field = current.fields.get(part)
            if field is None:
                self.issues.append(
                    ExpressionIssue("TIDE303", f"unknown field path {'.'.join(parts[: index + 1])!r}")
                )
                return "unknown"
            final_type = _field_type(field.type, field.target)
            if index < len(parts) - 1:
                if field.type not in {"reference", "collection"} or not field.target:
                    self.issues.append(
                        ExpressionIssue("TIDE305", f"field {part!r} is not a relationship and cannot be traversed")
                    )
                    return "unknown"
                through_collection = through_collection or field.type == "collection"
                target = self.entities.get(field.target)
                if target is None:
                    return "unknown"
                current = target
        self.dependencies.add(".".join(parts))
        return f"collection[{final_type}]" if through_collection else final_type

    def _no_record(self, path: str) -> str:
        self.issues.append(
            ExpressionIssue(
                "TIDE306",
                "a default is worked out before the record exists: it reads "
                f"no field, and {path!r} is one",
            )
        )
        return "unknown"

    def _this_path(self, parts: tuple[str, ...]) -> str:
        """Type ``$this.<parts>``: one stored value of the record, or one
        reached through its references."""

        if self.this_entity is None:
            self.issues.append(ExpressionIssue("TIDE304", "unknown parameter $this"))
            return "unknown"
        current = self.this_entity
        final_type = "unknown"
        for index, part in enumerate(parts):
            path = ".".join(parts[: index + 1])
            field = current.fields.get(part)
            if field is None:
                self.issues.append(
                    ExpressionIssue("TIDE303", f"unknown field path {path!r}")
                )
                return "unknown"
            if field.type == "collection":
                self.issues.append(
                    ExpressionIssue(
                        "TIDE306",
                        f"$this reads one value: {path!r} is a collection",
                    )
                )
                return "unknown"
            if field.computed is not None and field.computed.materialization == "virtual":
                # A picker hands over what the record holds; a calculated
                # value is worked out from it, never held.
                self.issues.append(
                    ExpressionIssue(
                        "TIDE306",
                        f"$this reads stored values: {path!r} is calculated",
                    )
                )
                return "unknown"
            final_type = _field_type(field.type, field.target)
            if index < len(parts) - 1:
                if field.type != "reference" or not field.target:
                    self.issues.append(
                        ExpressionIssue(
                            "TIDE305",
                            f"field {part!r} is not a relationship and cannot be traversed",
                        )
                    )
                    return "unknown"
                target = self.entities.get(field.target)
                if target is None:
                    return "unknown"
                current = target
        self.this_paths.add(".".join(parts))
        return final_type

    def _filtered_any(self, node: ast.Call) -> str:
        """Type ``any(collection, condition)``: XAF's ``[Collection][criteria]``.

        The collection is one of the entity's own; the condition is asked
        of each of its rows, reading their own values, ``$this`` and
        constants -- a link table's two references, compared.
        """

        if not self.allow_filtered_fold:
            self._refuse(FILTERED_FOLD_ONLY_IN_LOOKUPS)
        collection, condition = node.args
        field = (
            self.entity.fields.get(collection.id)
            if isinstance(collection, ast.Name)
            else None
        )
        target = (
            self.entities.get(field.target)
            if field is not None and field.type == "collection" and field.target
            else None
        )
        if field is None or target is None:
            self._refuse(
                "any(collection, condition) folds a collection of the record's "
                "own: write any(<collection>, <condition>)"
            )
            return "boolean"
        assert isinstance(collection, ast.Name)
        self.dependencies.add(collection.id)
        rows = _RowCondition(
            entity=target,
            entities=self.entities,
            parameters=self.parameters,
            globals_=self.globals,
            this_entity=self.this_entity,
        )
        condition_type = rows.visit(condition)
        self.issues.extend(rows.issues)
        self.dependencies.update(
            f"{collection.id}.{dependency}" for dependency in rows.dependencies
        )
        self.this_paths.update(rows.this_paths)
        if condition_type not in {"boolean", "unknown"}:
            self._refuse(f"the condition must be boolean, not {condition_type}")
        return "boolean"

    def visit_BinOp(self, node: ast.BinOp) -> str:
        left = self.visit(node.left)
        right = self.visit(node.right)
        if isinstance(node.op, ast.Add) and (left == "string" or right == "string"):
            return "string"
        if left in NUMERIC_TYPES and right in NUMERIC_TYPES:
            if isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Mod)):
                return "decimal" if "decimal" in {left, right} else "integer"
            if isinstance(node.op, ast.Div):
                return "decimal"
        self.issues.append(ExpressionIssue("TIDE306", f"operator {type(node.op).__name__} does not accept {left} and {right}"))
        return "unknown"

    def visit_BoolOp(self, node: ast.BoolOp) -> str:
        types = [self.visit(value) for value in node.values]
        if any(value not in {"boolean", "unknown"} for value in types):
            self.issues.append(ExpressionIssue("TIDE306", "and/or operands must be boolean"))
        return "boolean"

    def visit_UnaryOp(self, node: ast.UnaryOp) -> str:
        operand = self.visit(node.operand)
        if isinstance(node.op, ast.Not):
            if operand not in {"boolean", "unknown"}:
                self.issues.append(ExpressionIssue("TIDE306", "not operand must be boolean"))
            return "boolean"
        if isinstance(node.op, (ast.USub, ast.UAdd)) and operand in NUMERIC_TYPES:
            return operand
        self.issues.append(ExpressionIssue("TIDE306", f"invalid unary operand {operand}"))
        return "unknown"

    def visit_Compare(self, node: ast.Compare) -> str:
        for operator_node in node.ops:
            if not isinstance(operator_node, ALLOWED_COMPARISONS):
                self.issues.append(
                    ExpressionIssue(
                        "TIDE308",
                        f"comparison operator {_operator_name(operator_node)!r} is not supported in TIDE expressions",
                    )
                )
        types = [self.visit(node.left), *(self.visit(value) for value in node.comparators)]
        for left, right in zip(types, types[1:]):
            if not _comparable(left, right):
                self.issues.append(ExpressionIssue("TIDE306", f"cannot compare {left} with {right}"))
        return "boolean"

    def visit_Call(self, node: ast.Call) -> str:
        if not isinstance(node.func, ast.Name) or node.func.id not in ALLOWED_FUNCTIONS:
            self.issues.append(ExpressionIssue("TIDE302", "only allow-listed TIDE functions may be called"))
            for argument in node.args:
                self.visit(argument)
            return "unknown"
        if node.keywords:
            self.issues.append(ExpressionIssue("TIDE301", "keyword arguments are not supported"))
        name = node.func.id
        if name == "any" and len(node.args) == 2:
            return self._filtered_any(node)
        if name in _ONE_COLLECTION and len(node.args) != 1:
            self._refuse(f"{name} takes one collection")
        argument_types = [self.visit(argument) for argument in node.args]
        if name in SCALAR_FUNCTIONS:
            return self._scalar_call(name, node, argument_types)
        if name == "today":
            return "date"
        if name == "now":
            if not self.default_context:
                self.issues.append(ExpressionIssue("TIDE302", NOW_ONLY_IN_DEFAULTS))
            return "datetime"
        if name in {"count", "length"}:
            return "integer"
        if name in {"any", "all"}:
            return "boolean"
        if name == "average":
            argument_type = argument_types[0] if argument_types else "unknown"
            item_type = _collection_item(argument_type)
            if not argument_type.startswith("collection[") or item_type not in (
                NUMERIC_TYPES | {"unknown"}
            ):
                self.issues.append(
                    ExpressionIssue("TIDE306", "average requires a numeric collection")
                )
            return "decimal"
        if name == "sum":
            item_type = _collection_item(argument_types[0]) if argument_types else "unknown"
            if item_type not in NUMERIC_TYPES | {"unknown"}:
                self.issues.append(ExpressionIssue("TIDE306", "sum requires numeric values"))
            return item_type
        if name == "round":
            value_type = argument_types[0] if argument_types else "unknown"
            if value_type not in NUMERIC_TYPES | {"unknown"}:
                self.issues.append(ExpressionIssue("TIDE306", "round requires a numeric value"))
            return value_type
        if name in {"min", "max"}:
            values = [_collection_item(value) for value in argument_types]
            return _unify(values)
        if name == "coalesce":
            return _unify([value for value in argument_types if value != "null"])
        return "unknown"

    def _refuse(self, message: str) -> None:
        self.issues.append(ExpressionIssue("TIDE306", message))

    def _scalar_call(self, name: str, node: ast.Call, types: list[str]) -> str:
        """Type one scalar function call, refusing what it cannot answer.

        Refused here rather than at evaluation: an expression that reads
        well and answers nothing is found by the person who declared it,
        not by the person looking at a blank column.
        """

        if name == "iif":
            if len(types) != 3:
                self._refuse("iif takes a condition and two answers")
                return "unknown"
            if types[0] not in {"boolean", "unknown"}:
                self._refuse(f"the condition of iif must be boolean, not {types[0]}")
            answers = {value for value in types[1:] if value not in {"null", "unknown"}}
            if len(answers) > 1 and not answers <= NUMERIC_TYPES:
                self._refuse(
                    "the two answers of iif must have one type, not "
                    + " and ".join(sorted(answers))
                )
            return _unify(types[1:])
        if name == "concat":
            if not types:
                self._refuse("concat needs something to join")
            for value in types:
                if value not in _TEXT_PARTS:
                    self._refuse(
                        f"concat joins text and whole numbers; a {value} has no "
                        "one spelling as text"
                    )
            return "string"
        if name == "pad_left":
            if len(types) not in {2, 3}:
                self._refuse("pad_left takes a value, a width and optionally a fill character")
                return "string"
            if types[0] not in _TEXT_PARTS:
                self._refuse(f"pad_left pads text and whole numbers, not a {types[0]}")
            width = node.args[1]
            if not (
                isinstance(width, ast.Constant)
                and isinstance(width.value, int)
                and not isinstance(width.value, bool)
                and width.value >= 1
            ):
                self._refuse("the width of pad_left must be a whole number written in place")
            if len(types) == 3:
                fill = node.args[2]
                if not (
                    isinstance(fill, ast.Constant)
                    and isinstance(fill.value, str)
                    and len(fill.value) == 1
                ):
                    self._refuse("the fill of pad_left must be one character written in place")
            return "string"
        if name in {"year", "month", "day"}:
            if len(types) != 1 or types[0] not in _CALENDAR_VALUES:
                self._refuse(f"{name} reads one date or datetime")
            return "integer"
        if name == "add_days":
            if len(types) != 2:
                self._refuse("add_days takes a date and a number of days")
                return "date"
            if types[0] == "datetime":
                self._refuse("add_days moves a date; write to_date(...) around a datetime")
            elif types[0] not in _DATES:
                self._refuse(f"add_days moves a date, not a {types[0]}")
            if types[1] not in {"integer", "unknown"}:
                self._refuse("add_days counts whole days")
            return "date"
        if name == "to_date":
            if len(types) != 1 or types[0] not in _CALENDAR_VALUES:
                self._refuse("to_date reads one date or datetime")
            return "date"
        if name == "start_of_week":
            if len(types) != 1:
                self._refuse("start_of_week reads one date")
            elif types[0] == "datetime":
                self._refuse("start_of_week reads a date; write to_date(...) around a datetime")
            elif types[0] not in _DATES:
                self._refuse(f"start_of_week reads a date, not a {types[0]}")
            return "date"
        if len(types) != 1:
            self._refuse("is_empty reads one value")
        elif types[0].startswith("collection["):
            self._refuse("is_empty reads one value; a collection is counted with count(...)")
        return "boolean"


_ONE_COLLECTION = frozenset({"count", "sum", "average", "any", "all"})
"""The folds written over exactly one collection; ``min`` and ``max`` may
also compare several values in place."""


class _RowCondition(_ExpressionValidator):
    """The condition of a filtered ``any``, over the folded rows themselves.

    It reads their own values -- a link row's references compared as
    identities -- ``$this`` and constants. A walk from them, a collection
    of theirs or a fold inside is refused: the condition is one predicate
    on one row of one table, which is what both adapters answer alike.
    """

    def _own_only(self, path: str, why: str) -> None:
        self._refuse(f"the condition reads the folded rows' own fields; {path!r} {why}")

    def visit_Name(self, node: ast.Name) -> str:
        value_type = super().visit_Name(node)
        if value_type.startswith("collection["):
            self._own_only(node.id, "is a collection")
        return value_type

    def visit_Attribute(self, node: ast.Attribute) -> str:
        parts = _attribute_parts(node)
        if parts[:1] == (THIS,):
            return super().visit_Attribute(node)
        self._own_only(".".join(parts), "walks from them")
        return "unknown"

    def visit_Call(self, node: ast.Call) -> str:
        if isinstance(node.func, ast.Name) and node.func.id in AGGREGATES and not (
            node.func.id in {"min", "max"} and len(node.args) != 1
        ):
            self._refuse("the condition of a filtered any folds nothing further")
            return "unknown"
        return super().visit_Call(node)


class _ScalarProbe(_ExpressionValidator):
    """The validator, noting the first thing a query could not compute."""

    def __init__(
        self,
        *,
        entity: EntitySource,
        entities: Mapping[str, EntitySource],
    ) -> None:
        super().__init__(
            entity=entity, entities=entities, parameters={}, globals_={}
        )
        self.refusal: str | None = None
        self.aggregates: list[str] = []
        self._aggregating = 0

    def _note(self, reason: str) -> None:
        if self.refusal is None:
            self.refusal = reason

    def visit_Name(self, node: ast.Name) -> str:
        value_type = super().visit_Name(node)
        if value_type.startswith("collection[") and not self._aggregating:
            self._note("it reads a collection")
        return value_type

    def visit_Attribute(self, node: ast.Attribute) -> str:
        value_type = super().visit_Attribute(node)
        if value_type.startswith("collection[") and not self._aggregating:
            self._note("it reads a collection")
        return value_type

    def visit_BinOp(self, node: ast.BinOp) -> str:
        value_type = super().visit_BinOp(node)
        if value_type == "string":
            self._note("it joins text with '+'; concat joins text everywhere")
        return value_type

    def visit_Call(self, node: ast.Call) -> str:
        path = self._aggregated_path(node)
        if path is not None:
            parts = path.split(".")
            if self._is_associated(self.entity, parts[0]):
                # The entity's own associated rows, folded per row: what a
                # correlated subquery answers. The caller judges the rest.
                self.aggregates.append(path)
                self._aggregating += 1
                try:
                    return _ExpressionValidator.visit_Call(self, node)
                finally:
                    self._aggregating -= 1
            if self._crosses_associated(parts):
                self._note(
                    f"it counts {path!r}, another record's rows: the database "
                    "answers a count on the record whose list it is"
                )
        if isinstance(node.func, ast.Name) and node.func.id in {"min", "max"}:
            self._note(f"it calls {node.func.id}")
        return super().visit_Call(node)

    @staticmethod
    def _aggregated_path(node: ast.Call) -> str | None:
        if not (
            isinstance(node.func, ast.Name)
            and node.func.id in AGGREGATES
            and len(node.args) == 1
        ):
            return None
        argument = node.args[0]
        if isinstance(argument, ast.Name):
            return argument.id
        if isinstance(argument, ast.Attribute):
            return ".".join(_attribute_parts(argument)) or None
        return None

    @staticmethod
    def _is_associated(entity: EntitySource, name: str) -> bool:
        field = entity.fields.get(name)
        return field is not None and field.type == "collection" and not field.cascade

    def _crosses_associated(self, parts: list[str]) -> bool:
        current: EntitySource | None = self.entity
        for part in parts:
            if current is None:
                return False
            if self._is_associated(current, part):
                return True
            field = current.fields.get(part)
            if field is None or not field.target:
                return False
            current = self.entities.get(field.target)
        return False


class _Evaluator(ast.NodeVisitor):
    def __init__(
        self,
        *,
        source: str,
        values: Mapping[str, Any],
        parameters: Mapping[str, Any],
        globals_: Mapping[str, Any],
    ) -> None:
        self.source = source
        self.values = values
        self.parameters = parameters
        self.globals = globals_

    def generic_visit(self, node: ast.AST) -> Any:
        raise ValueError(f"{type(node).__name__} is not allowed in TIDE expressions")

    def visit_Expression(self, node: ast.Expression) -> Any:
        return self.visit(node.body)

    def visit_Constant(self, node: ast.Constant) -> Any:
        if isinstance(node.value, float):
            literal = ast.get_source_segment(self.source, node)
            if literal is None:
                raise ValueError("decimal literal source is unavailable")
            try:
                return Decimal(literal.replace("_", ""))
            except InvalidOperation as error:
                raise ValueError(f"invalid decimal literal {literal!r}") from error
        return node.value

    def visit_Name(self, node: ast.Name) -> Any:
        if node.id.startswith("__tide_parameter_"):
            return self.parameters[node.id.removeprefix("__tide_parameter_")]
        if node.id == "true":
            return True
        if node.id == "false":
            return False
        if node.id == "null":
            return None
        if node.id in self.globals:
            return self.globals[node.id]
        return self.values.get(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> Any:
        parts = _attribute_parts(node)
        if parts[:1] == (THIS,):
            # Bound by whoever asks: the picker's record, the record saved.
            return self.parameters[".".join(("this", *parts[1:]))]
        value = self.visit(node.value)
        if isinstance(value, (list, tuple)):
            return [_lookup(item, node.attr) for item in value]
        return _lookup(value, node.attr)

    def visit_BinOp(self, node: ast.BinOp) -> Any:
        left, right = self.visit(node.left), self.visit(node.right)
        if left is None or right is None:
            # Arithmetic with a missing value is missing, in SQL and here --
            # and so is text joined to one with `+`.
            return None
        if isinstance(node.op, ast.Add) and (isinstance(left, str) or isinstance(right, str)):
            return f"{left}{right}"
        if (
            isinstance(node.op, ast.Div)
            and isinstance(left, (int, Decimal))
            and isinstance(right, (int, Decimal))
        ):
            return Decimal(left) / Decimal(right)
        operations = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv, ast.Mod: operator.mod}
        operation = operations.get(type(node.op))
        if operation is None:
            raise ValueError("unsupported binary operator")
        return operation(left, right)

    def visit_BoolOp(self, node: ast.BoolOp) -> bool | None:
        # SQL's three values: one false part decides an `and`, one true part
        # decides an `or`; otherwise an unknown part leaves it unknown. The
        # deciding part ends the evaluation, so a guard written first --
        # `count != 0 and total / count > 1` -- still guards.
        deciding = isinstance(node.op, ast.Or)
        unknown = False
        for operand in node.values:
            value = self.visit(operand)
            if value is None:
                unknown = True
            elif bool(value) is deciding:
                return deciding
        return None if unknown else not deciding

    def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
        value = self.visit(node.operand)
        if value is None:
            # `not` of unknown is unknown; the negative of nothing is nothing.
            return None
        if isinstance(node.op, ast.Not):
            return not value
        if isinstance(node.op, ast.USub):
            return -value
        if isinstance(node.op, ast.UAdd):
            return +value
        raise ValueError("unsupported unary operator")

    def visit_Compare(self, node: ast.Compare) -> bool | None:
        """A comparison as SQL answers it: unknown when a side is missing.

        The exception is a null *written* on one side of `==` or `!=` -- the
        literal, or a parameter bound to nothing. SQL is handed that value
        before any row is read and asks IS NULL / IS NOT NULL, which is a
        plain yes or no. A chain is its links and-ed, as SQL joins them.
        """

        operations = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}
        left_node, left = node.left, self.visit(node.left)
        unknown = False
        for operator_node, comparator in zip(node.ops, node.comparators):
            operation = operations.get(type(operator_node))
            if operation is None:
                raise ValueError(
                    f"comparison operator {_operator_name(operator_node)!r} is not supported"
                )
            right = self.visit(comparator)
            if isinstance(operator_node, (ast.Eq, ast.NotEq)) and (
                (left is None and _written_before_the_row(left_node))
                or (right is None and _written_before_the_row(comparator))
            ):
                both_missing = left is None and right is None
                holds = both_missing if isinstance(operator_node, ast.Eq) else not both_missing
            elif left is None or right is None:
                holds = None
            else:
                holds = bool(operation(left, right))
            if holds is False:
                return False
            unknown = unknown or holds is None
            left_node, left = comparator, right
        return None if unknown else True

    def visit_Call(self, node: ast.Call) -> Any:
        if not isinstance(node.func, ast.Name) or node.func.id not in ALLOWED_FUNCTIONS:
            raise ValueError("function is not allowed")
        name = node.func.id
        if name == "any" and len(node.args) == 2:
            # EXISTS, as SQL asks it: a row whose condition is unknown is
            # not one that matches.
            rows = self.visit(node.args[0])
            return any(
                isinstance(row, Mapping)
                and _Evaluator(
                    source=self.source,
                    values=row,
                    parameters=self.parameters,
                    globals_=self.globals,
                ).visit(node.args[1])
                is True
                for row in rows or ()
            )
        if name == "iif":
            # Only the answer given is computed: the reason to write a
            # conditional is often that the other branch cannot be.
            condition, then, otherwise = node.args
            return self.visit(then) if self.visit(condition) else self.visit(otherwise)
        arguments = [self.visit(argument) for argument in node.args]
        if name in SCALAR_FUNCTIONS:
            return _scalar_value(name, arguments)
        if name == "today":
            return self.globals.get("today", date.today())
        if name == "now":
            return self.globals.get("now") or datetime.now(timezone.utc)
        if name == "coalesce":
            return next((value for value in arguments if value is not None), None)
        if name in {"length", "round"} and arguments[0] is None:
            return None
        if name == "length":
            return len(arguments[0])
        if name == "count":
            return len(arguments[0])
        if name == "sum":
            return sum(value for value in arguments[0] if value is not None)
        if name == "average":
            values = arguments[0]
            if not isinstance(values, (list, tuple)):
                raise ValueError("average requires exact numeric values")
            values = [value for value in values if value is not None]
            if not values:
                return None
            if any(
                isinstance(value, bool) or not isinstance(value, (int, Decimal))
                for value in values
            ):
                raise ValueError("average requires exact numeric values")
            total = sum(values)
            return Decimal(total) / Decimal(len(values))
        if name == "any":
            return any(arguments[0])
        if name == "all":
            return all(arguments[0])
        if name == "round":
            return round(*arguments)
        if name in {"min", "max"}:
            function = min if name == "min" else max
            if len(arguments) == 1 and isinstance(arguments[0], (list, tuple)):
                values = [value for value in arguments[0] if value is not None]
                return function(values) if values else None
            return function(*arguments)
        raise ValueError(f"unsupported function {name}")


def _scalar_value(name: str, arguments: list[Any]) -> Any:
    """What a scalar function answers for values in hand.

    A value that is not there answers nothing, except where the function
    exists to ask about exactly that: `concat` reads it as empty text and
    `is_empty` says yes. The SQL translator gives the same answers.
    """

    if name == "concat":
        return "".join("" if value is None else str(value) for value in arguments)
    value = arguments[0]
    if name == "is_empty":
        return value is None or value == ""
    if value is None:
        return None
    if name == "pad_left":
        fill = arguments[2] if len(arguments) == 3 else " "
        return str(value).rjust(arguments[1], fill)
    if name == "year":
        return value.year
    if name == "month":
        return value.month
    if name == "day":
        return value.day
    if name == "to_date":
        return value.date() if isinstance(value, datetime) else value
    if name == "add_days":
        return None if arguments[1] is None else value + timedelta(days=arguments[1])
    if name == "start_of_week":
        return value - timedelta(days=value.weekday())
    raise ValueError(f"unsupported function {name}")


def _written_before_the_row(node: ast.expr) -> bool:
    """Whether SQL is handed this operand's value rather than a column.

    ``null`` and a ``$`` parameter are bound before any row is read; the
    translator turns ``== null`` against either into IS NULL. Anything that
    reads the row is a column, and meets a null there as unknown.
    """

    if isinstance(node, ast.Attribute):
        # `$this.customer`: bound before the row, like any parameter.
        return _attribute_parts(node)[:1] == (THIS,)
    return isinstance(node, ast.Name) and (
        node.id == "null" or node.id.startswith("__tide_parameter_")
    )


def _lookup(value: Any, name: str) -> Any:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return value.get(name)
    raise ValueError(f"cannot traverse {type(value).__name__}")


def _operator_name(node: ast.cmpop) -> str:
    names = {ast.In: "in", ast.NotIn: "not in", ast.Is: "is", ast.IsNot: "is not"}
    return names.get(type(node), type(node).__name__)


class _ExpressionPathCollector(ast.NodeVisitor):
    def __init__(self) -> None:
        self.paths: set[tuple[str, ...]] = set()

    def visit_Attribute(self, node: ast.Attribute) -> None:
        parts = _attribute_parts(node)
        if parts:
            self.paths.add(parts)

    def visit_Name(self, node: ast.Name) -> None:
        self.paths.add((node.id,))

    def visit_Call(self, node: ast.Call) -> None:
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "any"
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Name)
        ):
            # A filtered fold reads its condition on the folded rows.
            collection = node.args[0].id
            self.paths.add((collection,))
            rows = _ExpressionPathCollector()
            rows.visit(node.args[1])
            self.paths.update(
                (collection, *path)
                for path in rows.paths
                if not path[0].startswith("__tide_parameter_")
            )
            return
        for argument in node.args:
            self.visit(argument)
        for keyword in node.keywords:
            self.visit(keyword.value)


def expression_paths(expression: str) -> tuple[tuple[str, ...], ...]:
    """Return the record paths an expression reads.

    Policy criteria may name a ``$`` parameter, which is not valid Python, so
    apply the same rewrite the evaluators use and drop the results: a parameter
    is supplied by the caller, not read from the record.
    """

    rewritten = PARAMETER_PATTERN.sub(r"__tide_parameter_\1", expression)
    collector = _ExpressionPathCollector()
    collector.visit(ast.parse(rewritten, mode="eval"))
    return tuple(
        sorted(
            path
            for path in collector.paths
            if not path[0].startswith("__tide_parameter_")
        )
    )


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


def _field_type(field_type: str, target: str | None) -> str:
    normalized = _normalized_type(field_type)
    if field_type == "collection":
        return f"collection[{target or 'unknown'}]"
    if field_type == "reference":
        return f"reference[{target or 'unknown'}]"
    return normalized


def _normalized_type(value: str) -> str:
    # A uuid reads as a string in expressions so a policy can compare an
    # identity with a literal or a principal attribute; it has no arithmetic
    # or ordering meaning of its own that an expression could use.
    return {
        "choice": "string",
        "uuid": "string",
        "datetime": "datetime",
        "boolean": "boolean",
    }.get(value, value)


def _collection_item(value: str) -> str:
    return value[11:-1] if value.startswith("collection[") and value.endswith("]") else value


def _unify(values: list[str]) -> str:
    known = {value for value in values if value not in {"unknown", "null"}}
    if not known:
        return "unknown"
    if known <= NUMERIC_TYPES:
        return "decimal" if "decimal" in known else "integer"
    return next(iter(known)) if len(known) == 1 else "unknown"


def _compatible(actual: str, expected: str) -> bool:
    expected = _normalized_type(expected)
    actual = _collection_item(actual)
    if actual in {"unknown", "null"}:
        return True
    if expected == actual:
        return True
    return expected == "decimal" and actual == "integer"


def _comparable(left: str, right: str) -> bool:
    if "unknown" in {left, right} or "null" in {left, right}:
        return True
    if left == right:
        return True
    return left in NUMERIC_TYPES and right in NUMERIC_TYPES
