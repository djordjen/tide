"""Generate a read-only OpenAPI preview from a compiled application model.

The preview intentionally has no dependency on FastAPI.  It gives adapters and
developers one deterministic contract while the HTTP runtime remains a later
milestone.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import re
from types import MappingProxyType
from typing import Annotated, Any, ForwardRef, Literal, Mapping
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, create_model
from pydantic.json_schema import models_json_schema

from tide.labels import humanize as _humanize
from tide.temporal import parse_duration
from tide.compiler.normalized import (
    ApplicationModel,
    NormalizedEntity,
    NormalizedField,
    collection_is_associated,
)
from tide.model.source import TideEmphasis, TideSummaryFunction

OPENAPI_VERSION = "3.1.0"
DEFAULT_BASE_PATH = "/api/v1"
READ_OPERATIONS = frozenset({"list", "get"})
REST_OPERATIONS = frozenset({"list", "get", "create", "update", "delete"})


class TideSummaryValue(BaseModel):
    """One answered aggregate on a query page.

    The value speaks the summarized field's wire type: decimal sums and
    averages travel as strings, counts as integers, date bounds as ISO
    text -- and an aggregate over no values is null, except count, which
    is 0.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    function: TideSummaryFunction
    value: Any = None


class TideRecordAppearance(BaseModel):
    """What an entity's `appearance` rules say about one record.

    Emphasis names, never colours: the renderer owns the palette. Absent
    entirely when no rule matched.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    record: TideEmphasis | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    fields: dict[str, TideEmphasis] | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    hidden: list[str] | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description=(
            "Fields an appearance rule hides on this record. Presentation "
            "only: this is not a permission, and a principal who may read "
            "the field still receives its value."
        ),
    )


class TideRecordActionState(BaseModel):
    """Server-evaluated visibility and enabled state for one action."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    visible: bool
    enabled: bool


class TideApiValidationIssue(BaseModel):
    """One safe field-addressable validation issue."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rule: str
    message: str
    fields: tuple[str, ...] = ()
    severity: str = "error"


class TideProtectionMetadata(BaseModel):
    """Safe per-record wire metadata for fields and domain actions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    protected_fields: list[str] | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    writable_fields: list[str] | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    locked_fields: list[str] | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description=(
            "On a line of an owned collection: the fields its own "
            "immutable_when holds on this line."
        ),
    )
    actions: dict[str, TideRecordActionState] | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    references: dict[str, str] | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
    )
    appearance: TideRecordAppearance | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    notices: tuple[TideApiValidationIssue, ...] | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description=(
            "What a successful write still wants said: info-severity "
            "issues, and the warnings the request acknowledged. Absent on "
            "reads and on writes with nothing to say."
        ),
    )


class TideAttachmentValue(BaseModel):
    """What a record says about the file one of its fields holds.

    Enough to name it and to decide whether to fetch it, and nothing that
    locates it: where the bytes are is the server's business, and the only
    way to read them is the record's own download route.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: str
    filename: str
    # Unknown for a file another store keeps, when the row records no size.
    size: int | None
    content_type: str


class TideApiError(BaseModel):
    """Stable error envelope available to generated adapters."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    message: str
    issues: tuple[TideApiValidationIssue, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
    )


@dataclass(frozen=True, slots=True)
class OpenApiPreview:
    """Generated document and the Pydantic models used to describe it."""

    document: dict[str, Any]
    record_models: Mapping[str, type[BaseModel]]
    page_models: Mapping[str, type[BaseModel]]

    def as_dict(self) -> dict[str, Any]:
        return deepcopy(self.document)


@dataclass(frozen=True, slots=True)
class RestExposure:
    path: str
    operations: frozenset[str]


def build_openapi_preview(
    model: ApplicationModel,
    *,
    base_path: str = DEFAULT_BASE_PATH,
) -> OpenApiPreview:
    """Build read-only Pydantic models and an OpenAPI 3.1 preview.

    Entity exposure remains deny-by-default.  Boolean ``rest: true`` is a safe
    shorthand for both read operations; mapping exposure honors only explicitly
    listed ``list`` and ``get`` operations.  Mutation and action routes are
    deliberately omitted from this milestone even when their future exposure is
    declared in the application model.
    """

    normalized_base_path = _normalize_base_path(base_path)
    exposures = rest_exposures(model)
    record_models = _build_record_models(model)
    page_models = _build_page_models(record_models, exposures)
    schemas = _component_schemas(record_models, page_models, exposures)
    paths = _paths(
        model,
        exposures,
        normalized_base_path,
        record_models,
        page_models,
    )
    document: dict[str, Any] = {
        "openapi": OPENAPI_VERSION,
        "info": {
            "title": f"{model.name} API",
            "version": model.version,
            "description": (
                "Read-only TIDE API preview generated from the compiled application "
                "model. Runtime HTTP hosting is not enabled by this document."
            ),
        },
        "paths": paths,
        "components": {
            "schemas": schemas,
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": (
                        "The hosting adapter maps the authenticated identity to a TIDE "
                        "Principal and reauthorizes every operation."
                    ),
                }
            },
        },
        "x-tide": {
            "preview": True,
            "read_only": True,
            "schema_version": model.schema_version,
        },
    }
    return OpenApiPreview(
        document=document,
        record_models=MappingProxyType(record_models),
        page_models=MappingProxyType(page_models),
    )


def generate_openapi(
    model: ApplicationModel,
    *,
    base_path: str = DEFAULT_BASE_PATH,
) -> dict[str, Any]:
    """Return just the generated OpenAPI document."""

    return build_openapi_preview(model, base_path=base_path).as_dict()


def _build_record_models(
    model: ApplicationModel,
) -> dict[str, type[BaseModel]]:
    component_names = {
        entity_name: _component_name(entity_name, "Record")
        for entity_name in model.entities
    }
    if len(set(component_names.values())) != len(component_names):
        raise ValueError("entity names produce duplicate API component names")

    result: dict[str, type[BaseModel]] = {}
    for entity_name, entity in model.entities.items():
        fields: dict[str, tuple[Any, Any]] = {}
        used_names: set[str] = set()
        for index, (field_name, field) in enumerate(entity.fields.items()):
            if collection_is_associated(field):
                # Not part of the record: read as a page of its own entity.
                continue
            internal_name = _model_field_name(field_name, index, used_names)
            used_names.add(internal_name)
            annotation = _field_annotation(model, field, component_names) | None
            fields[internal_name] = (
                annotation,
                Field(
                    ...,
                    alias=field_name,
                    title=str(field.metadata.get("label") or _humanize(field_name)),
                    description=_field_description(field),
                ),
            )
        metadata_name = _model_field_name("tide_metadata", len(fields), used_names)
        fields[metadata_name] = (
            TideProtectionMetadata | None,
            Field(
                default=None,
                alias="_tide",
                title="TIDE metadata",
                description=(
                    "Safe per-record protected-field and workflow-aware "
                    "writable-field hints. Mutation routes reauthorize every request."
                ),
            ),
        )
        result[entity_name] = create_model(
            component_names[entity_name],
            __config__=ConfigDict(
                extra="forbid",
                frozen=True,
                populate_by_name=True,
                regex_engine="python-re",
            ),
            __module__=__name__,
            **fields,
        )

    namespace: dict[str, Any] = {
        generated.__name__: generated for generated in result.values()
    }
    namespace["TideProtectionMetadata"] = TideProtectionMetadata
    for generated in result.values():
        generated.model_rebuild(_types_namespace=namespace)
    return result


def _build_page_models(
    record_models: Mapping[str, type[BaseModel]],
    exposures: Mapping[str, RestExposure],
) -> dict[str, type[BaseModel]]:
    pages: dict[str, type[BaseModel]] = {}
    for entity_name, exposure in exposures.items():
        if "list" not in exposure.operations:
            continue
        record_model = record_models[entity_name]
        pages[entity_name] = create_model(
            _component_name(entity_name, "Page"),
            __config__=ConfigDict(extra="forbid", frozen=True),
            __module__=__name__,
            records=(list[record_model], ...),
            next_cursor=(
                str | None,
                Field(
                    default=None,
                    description=(
                        "Opaque continuation token. Repeat the same query shape when "
                        "requesting the next page."
                    ),
                ),
            ),
            summaries=(
                list[TideSummaryValue] | None,
                Field(
                    default=None,
                    description=(
                        "Each requested aggregate beside its value, computed over "
                        "the whole filtered set rather than this page. Null when "
                        "the query asked for none."
                    ),
                ),
            ),
        )
    return pages


def _component_schemas(
    record_models: Mapping[str, type[BaseModel]],
    page_models: Mapping[str, type[BaseModel]],
    exposures: Mapping[str, RestExposure],
) -> dict[str, Any]:
    schema_models: list[type[BaseModel]] = []
    for entity_name, exposure in exposures.items():
        if exposure.operations:
            schema_models.append(record_models[entity_name])
        if "list" in exposure.operations:
            schema_models.append(page_models[entity_name])
    if schema_models:
        schema_models.append(TideApiError)
    unique_models = list(dict.fromkeys(schema_models))
    if not unique_models:
        return {}
    _roots, definitions = models_json_schema(
        [(generated, "serialization") for generated in unique_models],
        by_alias=True,
        ref_template="#/components/schemas/{model}",
    )
    return dict(definitions.get("$defs", {}))


def _paths(
    model: ApplicationModel,
    exposures: Mapping[str, RestExposure],
    base_path: str,
    record_models: Mapping[str, type[BaseModel]],
    page_models: Mapping[str, type[BaseModel]],
) -> dict[str, Any]:
    paths: dict[str, Any] = {}
    for entity_name, exposure in exposures.items():
        if not exposure.operations:
            continue
        entity = model.entity(entity_name)
        resource_path = f"{base_path}/{exposure.path}"
        tag = entity.label
        if "list" in exposure.operations:
            paths[resource_path] = {
                "get": {
                    "operationId": f"list{_component_name(entity_name)}",
                    "summary": f"List {entity.label}",
                    "tags": [tag],
                    "security": [{"bearerAuth": []}],
                    "parameters": [_limit_parameter(), _cursor_parameter()],
                    "responses": {
                        "200": _json_response(
                            "A secured page of records",
                            page_models[entity_name].__name__,
                        ),
                        "400": _error_response("Invalid query or cursor"),
                        "401": _error_response("Authentication required"),
                        "403": _error_response("Operation not permitted"),
                    },
                    "x-tide-entity": entity_name,
                    "x-tide-operation": "list",
                }
            }
        if "get" in exposure.operations:
            primary_key = _primary_key(entity)
            item_path = f"{resource_path}/{{{primary_key.name}}}"
            paths[item_path] = {
                "get": {
                    "operationId": f"get{_component_name(entity_name)}",
                    "summary": f"Get one {entity.label}",
                    "tags": [tag],
                    "security": [{"bearerAuth": []}],
                    "parameters": [_identity_parameter(model, primary_key)],
                    "responses": {
                        "200": _json_response(
                            "A secured record",
                            record_models[entity_name].__name__,
                        ),
                        "401": _error_response("Authentication required"),
                        "403": _error_response("Operation not permitted"),
                        "404": _error_response("Record not found"),
                    },
                    "x-tide-entity": entity_name,
                    "x-tide-operation": "get",
                }
            }
    return paths


def rest_exposures(
    model: ApplicationModel,
    *,
    allowed_operations: frozenset[str] = READ_OPERATIONS,
) -> dict[str, RestExposure]:
    """Return validated REST exposure, restricted to adapter capabilities."""

    result: dict[str, RestExposure] = {}
    claimed_paths: dict[str, str] = {}
    for entity_name, entity in model.entities.items():
        rest = entity.metadata.get("expose", {}).get("rest", False)
        if rest is False or rest is None:
            continue
        if rest is True:
            configured_path = None
            operations = READ_OPERATIONS & allowed_operations
        elif isinstance(rest, Mapping):
            configured_path = rest.get("path")
            operations = frozenset(rest.get("operations", ())) & allowed_operations
        else:
            raise ValueError(f"invalid REST exposure for {entity_name}")
        path = _normalize_resource_path(
            str(configured_path) if configured_path is not None else None,
            entity_name,
        )
        previous = claimed_paths.get(path)
        if previous is not None:
            raise ValueError(
                f"REST path {path!r} is shared by {previous} and {entity_name}"
            )
        claimed_paths[path] = entity_name
        result[entity_name] = RestExposure(path=path, operations=operations)
    return result


def _field_annotation(
    model: ApplicationModel,
    field: NormalizedField,
    component_names: Mapping[str, str],
) -> Any:
    field_type = str(field.metadata["type"])
    if field_type == "collection":
        if field.target_entity is None:
            raise ValueError(f"collection field {field.name!r} has no target")
        return list[ForwardRef(component_names[field.target_entity])]
    if field_type == "reference":
        if field.target_entity is None:
            raise ValueError(f"reference field {field.name!r} has no target")
        target_key = _primary_key(model.entity(field.target_entity))
        return _read_scalar_annotation(target_key)
    return _read_scalar_annotation(field)


_READ_ANNOTATIONS: dict[str, Any] = {
    "string": str,
    "choice": str,
    "integer": int,
    "decimal": Decimal,
    "boolean": bool,
    "date": date,
    "datetime": datetime,
    "time": time,
    "duration": timedelta,
    "uuid": UUID,
    # A file reads as what it is and writes as the key that names it: the
    # two directions are deliberately different shapes, because a client
    # can only ever send a key it was given by an upload.
    "file": TideAttachmentValue,
}


def _read_scalar_annotation(field: NormalizedField) -> Any:
    """The type a stored value has, without the write-side promises.

    TIDE reads rows it did not write: a legacy status outside the declared
    choices, an empty required string or a value past a declared bound must
    come back as stored, not turn its record -- and every page holding
    it -- into a server fault. The constraints stay on the writable models,
    where they are the contract this deployment actually enforces.
    """

    annotation = _READ_ANNOTATIONS.get(str(field.metadata["type"]))
    if annotation is None:
        raise ValueError(
            f"unsupported API field type {field.metadata['type']!r}"
        )
    return annotation


def _scalar_annotation(field: NormalizedField) -> Any:
    metadata = field.metadata
    field_type = str(metadata["type"])
    constraints: dict[str, Any] = {}
    if metadata.get("minimum") is not None:
        constraints["ge"] = metadata["minimum"]
    if metadata.get("maximum") is not None:
        constraints["le"] = metadata["maximum"]

    if field_type == "string":
        if metadata.get("required"):
            constraints["min_length"] = 1
        if metadata.get("length") is not None:
            constraints["max_length"] = metadata["length"]
        edit_mask = metadata.get("edit_mask")
        if isinstance(edit_mask, Mapping):
            constraints["pattern"] = rf"^(?:{edit_mask['regex']})$"
        annotation: Any = str
    elif field_type == "choice":
        choices = tuple(metadata.get("choices", ()))
        annotation = Literal.__getitem__(choices)
    elif field_type == "integer":
        annotation = int
    elif field_type == "decimal":
        if metadata.get("precision") is not None:
            constraints["max_digits"] = metadata["precision"]
        if metadata.get("scale") is not None:
            constraints["decimal_places"] = metadata["scale"]
        annotation = Decimal
    elif field_type == "boolean":
        annotation = bool
    elif field_type == "date":
        annotation = date
    elif field_type == "datetime":
        annotation = datetime
    elif field_type == "time":
        annotation = time
    elif field_type == "duration":
        # ISO 8601 is the wire form; what a person types (`1:30`) is
        # accepted on the way in through the one codec every layer shares.
        annotation = Annotated[timedelta, BeforeValidator(_duration_input)]
    elif field_type == "uuid":
        annotation = UUID
    elif field_type == "file":
        # A write names an attachment by the key its upload answered with.
        constraints["min_length"] = 36
        constraints["max_length"] = 36
        annotation = str
    else:
        raise ValueError(f"unsupported API field type {field_type!r}")
    if constraints:
        return Annotated[annotation, Field(**constraints)]
    return annotation


def _duration_input(value: Any) -> Any:
    """Read a typed duration the way `tide.temporal` does, or step aside.

    A value the codec cannot read is handed on untouched so the model's own
    validation names the problem in the envelope every other field uses.
    """

    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        try:
            return parse_duration(value)
        except ValueError:
            return value
    return value


def writable_scalar_annotation(
    model: ApplicationModel,
    field: NormalizedField,
) -> Any:
    """Return the typed wire annotation for a writable scalar/reference field."""

    if field.metadata["type"] == "reference":
        if field.target_entity is None:
            raise ValueError(f"reference field {field.name!r} has no target")
        return _scalar_annotation(_primary_key(model.entity(field.target_entity)))
    if field.metadata["type"] == "collection":
        raise ValueError("collection inputs require a nested writable model")
    return _scalar_annotation(field)


def _identity_parameter(
    model: ApplicationModel,
    primary_key: NormalizedField,
) -> dict[str, Any]:
    schema = _identity_schema(model, primary_key)
    return {
        "name": primary_key.name,
        "in": "path",
        "required": True,
        "description": "Record identity",
        "schema": schema,
    }


def _identity_schema(
    model: ApplicationModel,
    field: NormalizedField,
) -> dict[str, Any]:
    field_type = str(field.metadata["type"])
    if field_type == "reference" and field.target_entity:
        return _identity_schema(model, _primary_key(model.entity(field.target_entity)))
    if field_type == "integer":
        result: dict[str, Any] = {"type": "integer"}
    elif field_type in {"string", "choice"}:
        result = {"type": "string"}
        if field_type == "choice":
            result["enum"] = list(field.metadata.get("choices", ()))
        if field.metadata.get("length") is not None:
            result["maxLength"] = field.metadata["length"]
    elif field_type == "decimal":
        result = {"type": "string", "format": "decimal"}
    else:
        raise ValueError(f"unsupported primary-key API type {field_type!r}")
    if field.metadata.get("minimum") is not None and result["type"] != "string":
        result["minimum"] = field.metadata["minimum"]
    if field.metadata.get("maximum") is not None and result["type"] != "string":
        result["maximum"] = field.metadata["maximum"]
    return result


def _limit_parameter() -> dict[str, Any]:
    return {
        "name": "limit",
        "in": "query",
        "required": False,
        "description": "Maximum records in this page.",
        "schema": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
    }


def _cursor_parameter() -> dict[str, Any]:
    return {
        "name": "cursor",
        "in": "query",
        "required": False,
        "description": "Opaque continuation token returned by the previous page.",
        "schema": {"type": "string", "minLength": 1},
    }


def _json_response(description: str, component: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {
            "application/json": {
                "schema": {"$ref": f"#/components/schemas/{component}"}
            }
        },
    }


def _error_response(description: str) -> dict[str, Any]:
    return _json_response(description, TideApiError.__name__)


def _primary_key(entity: NormalizedEntity) -> NormalizedField:
    return entity.primary_key


def _normalize_base_path(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("/"):
        raise ValueError("API base path must start with '/'")
    normalized = value.rstrip("/")
    if not normalized or not _valid_literal_path(normalized[1:]):
        raise ValueError("API base path must contain a literal path")
    return normalized


def _normalize_resource_path(value: str | None, entity_name: str) -> str:
    path = value or _default_resource_path(entity_name)
    path = path.strip("/")
    if not _valid_literal_path(path):
        raise ValueError(f"invalid REST path {path!r} for {entity_name}")
    return path


def _valid_literal_path(path: str) -> bool:
    return bool(path) and all(
        segment not in {"", ".", ".."}
        and re.fullmatch(r"[A-Za-z0-9._~-]+", segment) is not None
        for segment in path.split("/")
    )


def _default_resource_path(entity_name: str) -> str:
    return "/".join(_kebab_case(part) for part in entity_name.split("."))


def _component_name(entity_name: str, suffix: str = "") -> str:
    return "".join(_pascal_case(part) for part in entity_name.split(".")) + suffix


def _model_field_name(
    source_name: str,
    index: int,
    used_names: set[str],
) -> str:
    candidate = source_name
    if (
        not candidate.isidentifier()
        or candidate.startswith("_")
        or hasattr(BaseModel, candidate)
        or candidate in used_names
    ):
        candidate = f"tide_field_{index}"
    while candidate in used_names:
        index += 1
        candidate = f"tide_field_{index}"
    return candidate


def _pascal_case(value: str) -> str:
    parts = [part for part in re.split(r"[^A-Za-z0-9]+", value) if part]
    return "".join(part[:1].upper() + part[1:] for part in parts)


def _kebab_case(value: str) -> str:
    separated = re.sub(r"(?<!^)(?=[A-Z])", "-", value).replace("_", "-")
    return separated.lower()


def _field_description(field: NormalizedField) -> str | None:
    description = field.metadata.get("help")
    if description:
        return str(description)
    if field.metadata.get("concurrency_token"):
        return "Integer optimistic-concurrency token."
    if field.metadata.get("computed"):
        return "Framework-computed value."
    return None
