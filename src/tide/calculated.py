"""Calculated fields a query can ask about, worked out over a row in hand.

A virtual computed field whose expression is one value from one row is
marked ``queryable`` by the compiler. A database computes it where the rows
are read; this module is the other half -- the same value worked out in
Python, for the record a person reads and for a repository that holds plain
rows. Both halves answer at the scale a decimal field declares, so the
value shown is the value a filter compares.

It sits beside ``tide.appearance`` and ``tide.temporal`` for their reason:
the repositories and the records service both need it, and neither may
import the other.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable, Mapping, MutableMapping

from tide.compiler.expressions import (
    EVALUATION_ERRORS,
    evaluate_expression,
    expression_paths,
)
from tide.compiler.normalized import NormalizedEntity, collection_is_owned

Walk = tuple[tuple[str, str], ...]
"""Reference hops from a row: each a reference field and the entity it targets."""

_STORED_VALUE = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*")


@dataclass(frozen=True, slots=True)
class CalculationStep:
    """One calculated field to work out, and the row to work it out on.

    ``prefix`` names the reference fields walked from the root row to reach
    that row; empty is the root itself.
    """

    prefix: tuple[str, ...]
    name: str
    expression: str
    field_type: str
    scale: int | None
    # Worked out where the rows are: a field that folds its entity's own
    # associated collection, or a value on each of those rows. A reader
    # holding only the record takes the database's answer for these.
    database: bool = False

    @property
    def reads_a_stored_value(self) -> bool:
        """Whether the expression only names a value some row stores.

        Such a value already has the shape its own column gave it, and is
        handed on as it is -- by the SQL translator too.
        """

        return _STORED_VALUE.fullmatch(self.expression.strip()) is not None


@dataclass(frozen=True, slots=True)
class AssociatedRows:
    """An associated collection a rule reads: ``source.field``.

    Its rows are the target's own, found by the reference that points back:
    every ``target`` row whose ``inverse`` names the ``source`` row's
    ``key``. They are read to work a rule out, never to be shown.
    """

    source: str
    field: str
    target: str
    inverse: str
    key: str


@dataclass(frozen=True, slots=True)
class CalculatedField:
    """A queryable calculated field of one entity, ready to be worked out.

    ``walks`` are the reference chains its expression reaches through, each
    to be loaded onto a copy of the row first; ``steps`` are the calculated
    fields it is built from, innermost first, ending with the field itself.
    ``collections`` are the associated rows the database answers it from:
    a store holding plain rows lays them on a copy of the row first.
    """

    name: str
    walks: tuple[Walk, ...]
    steps: tuple[CalculationStep, ...]
    collections: tuple[AssociatedRows, ...] = ()


def calculated_fields(
    entity: NormalizedEntity,
    entities: Mapping[str, NormalizedEntity],
) -> tuple[CalculatedField, ...]:
    """Every queryable calculated field ``entity`` declares."""

    result: list[CalculatedField] = []
    for field in entity.fields.values():
        shape = field.metadata.get("queryable")
        if shape is None:
            continue
        reads = tuple(
            (tuple((str(hop), str(target)) for hop, target in hops), str(name))
            for hops, name in shape["reads"]
        )
        steps = [
            _step(entity, entities, tuple(str(part) for part in prefix), str(name))
            for prefix, name, _expression in shape["computes"]
        ]
        steps.append(_step(entity, entities, (), field.name))
        result.append(
            CalculatedField(
                name=field.name,
                walks=tuple(dict.fromkeys(hops for hops, _name in reads)),
                steps=tuple(steps),
                collections=tuple(
                    AssociatedRows(
                        source=entity.name,
                        field=str(name),
                        target=str(target),
                        inverse=str(entity.fields[str(name)].metadata["inverse"]),
                        key=entity.primary_key.name,
                    )
                    for name, target in shape.get("collections", ())
                ),
            )
        )
    return tuple(result)


def expression_walks(
    entity: NormalizedEntity,
    entities: Mapping[str, NormalizedEntity],
    expressions: Iterable[object],
) -> dict[Walk, frozenset[str]]:
    """The hops ``expressions`` read through from a row of ``entity``.

    Every prefix of every path, each mapped to the field names read on the
    row it reaches -- the next hop, or the value at the end. A hop is a
    reference, to be followed, or an owned collection, whose rows are in
    hand and are walked on from each. An associated collection ends a walk:
    its rows are not part of the record, and a rule counting them reads a
    calculated field the database answers. A path that walks nothing -- a
    field of the row itself, an owned collection's values -- adds nothing.
    """

    reads: dict[Walk, set[str]] = {}
    for expression in expressions:
        if not expression:
            continue
        for path in expression_paths(str(expression)):
            current = entity
            hops: list[tuple[str, str]] = []
            for depth, part in enumerate(path):
                if hops:
                    reads.setdefault(tuple(hops), set()).add(part)
                field = current.fields.get(part)
                if depth == len(path) - 1 or field is None or not field.target_entity:
                    break
                if field.metadata["type"] == "collection" and not collection_is_owned(
                    field
                ):
                    break
                if field.metadata["type"] not in {"reference", "collection"}:
                    break
                hops.append((part, str(field.target_entity)))
                current = entities[str(field.target_entity)]
    return {
        walk: frozenset(names)
        for walk, names in reads.items()
        if any(
            entities[source].fields[hop].metadata["type"] == "reference"
            for source, (hop, _target) in zip(
                (entity.name, *(target for _hop, target in walk)), walk
            )
        )
    }


def _step(
    entity: NormalizedEntity,
    entities: Mapping[str, NormalizedEntity],
    prefix: tuple[str, ...],
    name: str,
) -> CalculationStep:
    owner = entity
    through_collection = False
    for hop in prefix:
        through = owner.fields[hop]
        through_collection = through_collection or (
            through.metadata["type"] == "collection"
        )
        owner = entities[str(through.target_entity)]
    metadata = owner.fields[name].metadata
    scale = metadata.get("scale")
    shape = metadata.get("queryable")
    return CalculationStep(
        prefix=prefix,
        name=name,
        expression=str(metadata["computed"]["expression"]),
        field_type=str(metadata["type"]),
        scale=scale if isinstance(scale, int) else None,
        database=through_collection
        or (isinstance(shape, Mapping) and bool(shape.get("database"))),
    )


def calculate(
    field: CalculatedField,
    subject: MutableMapping[str, Any],
    *,
    database_answered: bool = False,
) -> Any:
    """Work ``field`` out on ``subject``, a row with its walks followed.

    ``subject`` is written to: every step leaves its answer on the row it
    was worked out on, which is how a later step reads an earlier one. A
    row a walk did not reach leaves nothing to work out, and whatever
    reads it finds nothing there. A step through a collection is worked
    out on each of its rows.

    ``database_answered`` says the database's answers are already on the
    subject -- a reader holding the record, not the rows it counts -- so
    the steps only the rows can answer are left as they are.
    """

    for step in field.steps:
        if database_answered and step.database:
            continue
        for node in _rows_at(subject, step.prefix):
            node[step.name] = _answer(step, node)
    return subject.get(field.name)


def _rows_at(
    subject: MutableMapping[str, Any], prefix: tuple[str, ...]
) -> list[MutableMapping[str, Any]]:
    nodes: list[Any] = [subject]
    for hop in prefix:
        reached: list[Any] = []
        for node in nodes:
            value = node.get(hop) if isinstance(node, MutableMapping) else None
            if isinstance(value, (list, tuple)):
                reached.extend(value)
            elif value is not None:
                reached.append(value)
        nodes = reached
    return [node for node in nodes if isinstance(node, MutableMapping)]


def _answer(step: CalculationStep, row: Mapping[str, Any]) -> Any:
    try:
        value = evaluate_expression(step.expression, row)
    except EVALUATION_ERRORS:
        # A value this row's stored fields defeat -- a zero divisor in a
        # row TIDE did not write -- reads as empty. A missing value does not
        # get here: it answers as SQL answers it.
        return None
    if step.reads_a_stored_value:
        return value
    return shaped(value, step.field_type, step.scale)


def shaped(value: Any, field_type: str, scale: int | None) -> Any:
    """A calculated value in the shape its field declares.

    A decimal is rounded to the declared scale, half away from zero -- what
    ``ROUND`` answers on SQL Server and SQLite alike -- so a division reads
    as ``166.6667`` to a person, to a sort and to a filter.
    """

    if (
        field_type == "decimal"
        and scale is not None
        and isinstance(value, (int, Decimal))
        and not isinstance(value, bool)
    ):
        return Decimal(value).quantize(
            Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP
        )
    return value
