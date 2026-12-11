"""Shared wire contracts for TIDE HTTP servers and clients."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tide.api.openapi import TideApiValidationIssue
from tide.model.source import TideBrowseEditMode, TideSummaryFunction


TIDE_WIRE_VERSION = "0.1"
TideOperation = Literal["list", "get", "create", "update", "delete"]
TideAuditOutcome = Literal[
    "started",
    "succeeded",
    "replayed",
    "conflict",
    "failed",
]
TideAuditKind = Literal["action", "record"]
TideRecordAuditOperation = Literal["create", "update", "delete"]
TideAuditValueMode = Literal["recorded", "field_only", "redacted"]
TideFilterOperator = Literal[
    "eq",
    "ne",
    "lt",
    "lte",
    "gt",
    "gte",
    "contains",
    "icontains",
    "in",
]
TideAlignment = Literal["left", "center", "right"]
TideCollectionAction = Literal["add", "apply", "remove"]
TideReportKind = Literal["record", "summary"]
TideReportExportFormat = Literal["csv", "html", "pdf", "xlsx"]
TideBrowseExportFormat = Literal["csv", "xlsx"]
"""What a browse view can be taken away as.

Deliberately narrower than a report's. A 10,000-row PDF is not a document
anybody wanted, and HTML of a grid is a worse CSV.
"""
TideParameterType = Literal[
    "string", "integer", "decimal", "boolean", "date", "datetime"
]


class TideReportValue(BaseModel):
    """One formatted label/value pair in a report document."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    text: str
    alignment: TideAlignment = "left"


class TideReportColumn(BaseModel):
    """One renderer-neutral report table column."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    label: str
    alignment: TideAlignment = "left"


class TideReportCell(BaseModel):
    """One preformatted report table cell."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    alignment: TideAlignment = "left"


class TideReportTable(BaseModel):
    """Renderer-neutral tabular report detail."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    columns: tuple[TideReportColumn, ...]
    rows: tuple[tuple[TideReportCell, ...], ...]


class TideReportGroup(BaseModel):
    """One named, subtotaled slice of the flat report detail rows."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    values: tuple[TideReportValue, ...]
    row_start: int = Field(ge=0)
    row_count: int = Field(ge=0)
    footer_values: tuple[TideReportValue, ...]


class TideReportDocument(BaseModel):
    """Versioned wire form of an authorized renderer-neutral report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    wire_version: Literal["0.1"] = TIDE_WIRE_VERSION
    report: str
    title: str
    application: str
    generated_at: datetime
    header_text: tuple[str, ...]
    record_values: tuple[TideReportValue, ...]
    detail: TideReportTable
    footer_values: tuple[TideReportValue, ...]
    page_footer_template: str
    suggested_filename: str
    groups: tuple[TideReportGroup, ...] = ()


class TideFilterInput(BaseModel):
    """One typed field predicate in a remote secured query."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str = Field(min_length=1)
    operator: TideFilterOperator
    value: Any


class TideSortInput(BaseModel):
    """One ordered field in a remote secured query."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str = Field(min_length=1)
    descending: bool = False


class TideSummaryInput(BaseModel):
    """One aggregate requested over the query's whole filtered set."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str = Field(min_length=1)
    function: TideSummaryFunction


class TideLookupSource(BaseModel):
    """The reference edge a picker query serves.

    Naming the edge -- rather than shipping conditions -- keeps the rule on
    the server: it resolves the edge's declared lookup filter from its own
    model and narrows the query. An edge with nothing declared is a no-op.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    entity: str = Field(min_length=1)
    field: str = Field(min_length=1)


class TideLookupSourceInput(TideLookupSource):
    """The edge a picker query serves, with what its filter reads of the record.

    ``this`` carries a value for each path the lookup contract's ``this``
    lists -- or for a prefix of one the client holds, such as a line's
    stored ``course`` -- keyed by that path. Values only: the filter stays
    on the server, named by the edge. Absent when the edge reads nothing
    of the record, so the query is what an older server accepts.
    """

    this: dict[str, Any] | None = None


class TideNamedFilterRef(BaseModel):
    """A view's declared filter, named rather than spelled.

    The same bargain as a lookup source: the caller says *which* declared
    rule applies and the server reads the rule's expression from its own
    model. An expression never arrives in a request.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    view: str = Field(min_length=1)
    name: str = Field(min_length=1)


class TideRelatedSource(BaseModel):
    """One owner's associated rows: ``entity.field`` of record ``identity``.

    The edge, never a condition: the server reads the owner as the caller,
    then narrows the queried entity by the collection's own inverse. An
    owned collection is refused -- its rows are part of the record.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    entity: str = Field(min_length=1)
    field: str = Field(min_length=1)
    identity: int | str


class TideQueryInput(BaseModel):
    """Structured query body; values are normalized against entity metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    filters: tuple[TideFilterInput, ...] = ()
    sort: tuple[TideSortInput, ...] = ()
    limit: int = Field(default=100, ge=1, le=500)
    cursor: str | None = Field(default=None, min_length=1)
    summaries: tuple[TideSummaryInput, ...] = ()
    lookup_source: TideLookupSourceInput | None = None
    named_filter: TideNamedFilterRef | None = None
    related: TideRelatedSource | None = None


class TideDistinctInput(BaseModel):
    """One column's distinct-values ask, under the caller's conditions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str = Field(min_length=1)
    filters: tuple[TideFilterInput, ...] = ()
    named_filter: TideNamedFilterRef | None = None
    related: TideRelatedSource | None = None


class TideExportInput(BaseModel):
    """One browse view's query, asked for as a file.

    The same filters and sort the grid sent. The cursor and the page size are
    the server's, because an export walks the whole set rather than a page --
    and how far it walks is a bound the server owns, not the caller.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    view: str = Field(min_length=1)
    filters: tuple[TideFilterInput, ...] = ()
    sort: tuple[TideSortInput, ...] = ()
    # One of ``view``'s own declared filters, by name.
    named_filter: str | None = Field(default=None, min_length=1)


class TideDistinctValue(BaseModel):
    """One value a column holds, beside its display name when it has one."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: Any = None
    display: str | None = None


class TideDistinctResult(BaseModel):
    """A bounded distinct-values answer for one column.

    Ordered ascending with a null last, deduplicated, and cut at the
    server's bound with ``truncated`` saying so -- a legacy column can
    hold more distinct values than any list should receive.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    values: tuple[TideDistinctValue, ...] = ()
    truncated: bool = False


class TideMassUpdateTarget(BaseModel):
    """One selected row and the version its caller observed.

    ``version`` spells the assertion exactly as ``If-Match`` does: an
    integer, the string ``"null"`` for a row whose adopted token is NULL
    (the successful write heals it), or omitted only when the entity
    declares no version field.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: int | str
    version: int | Literal["null"] | None = None


class TideMassUpdateOutcome(BaseModel):
    """One row's answer: updated, or refused with the single-record reason.

    Issue lists keep rule ids and severity so a client can tell a warning
    it may acknowledge from an error it must fix -- the same property the
    single-record envelope guarantees.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: int | str
    status: Literal["updated", "refused"]
    code: str | None = None
    message: str | None = None
    issues: tuple[TideApiValidationIssue, ...] = ()
    notices: tuple[TideApiValidationIssue, ...] = ()
    version: int | None = None


class TideMassUpdateResult(BaseModel):
    """Per-row outcomes in request order, with the counts already summed.

    Always a 200: partial success is a successful report, and refusals are
    outcomes rather than errors because each target is independent.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcomes: tuple[TideMassUpdateOutcome, ...]
    updated: int
    refused: int


class TideActionSelectionOutcome(BaseModel):
    """One selected row's answer: executed, or refused with the one-record reason."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: int | str
    status: Literal["executed", "refused"]
    code: str | None = None
    message: str | None = None
    issues: tuple[TideApiValidationIssue, ...] = ()
    notices: tuple[TideApiValidationIssue, ...] = ()
    version: int | None = None


class TideActionSelectionResult(BaseModel):
    """Per-row outcomes in request order, with the counts already summed.

    Always a 200, like a mass update's report: each row is its own
    execution, so a refusal is an outcome rather than an error.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcomes: tuple[TideActionSelectionOutcome, ...]
    executed: int
    refused: int


class TideChangeInput(BaseModel):
    """One field of a record being edited has changed: what else does?

    ``values`` is the record as its form holds it, laid over the stored
    record named by ``identity`` -- or, without one, over what a new record
    starts with. Naming one of the record's own ``collection`` asks about a
    ``line`` of it, whose ``field`` changed; ``entity`` stays the owner's.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    entity: str = Field(min_length=1)
    field: str = Field(min_length=1)
    values: dict[str, Any] = Field(default_factory=dict)
    identity: Any = None
    collection: str | None = Field(default=None, min_length=1)
    line: dict[str, Any] | None = None

    @model_validator(mode="after")
    def a_line_names_its_collection(self) -> TideChangeInput:
        if (self.collection is None) != (self.line is None):
            raise ValueError("a line and its collection are named together")
        return self


class TideChangeResult(BaseModel):
    """The fields the change rules set, as the caller may read them."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    values: dict[str, Any]


class TideNewRecordInput(BaseModel):
    """Ask what a new record, or a new line of one of its own collections,
    starts with."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entity: str = Field(min_length=1)
    collection: str | None = Field(default=None, min_length=1)


class TideNewRecord(BaseModel):
    """The values a new row starts with: its defaults, constants as
    declared and expressions worked out by the server, for the caller, at
    the moment of asking. Nothing is stored."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    values: dict[str, Any]


class TideDuplicateDraft(BaseModel):
    """What a person could have typed on the original: the values a create
    form opens with to duplicate one record. Nothing is stored."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    values: dict[str, Any]


class TideAuditFieldChange(BaseModel):
    """Safe wire projection of one changed record field."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str = Field(min_length=1)
    before_present: bool
    after_present: bool
    value_mode: TideAuditValueMode
    before: Any = None
    after: Any = None

    @model_validator(mode="after")
    def safe_values(self) -> TideAuditFieldChange:
        if self.value_mode != "recorded" and (
            self.before is not None or self.after is not None
        ):
            raise ValueError("non-recorded audit values must be omitted")
        if (not self.before_present and self.before is not None) or (
            not self.after_present and self.after is not None
        ):
            raise ValueError("absent audit sides cannot contain values")
        return self


class TideAuditEvent(BaseModel):
    """Safe wire projection of one action or CRUD audit event."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str
    entity: str
    kind: TideAuditKind = "action"
    action: str | None = None
    operation: TideRecordAuditOperation | None = None
    identity: Any
    principal: str
    channel: str
    correlation_id: str
    started_at: datetime
    outcome: TideAuditOutcome | None = None
    finished_at: datetime | None = None
    error_code: str | None = None
    source: Literal["user", "action", "system"] | None = None
    changes: tuple[TideAuditFieldChange, ...] = ()

    @model_validator(mode="after")
    def valid_variant(self) -> TideAuditEvent:
        if self.kind == "action":
            if self.action is None or self.outcome is None:
                raise ValueError("action audit events require action and outcome")
            if self.operation is not None or self.source is not None or self.changes:
                raise ValueError("action audit events cannot contain CRUD details")
        else:
            if self.operation is None or self.source is None or not self.changes:
                raise ValueError("record audit events require operation, source, and changes")
            if self.action is not None or self.outcome is not None:
                raise ValueError("record audit events cannot contain action lifecycle fields")
            if self.finished_at is not None or self.error_code is not None:
                raise ValueError("record audit events cannot contain action completion fields")
        return self


class TideAuditHistory(BaseModel):
    """Bounded newest-first history for one authorized record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    wire_version: Literal["0.1"] = TIDE_WIRE_VERSION
    entity: str
    identity: Any
    events: tuple[TideAuditEvent, ...] = ()


class TideSearchInput(BaseModel):
    """One text to look for everywhere this identity may read."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str = Field(min_length=1, max_length=200)
    limit: int = Field(5, ge=1, le=25)


class TideSearchHit(BaseModel):
    """One record a search found: its identity, and how it names itself."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: Any
    display: str


class TideSearchGroup(BaseModel):
    """Every hit one entity contributed, bounded and saying so."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entity: str
    label: str
    records: tuple[TideSearchHit, ...] = ()
    truncated: bool = False


class TideSearchResult(BaseModel):
    """Grouped hits for one search, in the model's own entity order."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    wire_version: Literal["0.1"] = TIDE_WIRE_VERSION
    text: str
    groups: tuple[TideSearchGroup, ...] = ()


class TideRoleGrants(BaseModel):
    """One compiled role and the permissions it carries.

    Read-only: roles come from the application's metadata, so administration
    reports them rather than offering to change them.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    grants: tuple[str, ...] = ()


class TideRoleCatalogue(BaseModel):
    """Every role this application compiled, and what each one grants."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    roles: tuple[TideRoleGrants, ...] = ()


class TideLocalUser(BaseModel):
    """One account TIDE owns, without any password material at all."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    username: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    enabled: bool
    roles: tuple[str, ...] = ()
    created_at: str = Field(min_length=1)
    password_changed_at: str = Field(min_length=1)


class TideLocalUserList(BaseModel):
    """The accounts in this store, and whether the bound was reached."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    users: tuple[TideLocalUser, ...] = ()
    truncated: bool = False


class TideCreateLocalUserInput(BaseModel):
    """A new account. The password is written as a hash and never read back."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)
    roles: tuple[str, ...] = Field(min_length=1)
    display_name: str | None = Field(default=None, min_length=1, max_length=128)


class TideUpdateLocalUserInput(BaseModel):
    """What an administrator may change about an existing account.

    A password reset is deliberately not here: it ends every session the
    account has open, which is an operation rather than a field edit.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    roles: tuple[str, ...] | None = Field(default=None, min_length=1)
    enabled: bool | None = None


class TideLocalPasswordInput(BaseModel):
    """A replacement password, checked against the local policy on arrival."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    password: str = Field(min_length=1, max_length=1024)


class TideEntityCapabilities(BaseModel):
    """Operations the authenticated principal may attempt through this server."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operations: tuple[TideOperation, ...] = ()
    draft_operations: tuple[Literal["create", "update"], ...] = ()
    readable_fields: tuple[str, ...] = ()
    writable_fields: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    audit: bool = False


class TideSessionInfo(BaseModel):
    """Authenticated principal and application compatibility information."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    wire_version: Literal["0.1"] = TIDE_WIRE_VERSION
    application: str
    application_version: str
    schema_version: str
    authentication: str
    principal: str
    roles: tuple[str, ...] = ()
    reports: tuple[str, ...] = ()
    entities: dict[str, TideEntityCapabilities]
    #: True only when both halves hold: this principal holds
    #: `tide.users.administer`, and this server owns the identities there is
    #: something to administer. A provider administers its own.
    administration: bool = False


class TideBrowserAuthenticationInfo(BaseModel):
    """Public discovery for the optional same-origin browser login flow."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool
    mode: Literal["oidc", "password", "development"] | None = None
    login_path: str | None = Field(default=None, pattern=r"^/")
    session_path: str | None = Field(default=None, pattern=r"^/")
    logout_path: str | None = Field(default=None, pattern=r"^/")


class TideBrowserSessionInfo(BaseModel):
    """Browser-only session material that never includes provider tokens."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    csrf_token: str = Field(min_length=32, max_length=256)


class TidePasswordLoginInput(BaseModel):
    """Bounded credentials accepted only by the local password adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


class TidePresentationFormat(BaseModel):
    """Safe display-only options resolved from one named semantic format."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decimal_places: int | None = Field(default=None, ge=0, le=30)
    thousands_separator: bool = False
    display: str | None = Field(default=None, max_length=64)


class TidePresentationReference(BaseModel):
    """Authorized record-display contract for one browse reference column."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entity: str = Field(min_length=1)
    resource_path: str = Field(pattern=r"^/")
    identity_field: str = Field(min_length=1)
    display_template: str = Field(min_length=1, max_length=512)


class TideValueLabel(BaseModel):
    """One stored code and the text it stands for."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: bool | int | str
    label: str = Field(min_length=1)


class TidePresentationColumn(BaseModel):
    """One safe, renderer-neutral browse column in the remote manifest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    label: str = Field(min_length=1)
    field_type: str = Field(min_length=1)
    alignment: TideAlignment = "left"
    format: str | None = None
    format_options: TidePresentationFormat | None = None
    target_entity: str | None = None
    reference: TidePresentationReference | None = None
    # On the column rather than only on the form field: a browse grid shows a
    # code just as a form does, and a reader who has to translate it in one
    # place and not the other is worse off than one who translates everywhere.
    values: tuple[TideValueLabel, ...] = ()


class TidePresentationLookup(BaseModel):
    """One authorized compiler-approved reference lookup for a form field."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    view: str = Field(min_length=1)
    title: str = Field(min_length=1)
    owner_entity: str = Field(min_length=1)
    field: str = Field(min_length=1)
    target_entity: str = Field(min_length=1)
    resource_path: str = Field(pattern=r"^/")
    query_path: str = Field(pattern=r"^/")
    identity_field: str = Field(min_length=1)
    columns: tuple[TidePresentationColumn, ...] = Field(min_length=1)
    search_fields: tuple[str, ...] = Field(min_length=1)
    page_size: int = Field(ge=1, le=500)
    operations: tuple[TideOperation, ...] = ()
    create_view: str | None = None
    source: TideLookupSource | None = None
    """Present only when the edge declares a lookup filter: the client echoes
    it as ``lookup_source`` on every query this contract names, and its
    absence tells the client not to send a key an older server would refuse."""
    this: tuple[str, ...] | None = None
    """Present only when the filter reads the record being edited: the
    ``$this`` paths whose values the client sends as ``lookup_source.this``
    -- each path, or a prefix of it the client holds."""

    @model_validator(mode="after")
    def lookup_configuration_is_consistent(
        self,
    ) -> TidePresentationLookup:
        if len(self.search_fields) != len(set(self.search_fields)):
            raise ValueError("lookup search fields must not be repeated")
        if self.create_view is not None and "create" not in self.operations:
            raise ValueError("lookup create view requires create capability")
        return self


class TidePresentationFormField(TidePresentationColumn):
    """Safe editor metadata for one readable scalar form field."""

    writable: bool = False
    lookup: TidePresentationLookup | None = None
    required: bool = False
    sets_off_rules: bool = False
    """A change rule runs when this field changes: the form asks
    ``/_tide/on-change`` what else the record changes to."""
    help: str | None = None
    max_length: int | None = Field(default=None, ge=1)
    choices: tuple[str, ...] = ()
    regex: str | None = Field(default=None, max_length=1024)
    numeric_mask: str | None = Field(default=None, max_length=64)
    precision: int | None = Field(default=None, ge=1)
    scale: int | None = Field(default=None, ge=0)
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    accept: tuple[str, ...] = ()
    """Extensions this file field's picker may offer, empty for any kind.

    What the server insists on either way -- this is so a picker does not
    offer a file the upload is going to refuse.
    """
    max_size_bytes: int | None = Field(default=None, ge=1)
    upload_path: str | None = None
    """Where this field's uploads go, absent unless the caller may write it."""

    @model_validator(mode="after")
    def editor_constraints_are_consistent(
        self,
    ) -> TidePresentationFormField:
        if (
            self.precision is not None
            and self.scale is not None
            and self.scale > self.precision
        ):
            raise ValueError("form field scale cannot exceed precision")
        if self.lookup is not None and (
            self.field_type != "reference"
            or self.target_entity != self.lookup.target_entity
            or self.name != self.lookup.field
        ):
            raise ValueError("form lookup must match its reference field")
        return self


class TidePresentationFormGroup(BaseModel):
    """One ordered renderer-neutral scalar-field section."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["group"] = "group"
    label: str = Field(min_length=1)
    rows: tuple[tuple[str, ...], ...] = Field(min_length=1)
    tab: str | None = None


class TidePresentationFormCollection(BaseModel):
    """One capability-filtered inline collection in a detail form."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["collection"] = "collection"
    name: str = Field(min_length=1)
    label: str = Field(min_length=1)
    record_label: str = Field(min_length=1)
    entity: str = Field(min_length=1)
    view: str = Field(min_length=1)
    identity_field: str | None = Field(default=None, min_length=1)
    sequence_field: str | None = Field(default=None, min_length=1)
    columns: tuple[TidePresentationColumn, ...] = Field(min_length=1)
    fields: dict[str, TidePresentationFormField] = Field(default_factory=dict)
    groups: tuple[TidePresentationFormGroup, ...] = ()
    actions: tuple[TideCollectionAction, ...] = ()
    draft_operations: tuple[Literal["create", "update"], ...] = ()
    writable: bool = False
    tab: str | None = None
    source: Literal["related"] | None = None
    """``related`` for an associated collection, whose rows are not part of
    the record: the client reads them through ``query_path`` with the edge
    ``related: {entity: <this form's entity>, field: <name>, identity: <the
    record's>}`` and opens one at ``resource_path``. ``view`` is then a
    browse of the target, and nothing is editable here. Absent for an owned
    collection, whose rows arrive inside the record."""
    query_path: str | None = Field(default=None, pattern=r"^/")
    resource_path: str | None = Field(default=None, pattern=r"^/")
    owner_field: str | None = None
    """The line field naming the record it belongs to, present only when a
    line's lookup reads through it (``$this.course.course_type``): the
    client reads that hop on the record being edited, unsaved changes
    included, and hands the value over as ``course.course_type``."""
    sortable_fields: tuple[str, ...] = ()
    filterable_fields: tuple[str, ...] = ()
    page_size: int | None = Field(default=None, ge=1, le=500)
    """What a related list may be sorted and column-filtered by, and how many
    rows a page asks for -- the browse's own rules, over its columns here.
    Empty and absent for an owned collection, whose rows are all in hand."""

    @model_validator(mode="after")
    def editor_configuration_is_consistent(
        self,
    ) -> TidePresentationFormCollection:
        if self.source == "related":
            if (
                self.query_path is None
                or self.resource_path is None
                or self.page_size is None
            ):
                raise ValueError(
                    "a related collection names its query paths and page size"
                )
            if self.writable or self.fields or self.actions or self.draft_operations:
                raise ValueError("a related collection is not edited in place")
        elif (
            self.query_path is not None
            or self.resource_path is not None
            or self.page_size is not None
            or self.sortable_fields
            or self.filterable_fields
        ):
            raise ValueError("only a related collection is queried as a list")
        editor_names = {
            field_name
            for group in self.groups
            for row in group.rows
            for field_name in row
        }
        if editor_names != set(self.fields):
            raise ValueError(
                "collection editor groups and declared fields must match"
            )
        if len(self.actions) != len(set(self.actions)):
            raise ValueError("collection actions must not be repeated")
        if self.writable and (
            self.identity_field is None
            or not self.fields
            or not self.groups
            or not self.actions
            or not self.draft_operations
        ):
            raise ValueError(
                "writable collection requires fields, groups, actions, "
                "and draft operations"
            )
        if any(
            field.lookup is not None
            and field.lookup.owner_entity != self.entity
            for field in self.fields.values()
        ):
            raise ValueError("collection lookup owner must match its entity")
        return self


TidePresentationFormSection = (
    TidePresentationFormGroup | TidePresentationFormCollection
)


class TidePresentationFormAction(BaseModel):
    """One capability-gated domain action without source expressions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    label: str = Field(min_length=1)
    idempotent: bool = False
    # A renderer opens a dialog when any of these is required and offers
    # them all there; an optional-only action stays one click, its
    # parameters a programmatic door.
    parameters: tuple[TideParameter, ...] = ()
    confirm: str | None = None
    """The question a form asks before it runs the action, as declared."""


class TideFormPresentation(BaseModel):
    """One capability-filtered semantic detail-form contract."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    view: str = Field(min_length=1)
    entity: str = Field(min_length=1)
    label: str = Field(min_length=1)
    display_template: str | None = None
    fields: dict[str, TidePresentationFormField]
    sections: tuple[TidePresentationFormSection, ...] = Field(min_length=1)
    actions: tuple[TidePresentationFormAction, ...] = ()

    @model_validator(mode="after")
    def sections_reference_declared_fields(self) -> TideFormPresentation:
        scalar_names = {
            field_name
            for section in self.sections
            if isinstance(section, TidePresentationFormGroup)
            for row in section.rows
            for field_name in row
        }
        if scalar_names != set(self.fields):
            raise ValueError(
                "form sections and declared scalar fields must match"
            )
        collection_names = [
            section.name
            for section in self.sections
            if isinstance(section, TidePresentationFormCollection)
        ]
        if len(collection_names) != len(set(collection_names)):
            raise ValueError("form repeats an inline collection")
        action_names = [action.name for action in self.actions]
        if len(action_names) != len(set(action_names)):
            raise ValueError("form repeats a domain action")
        return self


class TidePresentationNamedFilter(BaseModel):
    """One named browse filter this principal may ask for.

    A name and what to call it. What the filter *says* stays on the server:
    a query names it beside its view and the declared expression is applied
    where the rows are read.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    label: str = Field(min_length=1)


class TideBrowseMassUpdate(BaseModel):
    """The mass-update door, where this principal may knock on it.

    ``version_field`` names the declared concurrency token whose value the
    client reads off the rows it already loaded -- explicit ``null`` means
    the entity declares none and targets travel without assertions. The
    object's absence from a browse covers the old-server and the
    no-permission cases with one signal: a client that sees nothing
    offers nothing.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(pattern=r"^/")
    version_field: str | None = None
    limit: int = Field(ge=1)


class TideBrowseSelectionAction(BaseModel):
    """An action this principal may run over a selection of this browse's rows.

    Everything a client needs to ask and to call, like the mass-update door:
    the path, the version field whose values the rows already carry
    (explicit ``null`` when the entity declares none), the bound, the
    declared parameters it asks once for the set, and the question it asks
    first.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    label: str = Field(min_length=1)
    path: str = Field(pattern=r"^/")
    idempotent: bool = False
    confirm: str | None = None
    parameters: tuple[TideParameter, ...] = ()
    version_field: str | None = None
    limit: int = Field(ge=1)


class TideBrowsePresentation(BaseModel):
    """One capability-filtered browse contract for remote renderers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    view: str = Field(min_length=1)
    entity: str = Field(min_length=1)
    label: str = Field(min_length=1)
    resource_path: str = Field(pattern=r"^/")
    query_path: str = Field(pattern=r"^/")
    identity_field: str = Field(min_length=1)
    columns: tuple[TidePresentationColumn, ...] = Field(min_length=1)
    search_field: str | None = None
    search_label: str | None = None
    named_filters: tuple[TidePresentationNamedFilter, ...] = ()
    available_columns: tuple[TidePresentationColumn, ...] = ()
    """Every field a person may arrange this browse to show.

    The readable, non-collection fields of the entity, in declaration
    order -- the offer behind the column chooser. The declared `columns`
    stay the default every principal starts from; an arrangement is a
    per-user overlay stored through the view-state routes, never a
    second declaration of the view.
    """
    sortable_fields: tuple[str, ...] = ()
    filterable_fields: tuple[str, ...] = ()
    """Offered fields a per-column value filter can constrain."""
    summaries: tuple[TideSummaryInput, ...] = ()
    """What the view's footer asks of every page query, column-filtered.

    A summary whose column this principal cannot read leaves the manifest
    with the column, so the grid never sends a request the server would
    refuse.
    """
    edit: TideBrowseEditMode = "form"
    export_formats: tuple[TideBrowseExportFormat, ...] = ()
    """Which files this principal may take this view away as.

    Empty means no control at all -- either the principal does not hold
    `tide.records.export`, or the server cannot write that format. A grid must
    never offer a download the server would refuse.
    """
    """How this browse offers editing: the record form, or in the row.

    Presentation, not permission -- what a row will actually accept is
    still the record's own `writable_fields` and the service's checks.
    """
    page_size: int = Field(ge=1, le=500)
    operations: tuple[TideOperation, ...] = ()
    detail_view: str | None = None
    mass_update: TideBrowseMassUpdate | None = None
    selection_actions: tuple[TideBrowseSelectionAction, ...] = ()


class TideViewStateColumn(BaseModel):
    """One chosen column of a stored per-user browse arrangement."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    label: str | None = Field(default=None, max_length=200)


class TideViewState(BaseModel):
    """A person's own arrangement of one browse view.

    Empty `columns` means no customization: the declared view applies.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    columns: tuple[TideViewStateColumn, ...] = ()

class TideSavedView(BaseModel):
    """One named grid state: the components a browse screen restores.

    `columns` is a snapshot of the arrangement, or null to follow the
    person's standing arrangement of the view.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=200)
    named_filter: str | None = None
    value_filters: dict[str, tuple[Any, ...]] = Field(default_factory=dict)
    # Operator conditions beside the membership map -- ranges and
    # contains. The operator set is TideFilterInput's own closed Literal,
    # which is the whole gate the values need at this door.
    conditions: tuple[TideFilterInput, ...] = ()
    sort: tuple[TideSortInput, ...] = ()
    columns: tuple[TideViewStateColumn, ...] | None = None


class TideOwnSavedView(TideSavedView):
    """One saved view carrying the browse it belongs to, for the home
    surface's catalogue."""

    view: str = Field(min_length=1)


class TideSavedViewCatalog(BaseModel):
    """Everything one principal keeps, across browses, view then name."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    views: tuple[TideOwnSavedView, ...] = ()


class TideSavedViewList(BaseModel):
    """Every saved view one principal holds for one browse, by name."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    views: tuple[TideSavedView, ...] = ()

class TidePresentationNavigationItem(BaseModel):
    """One browse destination in secured application navigation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    view: str = Field(min_length=1)
    entity: str = Field(min_length=1)
    label: str = Field(min_length=1)


class TidePresentationNavigationGroup(BaseModel):
    """One non-empty capability-filtered application-navigation group."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str = Field(min_length=1)
    items: tuple[TidePresentationNavigationItem, ...] = Field(min_length=1)


class TideParameter(BaseModel):
    """One declared value a renderer collects as text before it calls.

    Reports collect these before building a summary and actions before
    executing; the shape is one contract. `required` means the caller must
    supply the value. A parameter whose definition carries a default is
    offered as optional here, because the owning service fills the default
    on its own; typing and range checks also stay with the service, so the
    renderer sends strings and nothing else.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    label: str = Field(min_length=1)
    type: TideParameterType
    required: bool = False


class TidePresentationReport(BaseModel):
    """One authorized renderer-neutral report entry point."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    title: str = Field(min_length=1)
    kind: TideReportKind
    entity: str = Field(min_length=1)
    resource_path: str = Field(pattern=r"^/")
    export_formats: tuple[TideReportExportFormat, ...] = ("csv", "html")
    """Which downloads this server could actually produce for this report.

    Derived rather than assumed: this used to default to every format, so a
    server without `reportlab` offered a PDF that answered 503. CSV and HTML
    need nothing, which is why they are the fallback.
    """
    # Empty for record reports: their identity parameter is bound from the
    # URL, so a renderer has nothing to collect.
    parameters: tuple[TideParameter, ...] = ()


class TidePresentationManifest(BaseModel):
    """Versioned safe presentation projection for remote UI renderers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    wire_version: Literal["0.1"] = TIDE_WIRE_VERSION
    application: str
    application_version: str
    schema_version: str
    principal: str
    navigation: tuple[TidePresentationNavigationGroup, ...] = ()
    views: dict[str, TideBrowsePresentation]
    forms: dict[str, TideFormPresentation] = Field(default_factory=dict)
    reports: dict[str, TidePresentationReport] = Field(default_factory=dict)

    @model_validator(mode="after")
    def navigation_matches_views(self) -> TidePresentationManifest:
        items = tuple(
            item
            for group in self.navigation
            for item in group.items
        )
        names = tuple(item.view for item in items)
        if len(names) != len(set(names)):
            raise ValueError("presentation navigation repeats a view")
        if set(names) != set(self.views):
            raise ValueError(
                "presentation navigation and browse views must match"
            )
        if any(
            self.views[item.view].entity != item.entity
            for item in items
        ):
            raise ValueError(
                "presentation navigation entity does not match its browse view"
            )
        detail_forms = {
            view.detail_view
            for view in self.views.values()
            if view.detail_view is not None
        }
        lookup_forms = {
            field.lookup.create_view
            for form in self.forms.values()
            for field in (
                *form.fields.values(),
                *(
                    field
                    for section in form.sections
                    if isinstance(
                        section,
                        TidePresentationFormCollection,
                    )
                    for field in section.fields.values()
                ),
            )
            if field.lookup is not None
            and field.lookup.create_view is not None
        }
        referenced_forms = detail_forms | lookup_forms
        if referenced_forms != set(self.forms):
            raise ValueError(
                "presentation detail/lookup views and forms must match"
            )
        if any(
            self.forms[view.detail_view].entity != view.entity
            for view in self.views.values()
            if view.detail_view is not None
        ):
            raise ValueError(
                "presentation form entity does not match its browse view"
            )
        return self
