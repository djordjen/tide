"""Strict v0.1 authoring models.

These models describe source files. The compiler resolves them into the smaller,
immutable runtime model in :mod:`tide.compiler.normalized`.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
import re
from typing import Annotated, Any, Literal, Union, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    WithJsonSchema,
    field_validator,
    model_validator,
)


class SourceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ApplicationSource(SourceModel):
    name: str
    version: str


class PathSetSource(SourceModel):
    paths: tuple[str, ...]


class PresentationPathsSource(SourceModel):
    defaults: str | None = None
    formats: str | None = None
    presets: tuple[str, ...] = ()


class DatabaseSource(SourceModel):
    mode: Literal["managed", "legacy"] = "managed"


class ProjectSource(SourceModel):
    schema_version: Literal["0.1"]
    application: ApplicationSource
    database: DatabaseSource = Field(default_factory=DatabaseSource)
    model: PathSetSource
    views: PathSetSource = Field(default_factory=lambda: PathSetSource(paths=()))
    presentation: PresentationPathsSource = Field(default_factory=PresentationPathsSource)
    reports: PathSetSource = Field(default_factory=lambda: PathSetSource(paths=()))
    security: PathSetSource = Field(default_factory=lambda: PathSetSource(paths=()))


class RestExposureSource(SourceModel):
    path: str | None = None
    operations: tuple[Literal["list", "get", "create", "update", "delete"], ...] = ()


class McpExposureSource(SourceModel):
    resources: tuple[Literal["schema", "record", "audit"], ...] = ()
    tools: tuple[Literal["search", "create", "update", "delete"], ...] = ()

    @model_validator(mode="after")
    def unique_capabilities(self) -> McpExposureSource:
        if len(set(self.resources)) != len(self.resources):
            raise ValueError("MCP resources must not be repeated")
        if len(set(self.tools)) != len(self.tools):
            raise ValueError("MCP tools must not be repeated")
        return self


class EntityExposureSource(SourceModel):
    tui: bool = False
    rest: RestExposureSource | bool = False
    mcp: McpExposureSource | bool = False


class EntityPermissionsSource(SourceModel):
    list_: str | None = Field(default=None, alias="list")
    read: str | None = None
    create: str | None = None
    update: str | None = None
    delete: str | None = None
    audit: str | None = None

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class ComputedSource(SourceModel):
    expression: str
    materialization: Literal["virtual", "stored", "database"] = "virtual"


class RemoteFileSource(SourceModel):
    """A file whose bytes are kept by a store TIDE reaches over HTTP.

    The row already says which object it is. ``key`` names the fields that
    hold that, joined in the order written -- an application that keeps a
    generated name and an extension in two columns names both. ``size`` and
    ``filename`` say where the row keeps what a person is shown; without
    them the size is unknown and the file is called by its key.
    """

    key: tuple[str, ...] = Field(min_length=1)
    size: str | None = Field(default=None, min_length=1)
    filename: str | None = Field(default=None, min_length=1)


FieldType = Literal[
    "string",
    "integer",
    "decimal",
    "boolean",
    "date",
    "datetime",
    "time",
    "duration",
    "uuid",
    "choice",
    "reference",
    "collection",
    "file",
]

SIZE_LITERAL = re.compile(r"[1-9][0-9]*(kb|mb)")

MAX_FILE_SIZE_BYTES = 100 * 1024 * 1024
"""The framework's own ceiling on what a file field may declare.

An author states a bound and this bounds the bound: `max_size` is required on
every file field, so a request's cost is always declared, and no field may
declare more than this without the framework agreeing to it first.
"""


def parse_size_literal(text: str) -> int:
    """`10mb` -> bytes. The shape was validated on the way in; this converts."""

    if SIZE_LITERAL.fullmatch(text) is None:
        raise ValueError(f"not a size literal: {text!r}")
    scale = 1024 if text.endswith("kb") else 1024 * 1024
    return int(text[:-2]) * scale

# Every type above that holds one value of its own. `reference` borrows the
# type of the primary key it points at and `collection` is navigation, so both
# are excluded -- and every layer that dispatches on a field type should be
# reachable from this tuple rather than from a list written out again.
SCALAR_FIELD_TYPES: tuple[str, ...] = tuple(
    field_type
    for field_type in get_args(FieldType)
    if field_type not in {"reference", "collection"}
)


TideBrowseEditMode = Literal["form", "inline"]
"""How a browse offers editing: through the record form, or in the row.

A browser capability by design -- the terminal always edits through its
form -- but declared in application metadata, so the choice travels with
the application rather than with a renderer build.
"""

BROWSE_EDIT_MODES: tuple[str, ...] = get_args(TideBrowseEditMode)


TideSummaryFunction = Literal["sum", "count", "avg", "min", "max"]
"""The closed set a browse `summaries:` declaration may ask for.

Declared beside the authoring schema the way `TideEmphasis` is, and imported
by the compiler's validation, the records service and the wire model rather
than retyped in any of them.
"""

SUMMARY_FUNCTIONS: tuple[str, ...] = get_args(TideSummaryFunction)

_ORDERABLE_FIELD_TYPES = frozenset(
    {"integer", "decimal", "string", "date", "datetime", "time", "duration"}
)

# Which field types each summary function accepts. Keyed by the closed set
# above -- a test asserts the two agree, since the keys cannot be derived
# without restating the values.
SUMMARIZABLE_FIELD_TYPES: Mapping[str, frozenset[str]] = {
    "sum": frozenset({"integer", "decimal"}),
    "avg": frozenset({"integer", "decimal"}),
    "min": _ORDERABLE_FIELD_TYPES,
    "max": _ORDERABLE_FIELD_TYPES,
    # A count of non-null values is meaningful for anything holding one value
    # per record; a collection is navigation, not a value, and a file holds a
    # key rather than one. "How many invoices carry a signed document" is a
    # real question, but it is asked of presence rather than of the stored
    # value, and it would be the one query a file field answers -- its own
    # contract decision, not a side effect of this set being derived.
    "count": frozenset(get_args(FieldType)) - {"collection", "file"},
}


class EditMaskSource(SourceModel):
    regex: str = Field(min_length=1)


class DefaultExpressionSource(SourceModel):
    """A value a new record starts with that is worked out, not written.

    The mapping is only ever this: a constant default is written bare, and
    no field type stores a mapping, so `default: {expression: ...}` cannot
    be mistaken for one -- nor can a misspelled key be quietly kept as one.
    """

    expression: str = Field(min_length=1)


_DEFAULT_JSON_SCHEMA: dict[str, Any] = {
    "title": "Default",
    "description": (
        "The value a new record starts with: a constant, or "
        "{expression: ...} worked out when the record is made."
    ),
    "anyOf": [
        {
            "type": "object",
            "properties": {"expression": {"type": "string", "minLength": 1}},
            "required": ["expression"],
            "additionalProperties": False,
        },
        {"not": {"type": "object"}},
    ],
    "default": None,
}


class ValueLabelSource(SourceModel):
    """One stored code and the text that stands for it.

    A legacy integer column very often carries an enumeration whose member
    names live in the application that wrote the rows, not in the database.
    This says what they are without changing what is stored: the column stays
    an integer everywhere -- in SQL, in filters, over REST -- and only what a
    reader sees, and what a writer may choose, comes from here.
    """

    # `bool` first: it is a subclass of `int`, and a boolean field's map must
    # not have `true` quietly recorded as `1`.
    value: bool | int | str
    label: str = Field(min_length=1)


class FieldSource(SourceModel):
    type: FieldType
    label: str | None = None
    help: str | None = None
    primary_key: bool = False
    required: bool = False
    unique: bool = False
    readonly: bool = False
    concurrency_token: bool = False
    max_size: str | None = None
    accept: tuple[str, ...] = ()
    length: int | None = None
    precision: int | None = None
    scale: int | None = None
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    default: Annotated[Any, WithJsonSchema(_DEFAULT_JSON_SCHEMA)] = None
    server_default: Any = None
    format: str | None = None
    edit_mask: str | EditMaskSource | None = None
    choices: tuple[str, ...] = ()
    values: tuple[ValueLabelSource, ...] = ()
    target: str | None = None
    column: str | None = Field(default=None, min_length=1)
    # How a `time` is stored when the column is not a native TIME: seconds
    # since midnight, which is what XPO writes for a time-of-day TimeSpan.
    stored_as: Literal["seconds"] | None = None
    storage: str | None = None
    migration_id: str | None = Field(default=None, min_length=3)
    renamed_from: str | None = Field(default=None, min_length=1)
    inverse: str | None = None
    on_delete: Literal["restrict", "cascade", "set_null"] | None = None
    lookup_view: str | None = None
    lookup_filter: str | None = None
    order_by: str | None = None
    cascade: tuple[Literal["create", "update", "delete"], ...] = ()
    orphan_delete: bool = False
    computed: ComputedSource | None = None
    remote: RemoteFileSource | None = None
    write: Literal["normal", "action_only", "system"] = "normal"
    immutable_when: str | None = None
    generated_by: str | None = None
    audit: Literal["none", "changes", "values"] = "changes"

    @field_validator("length", "precision", "scale")
    @classmethod
    def non_negative_dimensions(cls, value: int | None) -> int | None:
        if value is not None and value < 0:
            raise ValueError("must not be negative")
        return value

    @field_validator("max_size")
    @classmethod
    def size_literal_shape(cls, value: str | None) -> str | None:
        if value is not None and SIZE_LITERAL.fullmatch(value) is None:
            raise ValueError(
                "max_size must be a lowercase size literal such as 500kb or 10mb"
            )
        return value

    @field_validator("accept")
    @classmethod
    def accept_entries_are_bare_extensions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """What a picker may offer, spelled the way a filename ends.

        Bare and lowercase because that is what the comparison does -- the
        server lowercases a filename's tail and looks for it here. A `.PDF`
        written in the model would match nothing and read as if it did.
        """

        for entry in value:
            if not entry.isalnum() or entry != entry.lower():
                raise ValueError(
                    "accept entries are lowercase alphanumeric extensions without dots"
                )
        if len(set(value)) != len(value):
            raise ValueError("accept entries must not be repeated")
        return value

    @field_validator("default", mode="before")
    @classmethod
    def default_expression_shape(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            return DefaultExpressionSource.model_validate(value)
        return value

    @field_validator("values", mode="before")
    @classmethod
    def value_map_pairs(cls, value: Any) -> Any:
        """Accept a mapping from Python callers; YAML has to write pairs.

        `values: {0: Ordered}` would be the shorter authoring form and the
        loader refuses it -- `TIDE004`, mapping keys must be strings, so that
        every node in a document has a path a diagnostic can point at. A pair
        per line keeps that rule intact and costs one line each, which is the
        right trade for something written once per legacy column. It is also
        already the shape this is stored in: JSON has no integer keys either,
        and every schema export and the presentation manifest go through it.
        """

        if isinstance(value, Mapping):
            return [{"value": code, "label": label} for code, label in value.items()]
        return value


class ValidationSource(SourceModel):
    id: str
    assert_: str | None = Field(default=None, alias="assert")
    when: str | None = None
    handler: str | None = None
    message: str
    fields: tuple[str, ...] = ()
    severity: Literal["error", "warning", "info"] = "error"

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


_CHANGE_RULE_SET_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "minProperties": 1,
    "additionalProperties": {"type": ["string", "number", "boolean", "null"]},
}


def _expression_text(value: Any) -> Any:
    """A YAML constant as the expression that spells it: `null` clears."""

    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    return value


class ChangeRuleSource(SourceModel):
    """When these fields change, set those: XAF's OnChanged, run in the save.

    `set` maps each field to the expression it gets, worked out over the
    record as it is being saved. A rule's result can set off the next rule.
    """

    when: tuple[str, ...] = Field(min_length=1)
    assign: Annotated[
        dict[str, str], WithJsonSchema(_CHANGE_RULE_SET_JSON_SCHEMA)
    ] = Field(alias="set", min_length=1)

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @field_validator("assign", mode="before")
    @classmethod
    def constants_are_expressions(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        return {name: _expression_text(item) for name, item in value.items()}


TideEmphasis = Literal["info", "success", "warning", "danger", "muted"]
"""The closed set an `appearance` rule may ask for.

Declared here, where the authoring schema is, and imported by the evaluator
and the wire model rather than retyped in either: three copies of a closed set
is two chances for one of them to close differently.
"""


class AppearanceSource(SourceModel):
    """One conditional appearance rule: what a record means, on sight.

    `when` is a boolean expression over this entity's own fields, evaluated by
    the same engine as an action's guards. `fields` names what the rule speaks
    for; naming none means the record as a whole -- the grid row, the record
    heading. Rules are ordered and the first match owns a target, so precedence
    is read off the page rather than assigned as a number.

    `emphasis` is a name and never a colour: the framework renders it in a
    light theme, a dark one and a terminal, and an author cannot write a hex
    value that works in all three.

    `enabled: false` locks what the rule speaks for -- enforced where
    `immutable_when` is enforced, so the service refuses the write and every
    surface honours it, rather than the browser alone. `visible: false` hides
    a field from a screen and is presentation only: it is **not** a
    permission, and a principal who may read the field still reads it over
    REST. Both are subtractive; a rule may not grant either, since granting
    would have to overrule a workflow lock or a permission.
    """

    name: str
    when: str
    emphasis: TideEmphasis | None = None
    enabled: bool | None = None
    visible: bool | None = None
    fields: tuple[str, ...] = ()

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="after")
    def _declares_an_effect(self) -> AppearanceSource:
        if self.emphasis is None and self.enabled is None and self.visible is None:
            raise ValueError(
                "appearance rule must declare emphasis, enabled or visible"
            )
        return self


RESERVED_ACTION_NAMES = frozenset({"cancel", "save"})
"""Names the form action bar already uses, so an entity may not reuse them.

A view's `actions:` list mixes both kinds, and every renderer resolves these two
as the built-in discard and commit. A domain action sharing a name is therefore
filtered out as though it were the built-in and never reaches a form -- silently,
because the action is still exposed over REST and MCP, so only the screen is
missing it.
"""


class ActionExposureSource(SourceModel):
    rest: bool = False
    mcp: bool = False


class TransitionSource(SourceModel):
    """The one place an action's effect on a state field is declared.

    `from`/`to` name states of a `choice` field the workflow owns, and the
    compiler derives the action's state guard from `from`. `locks_record`
    says that arriving at `to` freezes the ordinarily writable fields, which
    is what four copies of `immutable_when: "status != 'draft'"` used to say
    by hand. `stamp` names the fields the handler records the transition in;
    the compiler checks them rather than writing them, so the handler stays
    the only thing that mutates a record.
    """

    field: str = Field(min_length=1)
    from_: tuple[str, ...] = Field(alias="from", min_length=1)
    to: str = Field(min_length=1)
    locks_record: bool = False
    stamp: dict[str, Literal["now", "principal"]] = Field(default_factory=dict)

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @field_validator(
        "from_",
        mode="before",
        json_schema_input_type=Union[str, tuple[str, ...]],
    )
    @classmethod
    def one_or_more_states(cls, value: Any) -> Any:
        """`from: draft` and `from: [draft, held]` both name a set of states.

        A list matters because the generator's transition operation already
        carried several, and flattened them into `status in [...]` -- which the
        expression language does not accept, so that branch could only ever
        produce a model that refused to compile.

        `json_schema_input_type` is what tells `tide model schema` that the
        scalar form is accepted. Without it the export describes the validated
        type -- a list -- and an editor pointed at the schema rejects every
        `from: draft` in this repository, which is how both applications write
        it.
        """

        return (value,) if isinstance(value, str) else value


class ParameterSource(SourceModel):
    """One declared scalar input, shared by reports and actions."""

    type: Literal["string", "integer", "decimal", "boolean", "date", "datetime"]
    required: bool = False
    default: Any = None


class ActionSource(SourceModel):
    label: str
    shortcut: str | None = None
    enabled_when: str | None = None
    visible_when: str | None = None
    permission: str | None = None
    unrestricted: bool = False
    execute: str
    expose: ActionExposureSource = Field(default_factory=ActionExposureSource)
    idempotent: bool = False
    audit: bool = True
    transition: TransitionSource | None = None
    parameters: dict[str, ParameterSource] = Field(default_factory=dict)
    selection: Literal["single", "multiple"] = "single"
    """``multiple`` also offers the action over a selection of rows (XAF's
    RequireMultipleObjects): the same action, run once per selected row and
    answered row by row. It stays on the record as well."""
    confirm: str | None = Field(default=None, min_length=1)
    """The question a form asks before it runs the action. The doors that
    are calls -- REST, MCP -- are their own confirmation."""


class FilterSource(SourceModel):
    label: str
    criteria: str


class PreviousTableSource(SourceModel):
    table: str = Field(min_length=1)
    schema_: str | None = Field(default=None, alias="schema", min_length=1)

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class EntityStorageSource(SourceModel):
    table: str | None = Field(default=None, min_length=1)
    schema_: str | None = Field(default=None, alias="schema", min_length=1)
    migration_id: str | None = Field(default=None, min_length=3)
    renamed_from: PreviousTableSource | None = None

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


SOFT_DELETE_MARKER_TYPES = frozenset({"integer", "boolean"})
"""Field types a soft-delete marker may have.

`datetime` is deliberately absent until aware-datetime normalization
settles what "now" stores.
"""


class SoftDeleteSource(SourceModel):
    """The column that marks a row deleted instead of removing it.

    The field's type decides the semantics: an integer is live while null
    and takes a random positive value on delete (XPO's `GCRecord`); a
    boolean is live while null or false and becomes true.
    """

    field: str


class EntitySource(SourceModel):
    entity: str
    label: str | None = None
    record_label: str | None = None
    display: str | None = None
    storage: EntityStorageSource | None = None
    soft_delete: SoftDeleteSource | None = None
    search_fields: tuple[str, ...] = ()
    expose: EntityExposureSource = Field(default_factory=EntityExposureSource)
    permissions: EntityPermissionsSource = Field(default_factory=EntityPermissionsSource)
    presentation: dict[Literal["browse", "form", "lookup", "inline_edit"], dict[str, Any]] = Field(default_factory=dict)
    fields: dict[str, FieldSource]
    validations: tuple[ValidationSource, ...] = ()
    on_change: tuple[ChangeRuleSource, ...] = ()
    on_save: str | None = None
    """The application's function every save of this entity calls, after
    the change rules, with the record and its own lines to change (XAF's
    OnSaving). A qualified name the runtime registers, as an action's
    `execute:` is."""
    appearance: tuple[AppearanceSource, ...] = ()
    actions: dict[str, ActionSource] = Field(default_factory=dict)
    filters: dict[str, FilterSource] = Field(default_factory=dict)


class ViewSource(SourceModel):
    view: str
    entity: str | None = None
    kind: Literal["browse", "form", "lookup", "inline_edit"] | None = None
    base: str | None = None
    mode: Literal["overlay", "replace"] = "overlay"
    extends: str | None = None
    settings: dict[str, Any] = Field(default_factory=dict)
    fields: dict[str, dict[str, Any]] = Field(default_factory=dict)
    columns: tuple[str, ...] = ()
    search: tuple[str, ...] = ()
    summaries: dict[str, TideSummaryFunction] = Field(default_factory=dict)
    filters: dict[str, FilterSource] = Field(default_factory=dict)
    layout: tuple[Any, ...] = ()
    actions: tuple[str, ...] = ()
    surfaces: dict[str, dict[str, Any]] = Field(default_factory=dict)


class PresetSource(SourceModel):
    kind: Literal["browse", "form", "lookup", "inline_edit"]
    settings: dict[str, Any] = Field(default_factory=dict)


class PresetDocumentSource(SourceModel):
    presets: dict[str, PresetSource]


class QuerySource(SourceModel):
    criteria: str | None = None
    sort: tuple[str, ...] = ()


class ReportContentSource(SourceModel):
    text: str | None = None
    field: str | None = None
    expression: str | None = None
    label: str | None = None
    format: str | None = None
    style: str | None = None

    @model_validator(mode="after")
    def exactly_one_value_source(self) -> ReportContentSource:
        sources = (self.text, self.field, self.expression)
        if sum(value is not None for value in sources) != 1:
            raise ValueError("report content requires exactly one of text, field, or expression")
        return self


class ReportDetailSource(SourceModel):
    source: str = Field(min_length=1)
    columns: tuple[str, ...] = Field(min_length=1)


class ReportBandsSource(SourceModel):
    report_header: tuple[ReportContentSource, ...] = ()
    record_header: tuple[ReportContentSource, ...] = ()
    detail: ReportDetailSource
    report_footer: tuple[ReportContentSource, ...] = ()
    page_footer: tuple[ReportContentSource, ...] = ()


class ReportGroupSource(SourceModel):
    field: str = Field(min_length=1)
    label: str | None = None
    format: str | None = None


class ReportAggregateSource(SourceModel):
    name: str = Field(min_length=1)
    function: Literal["count", "sum"]
    field: str | None = None
    label: str | None = None
    format: str | None = None

    @model_validator(mode="after")
    def valid_aggregate_field(self) -> ReportAggregateSource:
        if self.function == "sum" and self.field is None:
            raise ValueError("sum aggregates require a field")
        if self.function == "count" and self.field is not None:
            raise ValueError("count aggregates do not accept a field")
        return self


class ReportExposureSource(SourceModel):
    rest: bool = False
    mcp: bool = False


class ReportSource(SourceModel):
    report: str
    title: str
    entity: str
    kind: Literal["record", "summary"] = "record"
    permission: str | None = None
    unrestricted: bool = False
    expose: ReportExposureSource = Field(default_factory=ReportExposureSource)
    parameters: dict[str, ParameterSource] = Field(default_factory=dict)
    query: QuerySource = Field(default_factory=QuerySource)
    bands: ReportBandsSource | None = None
    group_by: tuple[ReportGroupSource, ...] = ()
    # Naming columns turns a summary into a grouped listing: the matching
    # records themselves become the detail rows, each group_by run heads its
    # own slice and closes with the aggregates as a subtotal. Without columns
    # the summary stays one row per group.
    columns: tuple[str, ...] = ()
    aggregates: tuple[ReportAggregateSource, ...] = ()
    row_limit: int | None = Field(default=None, ge=1, le=500)

    @model_validator(mode="after")
    def valid_report_shape(self) -> ReportSource:
        if self.permission is not None and self.unrestricted:
            raise ValueError("report cannot declare both permission and unrestricted access")
        if self.kind == "record":
            if self.bands is None:
                raise ValueError("record reports require bands")
            if (
                self.group_by
                or self.columns
                or self.aggregates
                or self.row_limit is not None
            ):
                raise ValueError("record reports do not accept summary fields")
        else:
            if self.bands is not None:
                raise ValueError("summary reports do not accept bands")
            if not self.aggregates:
                raise ValueError("summary reports require at least one aggregate")
        return self


class NavigationItemSource(SourceModel):
    view: str
    label: str | None = None


class NavigationGroupSource(SourceModel):
    label: str
    items: tuple[NavigationItemSource, ...]


class PresentationDefaultsSource(SourceModel):
    browse: dict[str, Any] = Field(default_factory=dict)
    form: dict[str, Any] = Field(default_factory=dict)
    lookup: dict[str, Any] = Field(default_factory=dict)
    inline_edit: dict[str, Any] = Field(default_factory=dict)
    navigation: tuple[NavigationGroupSource, ...] = ()


class FormatsSource(SourceModel):
    formats: dict[str, dict[str, Any]]


class RoleSource(SourceModel):
    grants: tuple[str, ...] = ()


class RowPolicySource(SourceModel):
    id: str
    entity: str
    operations: tuple[Literal["list", "read", "create", "update", "delete"], ...]
    criteria: str


class FieldPolicySource(SourceModel):
    entity: str
    field: str
    read: str | None = None
    write: str | None = None


FRAMEWORK_PERMISSION_PREFIX = "tide."

FRAMEWORK_PERMISSIONS: frozenset[str] = frozenset(
    {
        "tide.users.administer",
        "tide.records.export",
    }
)
"""Capabilities the framework itself answers for, rather than the application.

`tide.` is reserved. An application declares one of these in `permissions:`
and grants it to a role exactly like its own, so the single role expansion in
`SecurityEngine` still decides everything and no second authority exists --
but it may not invent one, because a permission nothing checks reads as a
granted capability while granting nothing.

Today there are two. `tide.users.administer` permits administering the
identities TIDE owns; where TIDE does not own them -- development
authentication, or an identity provider -- there is nothing for it to reach.

`tide.records.export` permits taking a browse query away as a file. It is not
a confidentiality boundary, because a caller holding `list` can already page
the same rows one page at a time; it separates reading a grid from carrying it
off, which is a distinction deployments make, and it gives the log something
to name.
"""


class SecurityDocumentSource(SourceModel):
    permissions: tuple[str, ...] = ()
    roles: dict[str, RoleSource] = Field(default_factory=dict)
    row_policies: tuple[RowPolicySource, ...] = ()
    field_policies: tuple[FieldPolicySource, ...] = ()
