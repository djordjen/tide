export type TideOperation = "list" | "get" | "create" | "update" | "delete"
export type TideAlignment = "left" | "center" | "right"
export type TideReportKind = "record" | "summary"
export type TideReportExportFormat = "csv" | "html" | "pdf" | "xlsx"
export type TideBrowseExportFormat = "csv" | "xlsx"
export type TideFilterOperator =
  | "eq"
  | "ne"
  | "lt"
  | "lte"
  | "gt"
  | "gte"
  | "contains"
  | "icontains"
  | "in"

export interface TideFilterInput {
  field: string
  operator: TideFilterOperator
  value: unknown
}

export interface TideSortInput {
  field: string
  descending: boolean
}

export interface TideEntityCapabilities {
  operations: TideOperation[]
  draft_operations: Array<"create" | "update">
  readable_fields: string[]
  writable_fields: string[]
  actions: string[]
  audit: boolean
}

export type TideAuditKind = "action" | "record"
export type TideRecordAuditOperation = "create" | "update" | "delete"
export type TideAuditValueMode = "recorded" | "field_only" | "redacted"
export type TideAuditOutcome =
  | "started"
  | "succeeded"
  | "replayed"
  | "conflict"
  | "failed"

/**
 * One changed field in a record audit event. The wire already decided what
 * may be shown: values arrive only in `recorded` mode, and a renderer never
 * reconstructs what redaction withheld.
 */
export interface TideAuditFieldChange {
  field: string
  before_present: boolean
  after_present: boolean
  value_mode: TideAuditValueMode
  before?: unknown
  after?: unknown
}

export interface TideAuditEvent {
  event_id: string
  entity: string
  kind: TideAuditKind
  action: string | null
  operation: TideRecordAuditOperation | null
  identity: unknown
  principal: string
  channel: string
  correlation_id: string
  started_at: string
  outcome: TideAuditOutcome | null
  finished_at: string | null
  error_code: string | null
  source: "user" | "action" | "system" | null
  changes: TideAuditFieldChange[]
}

/** Bounded newest-first history for one authorized record. */
export interface TideAuditHistory {
  wire_version: "0.1"
  entity: string
  identity: unknown
  events: TideAuditEvent[]
}

/** One record a search found: its identity, and how it names itself. */
export interface TideSearchHit {
  identity: unknown
  display: string
}

/** Every hit one entity contributed, bounded and saying so. */
export interface TideSearchGroup {
  entity: string
  label: string
  records: TideSearchHit[]
  truncated: boolean
}

/** Grouped hits for one search, in the model's own entity order. */
export interface TideSearchResult {
  wire_version: "0.1"
  text: string
  groups: TideSearchGroup[]
}

export interface TideSessionInfo {
  wire_version: "0.1"
  application: string
  application_version: string
  schema_version: string
  authentication: string
  principal: string
  roles: string[]
  reports: string[]
  entities: Record<string, TideEntityCapabilities>
  /**
   * True only where this principal may administer identities *and* this
   * server owns some. A provider administers its own, and development
   * authentication has no accounts at all.
   */
  administration: boolean
}

/** One compiled role and the permissions it carries. Never editable here. */
export interface TideRoleGrants {
  name: string
  grants: string[]
}

export interface TideRoleCatalogue {
  roles: TideRoleGrants[]
}

/** One account TIDE owns. There is no password material on the wire. */
export interface TideLocalUser {
  username: string
  display_name: string
  enabled: boolean
  roles: string[]
  created_at: string
  password_changed_at: string
}

export interface TideLocalUserList {
  users: TideLocalUser[]
  truncated: boolean
}

export interface TideBrowserAuthenticationInfo {
  enabled: boolean
  mode: "oidc" | "password" | "development" | null
  login_path: string | null
  session_path: string | null
  logout_path: string | null
}

export interface TideBrowserSessionInfo {
  csrf_token: string
}

export interface TidePresentationFormat {
  decimal_places: number | null
  thousands_separator: boolean
  display: string | null
}

export interface TidePresentationReference {
  entity: string
  resource_path: string
  identity_field: string
  display_template: string
}

export interface TideValueLabel {
  value: boolean | number | string
  label: string
}

export interface TidePresentationColumn {
  name: string
  label: string
  field_type: string
  alignment: TideAlignment
  format: string | null
  format_options: TidePresentationFormat | null
  target_entity: string | null
  reference: TidePresentationReference | null
  values: readonly TideValueLabel[]
}

export interface TideLookupSource {
  entity: string
  field: string
}

/**
 * The edge as a query sends it: beside it, the values of the record being
 * edited that the edge's filter reads (`$this`), keyed by the paths the
 * lookup contract lists under `this`. Omit `this` when it lists none.
 */
export interface TideLookupSourceInput extends TideLookupSource {
  this?: Record<string, unknown>
}

/**
 * The related edge: one owner's associated rows, named by the owner, the
 * collection and the owner's identity. The server turns it into its own
 * condition and checks the owner as a direct read would, so the body
 * carries the edge and never an expression.
 */
export interface TideRelatedSource {
  entity: string
  field: string
  identity: number | string
}

export interface TidePresentationLookup {
  view: string
  title: string
  owner_entity: string
  field: string
  target_entity: string
  resource_path: string
  query_path: string
  identity_field: string
  columns: TidePresentationColumn[]
  search_fields: string[]
  page_size: number
  operations: TideOperation[]
  create_view: string | null
  /**
   * Present only when the reference declares a lookup filter: echo it as
   * `lookup_source` on every query this contract names. When absent, send
   * nothing -- an older server forbids keys it does not know. Optional for
   * version skew: an older server omits the field entirely.
   */
  source?: TideLookupSource | null
  /**
   * Present only when the filter reads the record being edited: the paths
   * whose values every query beside `source` must hand over as
   * `lookup_source.this`, each keyed by the path or a prefix of it -- the
   * server walks the rest. Absent from an older server, which reads none.
   */
  this?: string[] | null
}

export interface TidePresentationFormField
  extends TidePresentationColumn {
  writable: boolean
  lookup?: TidePresentationLookup | null
  required: boolean
  /**
   * A change rule runs when this field changes: the form asks
   * `/_tide/on-change` what else the record changes to. Optional because
   * an older server never says it -- and a form that does not ask still
   * saves right, since the save works the rules out.
   */
  sets_off_rules?: boolean
  help: string | null
  max_length: number | null
  choices: string[]
  regex: string | null
  numeric_mask: string | null
  precision: number | null
  scale: number | null
  minimum: string | number | null
  maximum: string | number | null
  /** Extensions a file field's picker may offer; empty means any kind. */
  accept?: string[]
  max_size_bytes?: number | null
  /**
   * Where this file field's uploads go. Absent when there is nowhere to
   * send them -- the caller may not write the field, or the entity is not
   * exposed -- and a control with no upload path offers no upload.
   */
  upload_path?: string | null
}

/**
 * What a record says about the file one of its fields holds. Never where
 * the file is: the only way to the bytes is the record's download route.
 */
export interface TideAttachmentValue {
  identity: string
  filename: string
  /** Null for a file another store keeps, when the record has no size. */
  size: number | null
  content_type: string
}

/**
 * A filter the view declares and this principal may ask for. What it
 * *says* is an expression the server holds; a request names it.
 */
export interface TidePresentationNamedFilter {
  name: string
  label: string
}

/** A view's declared filter, named beside the view that declares it. */
export interface TideNamedFilterRef {
  view: string
  name: string
}

export interface TideSummaryRequest {
  field: string
  function: string
}

export interface TideDistinctValue {
  value: unknown
  display: string | null
}

export interface TideDistinctResult {
  field: string
  values: TideDistinctValue[]
  truncated: boolean
}

export interface TideSummaryValue extends TideSummaryRequest {
  value: unknown
}

export interface TideViewStateColumn {
  name: string
  label: string | null
}

/**
 * A person's own arrangement of one browse view, stored on the server.
 * Empty `columns` means no customization: the declared view applies.
 */
export interface TideViewState {
  columns: TideViewStateColumn[]
}

/**
 * One named grid state: the components a browse screen restores.
 * `columns` is a snapshot of the arrangement, or null to follow the
 * person's standing arrangement of the view.
 */
export interface TideSavedView {
  name: string
  named_filter: string | null
  value_filters: Record<string, unknown[]>
  /**
   * Operator conditions beside the membership map -- ranges and contains.
   * Optional both ways: an older server never sends it, and the client
   * omits it when empty so membership-only views still save there.
   */
  conditions?: TideFilterInput[]
  sort: TideSortInput[]
  columns: TideViewStateColumn[] | null
}

export interface TideSavedViewList {
  views: TideSavedView[]
}

/** One saved view carrying the browse it belongs to -- the home catalogue. */
export interface TideOwnSavedView extends TideSavedView {
  view: string
}

export interface TideSavedViewCatalog {
  views: TideOwnSavedView[]
}

export interface TideBrowseMassUpdate {
  /** The `_mass-update` door under the browse's resource path. */
  path: string
  /**
   * The declared concurrency token whose value already rides every loaded
   * row -- explicit null means the entity declares none and targets travel
   * without assertions.
   */
  version_field: string | null
  /** The most targets one request accepts. */
  limit: number
}

export interface TideMassUpdateTarget {
  identity: number | string
  /**
   * The version this client observed, spelled the way If-Match spells it:
   * an integer, "null" for a row whose adopted token was never written,
   * or omitted only when the entity declares no version field.
   */
  version?: number | "null"
}

export interface TideMassUpdateOutcome {
  identity: number | string
  status: "updated" | "refused"
  code: string | null
  message: string | null
  issues: TideValidationIssue[]
  notices: TideValidationIssue[]
  version: number | null
}

export interface TideMassUpdateResult {
  /** Per-row outcomes in request order, with the counts already summed. */
  outcomes: TideMassUpdateOutcome[]
  updated: number
  refused: number
}

/**
 * An action this principal may run over a selection of a browse's rows:
 * everything needed to ask first and to call, like the mass-update door.
 */
export interface TideBrowseSelectionAction {
  name: string
  label: string
  /** The `_actions/{name}` door under the browse's resource path. */
  path: string
  idempotent: boolean
  /** The question asked before it runs, as declared. */
  confirm: string | null
  parameters: TideParameter[]
  /** As on the mass-update door: null means targets travel without versions. */
  version_field: string | null
  limit: number
}

export interface TideActionSelectionOutcome {
  identity: number | string
  status: "executed" | "refused"
  code: string | null
  message: string | null
  issues: TideValidationIssue[]
  notices: TideValidationIssue[]
  version: number | null
}

export interface TideActionSelectionResult {
  /** Per-row outcomes in request order, with the counts already summed. */
  outcomes: TideActionSelectionOutcome[]
  executed: number
  refused: number
}

export interface TideBrowsePresentation {
  view: string
  entity: string
  label: string
  resource_path: string
  query_path: string
  identity_field: string
  columns: TidePresentationColumn[]
  search_field: string | null
  search_label: string | null
  named_filters: TidePresentationNamedFilter[]
  /**
   * Every field a person may arrange this browse to show -- the offer
   * behind the column chooser. Optional for the version-skew reason the
   * neighbours give; absence means no chooser.
   */
  available_columns?: TidePresentationColumn[]
  sortable_fields: string[]
  /**
   * Shown columns a per-column value filter can constrain. Optional for
   * the same version-skew reason as `summaries`; absence means no funnels.
   */
  filterable_fields?: string[]
  /**
   * What the footer asks of every page query, already column-filtered.
   * Optional because a bundle can be newer than the server it is served
   * by, and a browse against such a server still has to draw.
   */
  summaries?: TideSummaryRequest[]
  /**
   * How this browse offers editing. Optional for the same version-skew
   * reason; an older server means form editing, which is what absence
   * defaults to everywhere this is read.
   */
  edit?: "form" | "inline"
  /**
   * Which files this principal may take this view away as. Empty or
   * absent means no control at all -- either the principal does not
   * hold the export capability, or the server has no writer for the
   * format. Optional for the same version-skew reason as `summaries`.
   */
  export_formats?: TideBrowseExportFormat[]
  page_size: number
  operations: TideOperation[]
  detail_view: string | null
  /**
   * The mass-update door, present only where this server generates it and
   * this principal may update. Optional for the version-skew reason the
   * neighbours give, and deliberately so: absence -- old server or no
   * permission alike -- means offer no selection and no dialog.
   */
  mass_update?: TideBrowseMassUpdate | null
  /**
   * Actions offered over a selection of rows. Optional for the version-skew
   * reason its neighbours give: an older server sends none, and the grid
   * offers none.
   */
  selection_actions?: TideBrowseSelectionAction[]
}

export interface TidePresentationFormGroup {
  kind: "group"
  label: string
  rows: string[][]
  tab: string | null
}

export interface TidePresentationFormCollection {
  kind: "collection"
  name: string
  label: string
  record_label: string
  entity: string
  view?: string
  identity_field?: string | null
  sequence_field?: string | null
  columns: TidePresentationColumn[]
  fields?: Record<string, TidePresentationFormField>
  groups?: TidePresentationFormGroup[]
  actions?: Array<"add" | "apply" | "remove">
  draft_operations?: Array<"create" | "update">
  writable?: boolean
  tab: string | null
  /**
   * `"related"` for an associated collection: rows that are not part of
   * the record, listed through the target's own query with the related
   * edge and never read off the record or sent with its save. Absent or
   * null for rows the record owns. Optional for the version-skew reason
   * the browse's neighbours give: an older server never says it.
   */
  source?: "related" | null
  /**
   * The line field naming the record it belongs to, present only when a
   * line's picker reads through it (`$this.course.course_type`): read that
   * hop on the record being edited and hand it over as `course.course_type`.
   */
  owner_field?: string | null
  /** Where a related list asks for its rows; only with `source`. */
  query_path?: string | null
  /** The target's resource, for its distinct values; only with `source`. */
  resource_path?: string | null
  /** What a related list may sort by, by the browse's own rules. */
  sortable_fields?: string[]
  /** Which of its columns a funnel may constrain. */
  filterable_fields?: string[]
  /** The page a related list asks for -- the browse's own. */
  page_size?: number | null
}

export type TidePresentationFormSection =
  | TidePresentationFormGroup
  | TidePresentationFormCollection

export interface TidePresentationFormAction {
  name: string
  label: string
  idempotent: boolean
  // A renderer opens a dialog when any of these is required and offers
  // them all there; an optional-only action stays one click. Optional in
  // the type for the same reason a report's is: a manifest from an older
  // server simply has none, and the action then behaves as before.
  parameters?: TideParameter[]
  /** The question a form asks before it runs the action, as declared. */
  confirm?: string | null
}

export interface TideFormPresentation {
  view: string
  entity: string
  label: string
  display_template: string | null
  fields: Record<string, TidePresentationFormField>
  sections: TidePresentationFormSection[]
  actions?: TidePresentationFormAction[]
}

export interface TidePresentationNavigationItem {
  view: string
  entity: string
  label: string
}

export interface TidePresentationNavigationGroup {
  label: string
  items: TidePresentationNavigationItem[]
}

export type TideParameterType =
  | "string"
  | "integer"
  | "decimal"
  | "boolean"
  | "date"
  | "datetime"

// One value a renderer collects as text before building a summary. The wire
// `required` flag means the caller must supply it: a parameter with a
// server-side default arrives here as optional.
export interface TideParameter {
  name: string
  label: string
  type: TideParameterType
  required: boolean
}

export interface TidePresentationReport {
  name: string
  title: string
  kind: TideReportKind
  entity: string
  resource_path: string
  export_formats: TideReportExportFormat[]
  // Absent or empty for record reports: their identity is bound from the URL.
  parameters?: TideParameter[]
}

export interface TidePresentationManifest {
  wire_version: "0.1"
  application: string
  application_version: string
  schema_version: string
  principal: string
  navigation: TidePresentationNavigationGroup[]
  views: Record<string, TideBrowsePresentation>
  forms: Record<string, TideFormPresentation>
  reports?: Record<string, TidePresentationReport>
}

export interface TideReportValue {
  label: string
  text: string
  alignment: TideAlignment
}

export interface TideReportColumn {
  name: string
  label: string
  alignment: TideAlignment
}

export interface TideReportCell {
  text: string
  alignment: TideAlignment
}

export interface TideReportGroup {
  values: TideReportValue[]
  row_start: number
  row_count: number
  footer_values: TideReportValue[]
}

export interface TideReportDocument {
  wire_version: "0.1"
  report: string
  title: string
  application: string
  generated_at: string
  header_text: string[]
  record_values: TideReportValue[]
  detail: {
    columns: TideReportColumn[]
    rows: TideReportCell[][]
  }
  footer_values: TideReportValue[]
  page_footer_template: string
  suggested_filename: string
  groups?: TideReportGroup[]
}

/** One record's file, on its way to being saved by whoever asked for it. */
export interface TideAttachmentDownload {
  blob: Blob
  filename: string
}

export interface TideBrowseDownload {
  blob: Blob
  filename: string
  /** Rows in the file. */
  rows: number
  /** Rows the query admits. Fewer in the file means the cap stopped it. */
  total: number
}

export interface TideReportDownload {
  blob: Blob
  filename: string
}

export interface TideValidationIssue {
  rule: string
  message: string
  fields: string[]
  severity: string
}

export interface TideProtectionMetadata {
  protected_fields?: string[]
  writable_fields?: string[]
  /** On a line of an owned collection: the fields its own locks hold on this line. */
  locked_fields?: string[]
  actions?: Record<string, TideRecordActionState>
  /** How each reference on this record names its target, resolved server-side. */
  references?: Record<string, string>
  /**
   * What a successful write still wants said: info-severity issues, and
   * the warnings the request acknowledged. Absent on reads and on writes
   * with nothing to say.
   */
  notices?: TideValidationIssue[]
  /**
   * What the entity's `appearance:` rules made of this record, evaluated
   * server-side. Absent when no rule matched -- and `string` rather than the
   * renderer's own union, because a server one version ahead may name an
   * emphasis this bundle has never heard of.
   */
  appearance?: {
    record?: string
    fields?: Record<string, string>
    /**
     * Fields a rule hides on this record. Presentation only: the value is
     * right here in the payload, and a field a principal may not read is
     * withheld by the server as `protected_fields` instead.
     */
    hidden?: string[]
  }
}

export interface TideRecordActionState {
  visible: boolean
  enabled: boolean
}

export type TideRecord = Record<string, unknown> & {
  _tide?: TideProtectionMetadata
}

export interface TideRecordSnapshot {
  record: TideRecord
  etag: string | null
}

export interface TideRecordPage {
  records: TideRecord[]
  next_cursor: string | null
  /** Whole-filtered-set answers; null or absent when the query asked for none. */
  summaries?: TideSummaryValue[] | null
}

export interface TideQueryInput {
  filters: TideFilterInput[]
  sort: TideSortInput[]
  limit: number
  cursor: string | null
  summaries?: TideSummaryRequest[]
  /** The reference edge a picker query serves; omit entirely when none. */
  lookup_source?: TideLookupSourceInput
  /** The view's chosen named filter; omit entirely when none. */
  named_filter?: TideNamedFilterRef
  /** The owner whose associated rows these are; omit entirely when none. */
  related?: TideRelatedSource
}

export interface TideConnection {
  session: TideSessionInfo
  presentation: TidePresentationManifest
}
