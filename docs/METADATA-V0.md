# Metadata Contract v0.1

**Status: Accepted and executable.** This document defines the authoring rules
implemented by the initial compiler. It is intentionally smaller than the full
application-model vision.

## Version boundary

Every `tide.yaml` starts with a quoted source-schema version:

```yaml
schema_version: "0.1"

application:
  name: Example
  version: 0.1.0

database: {mode: managed}
```

`schema_version` controls metadata interpretation. `application.version`
versions the application built with that metadata. They are independent.

The compiler rejects unsupported schema versions, unknown properties, missing
required properties, invalid types, duplicate YAML keys, and mappings with
non-string keys. YAML merge keys are not supported; composition belongs in the
TIDE overlay model.

## Scalar behavior

TIDE uses strict boolean parsing. Only `true` and `false`, ignoring case, are
booleans. Values such as `yes`, `no`, `on`, and `off` remain strings. Authors
should quote values when a scalar could otherwise be ambiguous.

## Paths and discovery

Configured model, view, report, preset, and security paths are resolved relative to the
directory containing `tide.yaml`. They must stay inside that project root.
Directories are searched recursively for `.yaml` and `.yml` files.

Entity, view, report, and preset identifiers must be unique. Entity identifiers
and Python handler references use qualified dotted names.

## Current semantic validation

The v0.1 compiler checks:

- field types against the v0.1 set: string, integer, decimal, boolean, date,
  datetime, choice, reference, and collection;
- one primary key per entity and at most one integer concurrency token;
- relationship targets, inverse fields, and collection ordering fields. A
  collection that declares `cascade` is **owned**: its rows are part of the
  record, read, edited and saved with it, and each names the record through
  its `inverse`. One without `cascade` is
  **associated**: rows of the target whose `inverse` names the record, never
  part of it -- absent from the record on every surface and read through
  the target's own query with the related edge;
- display, search, view, and report field references;
- semantic format and presentation-preset references;
- action handler shape, explicit action access, and shortcut conflicts;
- static project-handler module/function resolution without importing code;
- a validation answered by `assert` or by `handler`, never neither or both
  (`TIDE222`); a validation has no `run` list;
- an action's `selection` is `single` or `multiple`, and its `confirm`, when
  given, is not empty;
- permission declarations, role grants, row policies, and field policies,
  including the reserved `tide.` namespace (`TIDE286`);
- the safe typed expression subset, relationship paths, parameters, expected
  result types, and computed field cycles;
- action-only/system fields being read-only to adapters;
- defaults: a constant, or `{expression: ...}` worked out when the record is
  made -- it reads no field (`TIDE306`), alone may read `now()` (`TIDE302`)
  and has the field's type (`TIDE307`);
- decimal precision/scale consistency and edit-mask compatibility: numeric
  picture masks must match their field type and declared scale, while regular
  expression masks are limited to string fields (`TIDE243`);
- collection views plus record-report access, primary-key parameter queries,
  typed expressions, root fields, detail collections/columns, and named formats
  (`TIDE251-256`);
- reference editor modes and lookup-view target compatibility (a picker
  only chooses; what the choice fills is a change rule, and `on_select` is
  refused as an unknown key, `TIDE102`);
- `lookup_filter` declarations: reference fields only (`TIDE293`), with the
  expression validated as a boolean over the *target* entity's fields. Its
  one parameter is `$this`, the record being edited: `$this.<path>` must name
  a field of the record, walk only through references (`TIDE303`/`TIDE305`)
  and end on one stored value -- not a collection, not a calculated field
  (`TIDE306`); bare `$this`, and `$this` anywhere else, is `TIDE304`. A
  lookup filter alone may fold one of the target's own collections with a
  condition, `any(collection, condition)`, the condition reading the folded
  rows' own fields, `$this` and constants (`TIDE306`);
- `soft_delete` declarations: the marker field must exist, be an `integer`
  or a `boolean`, and be `readonly` (`TIDE294`);
- `stored_as` on `time` fields only (`TIDE295`);
- a named filter, declared on an entity (every browse of it offers it) or on
  a browse view: a boolean expression over the entity that reads no
  calculated field a query cannot compute -- one that reads a collection,
  for instance (`TIDE296`). Filters on a view that is not a browse, or on an
  entity no browse view lists, are refused (`TIDE258`), and so is a browse
  filter reusing the name of one its entity declares (`TIDE259`);
- a row policy or a `lookup_filter` reads no virtual computed field at all:
  both are checked again on the stored row, where nothing is calculated
  (`TIDE297`);
- a rule checked on a record in hand -- a validation's `when` or `assert`,
  an appearance rule's `when`, an action's `enabled_when` or
  `visible_when`, an `immutable_when`, a report item's `expression`, a
  stored calculated field's `expression` -- reads no associated
  collection (one without `cascade`), however it reaches it: those rows
  are a list of another entity, not part of the record, and are absent
  from it on every surface (`TIDE309`). A named filter, a row policy and
  a `lookup_filter` may still read one -- the database answers them -- and
  so may a virtual calculated field, within `TIDE310`;
- a calculated field that reads an associated collection folds its own
  entity's list -- `count`, `sum`, `average`, `min`, `max`, `any`, `all` --
  and reads nothing else of its record; the database answers it. A fold
  mixed with the record's fields, two lists deep, through a reference, or
  over a collection with no `inverse` is refused (`TIDE310`);
- change rules (`on_change`): each `when` names a field the save stores --
  not a calculated field or a collection -- and each `set` names a field a
  person could change that does not set the rule off (`TIDE311`), with an
  expression of that field's type (`TIDE307`) that reads no associated
  collection (`TIDE309`);
- a save hook (`on_save`) names a qualified function in the project
  (`TIDE220`, `TIDE223`-`TIDE225`) on an entity saved on its own: a line,
  saved inside its owner's save, declares none (`TIDE312`);
- a remote file field: `key` names stored text fields of the same entity,
  `size` a stored whole number, `filename` a text field (`TIDE298`), and it
  declares nothing an upload would read (`TIDE299`);
- explicit inline-editor layouts: each row has at most two fields, every
  editable column appears exactly once, and computed, read-only, or hidden
  fields cannot be placed in the editor;
- lookup record creation declarations: `allow_create: true` requires a form
  `create_view` for the referenced TUI-exposed entity with declared create
  access (`TIDE242`);
- globally unique dotted migration identities and collision-free explicit
  table/column rename sources (`TIDE245-248`); rename declarations require an
  identity, managed mode, and a persisted object;
- explicit physical table and persisted-column mappings for legacy databases.

`database.mode` is either `managed` (the default) or `legacy`. Legacy entities
must declare `storage.table`; `storage.schema` is optional. Every persisted
scalar field must declare `column`, and every persisted reference must declare
its existing foreign-key column through `storage`. Missing mappings are
`TIDE228` and `TIDE229` errors. Collections and virtual computed fields are not
persisted and therefore do not require column mappings.

Managed schema evolution may attach `storage.migration_id` and
`storage.renamed_from: {table: ..., schema: ...}` to an entity. A persisted
field may attach `migration_id` and a previous physical column name in
`renamed_from`. These declarations are compiler-validated identity, not
permission to alter a database; `tide db diff` remains read-only. Migration
identities may be retained after a rename so future model versions continue to
refer to the same logical object. See [Schema migrations](MIGRATIONS.md).

Numeric `precision` and `scale` are model constraints, not display hints.
Record services reject values that exceed either limit. `edit_mask` may add a
renderer-neutral input contract: numeric fields accept a picture such as
`"0.00"`, while string fields accept `{regex: "..."}`. Adapters may provide
earlier feedback, but service validation remains authoritative.

Storage exactness depends on the deployment driver. `mssql+pyodbc` binds
`Decimal` values directly and keeps the declared precision. `sqlite+pysqlite` binds through a float and therefore holds 15
significant digits exactly; a field declaring more precision fails the
readiness check rather than rounding on the way in, so a model intended for
SQLite should stay within that limit. Compilation, expression evaluation, and
service-boundary coercion are exact regardless of dialect.

JSON Schema can be exported for each source-file kind:

```bash
tide model schema project
tide model schema entity --output entity.schema.json
```

## Overlay behavior

Views resolve through framework defaults, application defaults, named presets,
entity presentation settings, optional base views, and the specific overlay.
Scalars replace, mappings merge recursively by key, and lists replace. `null`
is a literal value, not an implicit remove operation. Explicit removal remains
a future dedicated operation.

For an `inline_edit` view, `columns` defines the collection table and
`layout[*].rows` optionally defines the separate detail editor. Each layout row
contains one or two field names. The first positions form the left editor
column, the second positions form the right, and keyboard traversal follows
the complete left column before the right. Omitting `layout` retains the
generated editable-column order. Invalid explicit layouts report `TIDE241`.

Form layout sections may declare an optional non-empty, single-line `tab`
label. Repeated labels place sections on the same tab; unlabelled sections use
`General` when at least one tab is present. Form views may declare an ordered
`actions` sequence containing `cancel`, `save`, and action names defined by the
entity. Collection sections may declare an ordered subset of `add`, `apply`,
and `remove`. Omitted sequences use renderer defaults. A section over an owned
collection (one with `cascade`) names an `inline_edit` view of the collection
target. A section over an associated collection names a `browse` view of the
target and declares no `actions`: its rows are not part of the record, so it
is a read-only list of them, read through the target's own query, and each
row is edited as a record of its own. Invalid tab, action-bar, inline-view or
related-view presentation reports `TIDE244`.

A browse view may declare `summaries:`, a mapping from column name to one of
the closed set `sum`, `count`, `avg`, `min`, `max`:

```yaml
columns: [number, invoice_date, customer, status, total]
summaries:
  number: count
  total: sum
```

Each named column must appear in the same view's `columns:` -- diagnostics run
before view resolution, so a summary against inherited columns would have
nothing to look at -- and the function must fit the field: `sum` and `avg`
require an integer or decimal column, `min` and `max` an orderable one
(integer, decimal, string, date, datetime), while `count` accepts any
non-collection field and counts its non-null values. A calculated field a
query can compute -- one value from one row, or a count of an associated
collection the database answers -- is summarized like a stored column;
a collection column, and a calculation worked out only on a record in hand
(`count(lines)` over an owned collection, text joined with `+`), cannot be.
Misplaced summaries report `TIDE283`; a function/type mismatch, or a column
no query can compute, reports `TIDE284` with the reason. The values are computed
server-side over the query's whole filtered set -- never the visible page --
and ride the page envelope; see
[queries](QUERY-AND-CONCURRENCY.md) for the wire contract.

### The reserved `tide.` permission namespace

Permissions beginning `tide.` name capabilities the framework itself answers
for, rather than capabilities of the application's own data. An application
declares one in `permissions:` and grants it through a role exactly like its
own, so the single role expansion still decides everything and no second
authority exists -- but it may not invent one, because a permission nothing
checks reads as a granted capability while granting nothing (`TIDE286`).

There are two today:

| Permission | Permits |
|---|---|
| `tide.users.administer` | administering the identities TIDE owns |
| `tide.records.export` | taking a browse view away as a file |

```yaml
permissions:
  - tide.users.administer
  - tide.records.export

roles:
  administrator:
    grants:
      - tide.users.administer

  sales_clerk:
    grants:
      - tide.records.export
```

`tide.users.administer` permits assigning *declared* roles to accounts, and
enabling or disabling them. Roles and what they grant are compiled: creating a
role, or changing its grants, is an authoring change that goes through the
compiler like every other. See
[security](SECURITY.md#administering-identities).

`tide.records.export` permits exporting a browse view as CSV or XLSX. It is
additional to ordinary `list`, never a replacement, and it can only subtract
from what `list` already allows. It is deliberately **not** a confidentiality
boundary: a caller holding `list` can already page every row an export would
carry. What it separates is reading a grid from carrying it off -- a
distinction deployments make -- and it gives the log an event worth finding a
year later. See [export](API-AND-MCP.md#exporting-a-browse-view).

A browse view's `edit` setting chooses how the browser offers editing:
`form` (the default) opens the record screen, `inline` puts the selected
row's writable scalar columns into editors in place. Like any browse
setting it can be declared application-wide in `presentation/defaults.yaml`,
in a preset, in an entity's `presentation:` block, or on the view, and the
closed set is validated at every one of those sites (`TIDE285`) -- a typo
that silently fell back to form editing would be a switch nobody knows is
off. The terminal deliberately ignores it and always edits through its
form; what a row will actually accept remains the record's own
`writable_fields` and the service's checks, exactly as on the form.

`tide view explain` returns the resolved view plus provenance for every leaf or
replaced collection, including the layer, source file, and source property path.

Application navigation is an ordered list under
`presentation/defaults.yaml`:

```yaml
navigation:
  - label: Sales
    items:
      - view: sales.Invoice.browse
  - label: Master Data
    items:
      - view: crm.Customer.browse
      - view: catalog.Product.browse
```

Group and optional item labels are non-empty single-line text of at most 80
characters. Groups contain at least one item; items name existing browse views;
and a view may appear only once. Omitted item labels use entity labels. Invalid
navigation reports `TIDE249`. Runtime adapters still filter the normalized
items by authenticated list capability; navigation is not authorization.

## Diagnostics

Human diagnostics use:

```text
file:line:column: error [TIDE205] unknown relationship target 'missing.Person'
```

Machine output is available through `tide model validate --json`. Codes and
source locations are compatibility-sensitive. The current ranges are:

| Range | Meaning |
|---|---|
| `TIDE001-012` | file, YAML, and project discovery |
| `TIDE100-103` | typed source-schema validation |
| `TIDE200-269` | model, view, preset, report, handler, and security resolution |
| `TIDE300-312` | expression parsing, safety, and typing; what reads and writes at the save |

Diagnostics carry a severity. Errors fail compilation; warnings do not. A
successful `tide model validate` prints warnings and includes them in the
`--json` output under `warnings`. `TIDE226` is an error: every action must
declare a `permission` or explicitly opt into `unrestricted: true`. Declaring
both forms is rejected with `TIDE227`.

An action's `transition` block has its own codes, described under
[state transitions](APPLICATION-MODEL.md#state-transitions):

| Code | Refused |
|---|---|
| `TIDE270` | the transition names a field that is not a declared `choice` |
| `TIDE271` | a `from` or `to` state the field does not declare |
| `TIDE272` | a state field that is not `write: action_only`, or whose `default` is not one of its states |
| `TIDE273` | a guard written by hand that the transition already derives |
| `TIDE274` | a declared state no transition reaches and that is not the initial one |
| `TIDE275` | a stamp target that is missing, ordinarily writable, or the wrong type |
| `TIDE277` | a value map on something other than a stored integer, string or boolean field |
| `TIDE278` | a value whose type is not the field's -- `true` in an integer map |
| `TIDE279` | the same code captioned twice |
| `TIDE280` | two `appearance` rules declared under one name |
| `TIDE281` | an `appearance` rule granting `enabled` or `visible` rather than subtracting |
| `TIDE282` | an `appearance` rule hiding a record rather than a field |
| `TIDE283` | `summaries` on a non-browse view, without `columns:` beside it, or naming an unshown column |
| `TIDE284` | a summary function its column's type cannot answer, or a column no query can compute (a collection, or a calculation worked out only on a record in hand) |
| `TIDE285` | a browse `edit:` setting outside `form`/`inline`, wherever it is declared |
| `TIDE286` | a `tide.`-prefixed permission the framework does not define |
| `TIDE287` | a `file` field that declares no `max_size` |
| `TIDE288` | a `max_size` above the framework's 100mb ceiling |
| `TIDE289` | a `file` field declaring something that decides about a value it does not hold |
| `TIDE290` | a `file` field in a legacy database, which TIDE may not add a column to |
| `TIDE291` | `max_size` or `accept` on a field that is not a `file` |
| `TIDE298` | a remote file whose `key`, `size` or `filename` names a field that cannot hold it |
| `TIDE299` | `remote` on a field that is not a `file`, or a remote file declaring an upload bound, `required`, `column` or `immutable_when` |
| `TIDE258` | `filters` on a view that is not a browse, or on an entity no browse view lists |
| `TIDE259` | a browse view's filter named like one its entity already declares |

`TIDE276` is separate and applies to any action: an entity may not name one
`cancel` or `save`. A view's `actions:` list mixes domain actions with the form
action bar's built-in discard and commit, and every renderer resolves those two
names as the built-ins — so a domain action sharing one is dropped from every
form while still appearing over REST and MCP.

Reports have the same fail-closed access rule as actions: each report declares
`permission` or explicitly sets `unrestricted: true`. A `kind: record` report
binds one required parameter to its entity primary key and permits one
collection detail band; over an associated collection the band is the
target's own query narrowed to the record, bounded to 500 rows and failing
beyond them. A `kind: summary` report uses SQL-queryable direct
field comparisons joined by `and`, stable stored-field sorting, zero or more
grouping fields, and one or more `count`/numeric `sum` aggregates. Summary
source reads are bounded to `row_limit` (maximum 500) and fail rather than
returning incomplete totals. Report delivery is separately deny-by-default per
interface: REST requires `expose: {rest: true}` and the runtime MCP tool
requires `expose: {mcp: true}`. Arbitrary result sets, OR predicates,
group bands, and broader aggregate functions remain outside this contract.

Entity MCP exposure is also typed rather than an open capability list. The
implemented v0.1 values are `resources: [schema, record]` and
`tools: [search]`. Unknown resource/tool names fail source-schema validation.
An action's `expose.mcp: true` registers its domain-action tool, and a
report's `expose: {mcp: true}` registers its read-only report tool
(`report_<name>`); neither is inferred from entity exposure.
