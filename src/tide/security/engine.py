"""Permission and policy enforcement over the normalized application model."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from tide.compiler.expressions import evaluate_expression, expression_paths
from tide.compiler.normalized import (
    ApplicationModel,
    NormalizedEntity,
    collection_is_associated,
)
from tide.runtime.context import Principal, RequestContext
from tide.runtime.errors import AuthorizationError


@dataclass(frozen=True, slots=True)
class ProtectedValue:
    def __repr__(self) -> str:
        return "ProtectedValue"


PROTECTED = ProtectedValue()


def criteria_reads_associated(
    model: ApplicationModel, entity: str, criteria: str
) -> bool:
    """Whether ``criteria`` over ``entity`` steps onto an associated collection.

    Through references or not: ``count(customer.invoices)`` on an invoice
    reads rows no record in hand holds as surely as ``count(invoices)`` on
    the customer does.
    """

    for path in expression_paths(criteria):
        current: NormalizedEntity | None = model.entity(entity)
        for part in path:
            field = current.fields.get(part) if current is not None else None
            if field is None:
                break
            if collection_is_associated(field):
                return True
            current = (
                model.entity(field.target_entity) if field.target_entity else None
            )
    return False


class SecurityEngine:
    def __init__(self, model: ApplicationModel) -> None:
        self.model = model
        self._associated_reads: dict[tuple[str, str], bool] = {}

    def effective_permissions(self, principal: Principal) -> frozenset[str]:
        permissions = set(principal.permissions)
        for role in principal.roles:
            permissions.update(self.model.roles.get(role, ()))
        return frozenset(permissions)

    def has_permission(self, context: RequestContext, permission: str | None) -> bool:
        return permission is not None and permission in self.effective_permissions(context.principal)

    def authorize_entity(self, entity: NormalizedEntity, operation: str, context: RequestContext) -> None:
        if not self.can_access_entity(entity, operation, context):
            raise AuthorizationError(
                f"{context.principal.identifier!r} may not {operation} {entity.name}"
            )

    def can_access_entity(
        self,
        entity: NormalizedEntity,
        operation: str,
        context: RequestContext,
    ) -> bool:
        permissions = entity.metadata.get("permissions", {})
        return self.has_permission(context, permissions.get(operation))

    def authorize_action(self, entity: NormalizedEntity, action: Mapping[str, Any], context: RequestContext) -> None:
        if not self.can_execute_action(action, context):
            raise AuthorizationError(
                f"{context.principal.identifier!r} may not execute this action on {entity.name}"
            )

    def can_execute_action(
        self,
        action: Mapping[str, Any],
        context: RequestContext,
    ) -> bool:
        return bool(
            action.get("unrestricted") is True
            or self.has_permission(context, action.get("permission"))
        )

    def authorize_report(
        self,
        report_name: str,
        report: Mapping[str, Any],
        context: RequestContext,
    ) -> None:
        if not self.can_access_report(report, context):
            raise AuthorizationError(
                f"{context.principal.identifier!r} may not generate report {report_name}"
            )

    def can_access_report(
        self,
        report: Mapping[str, Any],
        context: RequestContext,
    ) -> bool:
        return bool(
            report.get("unrestricted") is True
            or self.has_permission(context, report.get("permission"))
        )

    def can_read_field(self, entity: str, field: str, context: RequestContext) -> bool:
        return self._can_read_field(entity, field, context, frozenset())

    def can_write_field(self, entity: str, field: str, context: RequestContext) -> bool:
        permission = self._field_permission(entity, field, "write")
        return permission is None or self.has_permission(context, permission)

    def policy_parameters(self, context: RequestContext) -> Mapping[str, Any]:
        """Return the values a row policy may name with ``$``.

        Criteria that can only see the record cannot express ownership, which
        is the common case for row security. These bind as parameters rather
        than being substituted into the expression text, so the SQL adapter
        sends them as bound values and never builds a predicate from a string.
        """

        return {"principal": context.principal.identifier}

    def row_allowed(
        self,
        entity: str,
        operation: str,
        record: Mapping[str, Any],
        context: RequestContext,
        *,
        include_soft_delete: bool = True,
    ) -> bool:
        """Whether ``record`` meets the criteria a row in hand can answer.

        A criterion reading rows the record does not hold -- an associated
        collection -- is not among them: the repository answered it when
        the row was read, and is asked again where it was not
        (``answered_criteria``).
        """

        parameters = self.policy_parameters(context)
        return all(
            bool(evaluate_expression(criteria, record, parameters=parameters))
            for criteria in self.row_criteria(
                entity, operation, include_soft_delete=include_soft_delete
            )
            if not self.reads_associated(entity, criteria)
        )

    def answered_criteria(self, entity: str, operation: str) -> tuple[str, ...]:
        """The criteria for ``operation`` only the repository can answer.

        They read an associated collection, whose rows are the target's
        own and never part of a record in hand (D2a).
        """

        return tuple(
            criteria
            for criteria in self.row_criteria(entity, operation)
            if self.reads_associated(entity, criteria)
        )

    def reads_associated(self, entity: str, criteria: str) -> bool:
        """Whether ``criteria`` over ``entity`` reads an associated collection."""

        key = entity, criteria
        cached = self._associated_reads.get(key)
        if cached is None:
            cached = criteria_reads_associated(self.model, entity, criteria)
            self._associated_reads[key] = cached
        return cached

    def row_criteria(
        self,
        entity: str,
        operation: str,
        *,
        include_soft_delete: bool = True,
    ) -> tuple[str, ...]:
        """The criteria a row must meet for ``operation``.

        A declared soft-delete marker arrives here as a policy the compiler
        derived, so every caller excludes deleted rows without knowing the
        feature exists. ``include_soft_delete=False`` is for the one reader
        that must still see them: naming what a stored reference points at.
        """

        matching = [
            policy
            for policy in self.model.row_policies
            if policy["entity"] == entity
            and operation in policy["operations"]
            and (include_soft_delete or policy.get("derived") != "soft_delete")
        ]
        return tuple(str(policy["criteria"]) for policy in matching)

    def soft_delete_criteria(self, entity: str) -> tuple[str, ...]:
        """What "this row is live" means for ``entity``; empty if undeclared."""

        return tuple(
            str(policy["criteria"])
            for policy in self.model.row_policies
            if policy["entity"] == entity
            and policy.get("derived") == "soft_delete"
        )

    def require_row(
        self,
        entity: str,
        operation: str,
        record: Mapping[str, Any],
        context: RequestContext,
    ) -> None:
        if not self.row_allowed(entity, operation, record, context):
            raise AuthorizationError(
                f"{context.principal.identifier!r} may not {operation} this {entity} record"
            )

    def _field_permission(self, entity: str, field: str, operation: str) -> str | None:
        for policy in self.model.field_policies:
            if policy["entity"] == entity and policy["field"] == field:
                return policy.get(operation)
        return None

    def _can_read_field(
        self,
        entity_name: str,
        field_name: str,
        context: RequestContext,
        visited: frozenset[tuple[str, str]],
    ) -> bool:
        key = entity_name, field_name
        if key in visited:
            return True
        permission = self._field_permission(entity_name, field_name, "read")
        if permission is not None and not self.has_permission(context, permission):
            return False
        entity = self.model.entity(entity_name)
        field = entity.fields[field_name]
        computed = field.metadata.get("computed")
        if not computed:
            return True
        visited = visited | {key}
        for dependency in field.dependencies:
            current_entity = entity
            parts = dependency.split(".")
            for index, part in enumerate(parts):
                if not self._can_read_field(current_entity.name, part, context, visited):
                    return False
                dependency_field = current_entity.fields[part]
                if index < len(parts) - 1 and dependency_field.target_entity:
                    current_entity = self.model.entity(dependency_field.target_entity)
        return True
