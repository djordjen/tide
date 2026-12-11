"""The rows a rule walks to, and the copy of a record it reads them on.

A condition checked on a record in hand -- a validation, a lock, an
appearance rule, an action's condition, a stored calculated field, a
report's expression -- holds a reference as an identity, and a path like
``customer.code`` needs the customer. These are the pieces every reader
of such a condition shares: which hops its expressions walk, the copy of
the record they are laid on, and how to find the rows a walk has reached.
The records service lays rows from its repository, the remote twin from
the server, each as its reader may read them.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from tide.calculated import Walk
from tide.compiler.expressions import expression_paths
from tide.compiler.normalized import (
    NormalizedEntity,
    NormalizedField,
    collection_is_owned,
)
from tide.security.engine import PROTECTED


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


def state_expressions(entity: NormalizedEntity) -> list[Any]:
    """Every condition a record's state on the wire is judged by."""

    return [
        *(field.metadata.get("immutable_when") for field in entity.fields.values()),
        *(rule.get("when") for rule in entity.metadata.get("appearance") or ()),
        *(
            action.get(part)
            for action in entity.actions.values()
            for part in ("visible_when", "enabled_when")
        ),
    ]


def state_walks(
    entity: NormalizedEntity, entities: Mapping[str, NormalizedEntity]
) -> dict[Walk, frozenset[str]]:
    """The hops a record's state is judged through, its lines' locks included.

    Its own conditions (``state_expressions``), and each owned row's
    field locks, walked from the line -- through the collection, which
    is in hand, to whatever the lock reads, the owner it holds
    included.
    """

    walks = dict(expression_walks(entity, entities, state_expressions(entity)))
    for name, field in entity.fields.items():
        if not (collection_is_owned(field) and field.target_entity):
            continue
        target = entities[str(field.target_entity)]
        hop: Walk = ((name, target.name),)
        for walk, names in expression_walks(
            target,
            entities,
            [line.metadata.get("immutable_when") for line in target.fields.values()],
        ).items():
            walks[hop + walk] = walks.get(hop + walk, frozenset()) | names
    return walks


def held_copy(
    entities: Mapping[str, NormalizedEntity],
    entity: NormalizedEntity,
    row: Mapping[str, Any],
) -> dict[str, Any]:
    """A copy of ``row`` and of every owned row in it, each naming its owner.

    The copy a rule reads: a walk lays the rows it reaches on it, and each
    owned row's reference holds the copy of the row that owns it -- the
    owner as it stands in hand, unsaved changes included.
    """

    held = dict(row)
    for name, field in entity.fields.items():
        if not (collection_is_owned(field) and field.target_entity):
            continue
        items = held.get(name)
        if not (
            isinstance(items, list)
            and all(isinstance(item, Mapping) for item in items)
        ):
            continue
        target = entities[str(field.target_entity)]
        inverse = field.metadata.get("inverse")
        copies = [held_copy(entities, target, item) for item in items]
        if inverse is not None:
            for copy in copies:
                copy[inverse] = held
        held[name] = copies
    return held


def rows_reached(
    subjects: Sequence[Mapping[str, Any]], hops: Sequence[tuple[str, str]]
) -> list[dict[str, Any]]:
    """The rows ``hops`` reach from ``subjects``, through laid rows and owned lists."""

    nodes: list[Any] = list(subjects)
    for hop, _target in hops:
        reached: list[Any] = []
        for node in nodes:
            value = node.get(hop) if isinstance(node, dict) else None
            if isinstance(value, list):
                reached.extend(value)
            elif value is not None:
                reached.append(value)
        nodes = reached
    return [node for node in nodes if isinstance(node, dict)]


def this_path_field(
    entities: Mapping[str, NormalizedEntity], entity: NormalizedEntity, path: str
) -> NormalizedField | None:
    """The field a ``$this`` path (or a prefix of one) ends on, or None.

    Each hop before the last is a reference -- the only walk ``$this``
    makes -- so a path that is not one names nothing.
    """

    current = entity
    parts = path.split(".")
    for index, part in enumerate(parts):
        field = current.fields.get(part)
        if field is None:
            return None
        if index == len(parts) - 1:
            return field
        if field.metadata["type"] != "reference" or not field.target_entity:
            return None
        current = entities[str(field.target_entity)]
    return None


def held_this_value(
    entities: Mapping[str, NormalizedEntity],
    entity: NormalizedEntity,
    held: Mapping[str, Any],
    path: str,
) -> Any:
    """What ``$this.<path>`` reads on a held copy whose walks are laid.

    A reference at the end reads as the identity it names, whether it is
    still an identity or a row a walk laid there; a hop that reaches no
    row reads as nothing.
    """

    node: Any = held
    current = entity
    parts = path.split(".")
    for index, part in enumerate(parts):
        if not isinstance(node, Mapping):
            return None
        value = node.get(part)
        if value is PROTECTED:
            return None
        field = current.fields[part]
        target = (
            entities[str(field.target_entity)] if field.target_entity else None
        )
        if index == len(parts) - 1:
            if isinstance(value, Mapping) and target is not None:
                key = next(
                    name
                    for name, candidate in target.fields.items()
                    if candidate.metadata.get("primary_key")
                )
                return value.get(key)
            return value
        if target is None:
            return None
        node, current = value, target
    return None


def unfollowed(value: Any) -> bool:
    """Whether a reference holds an identity still to be followed."""

    return (
        value is not None
        and value is not PROTECTED
        and not isinstance(value, (Mapping, list, tuple))
    )
