# Presentation Model

## Generated defaults and overlays

Every entity produces useful default browse, edit, and lookup views without a
designer. Applications customize these views through deterministic overlays
instead of copying generated output.

The resolution order is:

```text
Framework defaults
        -> application defaults
        -> named preset
        -> entity presentation settings
        -> specific view overlay
        -> permitted deployment/user preferences
        -> runtime security enforcement
```

Security is never weakened by an overlay or preference.

## Naming one record

An entity `label` names a list, so it is plural. Screens that name a single
record — a lookup title, a delete confirmation, the row editor under an inline
collection — need the singular, and `record_label` states it:

```yaml
entity: sales.InvoiceLine
label: Invoice Lines
record_label: Invoice Line
```

`presentation.record_label` is the one implementation. Undeclared, it guesses
from the plural using the few English endings it can get right (`Entries` →
`Entry`, `Invoices` → `Invoice`, `Address` unchanged) and otherwise leaves the
label alone. Declare `record_label` for any wording that guess cannot reach —
every non-English label, and English plurals that are not formed by suffix.

A collection is named after what its own form calls it rather than after the
target entity: a form labelling the section **Lines** offers an **Add Line**,
not an **Add Invoice Line**. A declared `record_label` still wins over both.

## Naming a stored value

A `choice` field stores what the model author wrote — `in_progress`, `posted` —
and every renderer shows it as words. `labels.value_label` is the one
implementation: underscores become spaces, and the result is title-cased.

It is deliberately not `humanize`. `humanize` names identifiers TIDE exposes,
where splitting `customerName` into "Customer Name" is the whole point;
`value_label` names the application's own data. The consequence is that a
choice written `inProgress` reads "Inprogress" rather than "In Progress", so
write choice values in `snake_case`. There is no per-choice label to declare
instead; whether there should be is open.

## Shared defaults

Application-wide behavior belongs in `presentation/defaults.yaml`:

```yaml
navigation:
  - label: Sales
    items:
      - view: sales.Invoice.browse
  - label: Master Data
    items:
      - view: crm.Customer.browse
      - view: catalog.Product.browse

browse:
  page_size: 25
  incremental_search: true
  zebra_stripes: true
  confirm_delete: true
  keymap: standard
  actions: [new, edit, delete, refresh, close]

form:
  label_position: left
  label_width: 18
  show_required_indicator: true
  validate_on_leave: true
  keymap: standard
  actions: [save, cancel]

lookup:
  page_size: 15
  incremental_search: true
  close_after_selection: true
```

`navigation` is the portable application workspace definition. Groups and
items retain YAML order, every item must name one browse view, and a browse
view may appear only once. An omitted item label uses the target entity label.
The compiler rejects empty groups, invalid labels, unknown/non-browse views,
and duplicates with `TIDE249`.

Renderers intersect this definition with the authenticated principal's list
capabilities and remove empty groups. The Web shell renders the result as
responsive grouped navigation and keeps each visited workspace alive,
preserving its query, loaded records, selection, and per-view column settings.
Textual's compact workspace selector uses the same item order and labels.
`--view` remains a deep-link/startup override; an accessible view omitted from
explicit navigation is made reachable for that launch without changing YAML.
Any later renderer must consume this same normalized contract rather than
interpreting the source independently.

Remote renderers receive the safe browse subset at
`GET /api/v1/_tide/presentation`. The versioned manifest contains only
navigation items the principal can list and only columns that principal may
read. Search, named filters, and sort choices are removed when they depend on a
protected field -- for a named filter, when its expression reads anything the
principal may not. A named filter is listed by name and label; what it means
stays on the server and a query names it. It also supplies the generated resource/query paths, identity
field, labels, types, formats, alignment, reference targets, fetch size, and
available operations. This is presentation discovery, not authorization:
FastAPI rechecks every subsequent request. Raw YAML, expressions, credentials,
and hidden or inaccessible metadata are not transferred to the renderer.

For browse views, `page_size` is the bounded server fetch batch, not a
requirement to expose page-navigation controls. Textual and the Web grid fill
the visible list, retain already loaded rows, and request the next opaque
cursor batch near the scroll boundary. Sorting, filtering, searching, switching views, or
refreshing starts a new secured cursor sequence.

Existing-record forms may expose **Previous** and **Next** without
reintroducing page navigation, with Page Up and Page Down mapped to those
actions at form scope. Adjacency is resolved from the current browse query's loaded
identities; moving forward from its last loaded row requests the next opaque
cursor batch and then opens the adjacent identity through the authenticated
record API. The renderer replaces values, editability, actions,
collections, ETag, title, and navigation state within the same dialog so its
position and size stay stable. It keeps the source form intact on failure and
rejects navigation while its supported draft differs from the original. These
controls are navigation affordances, not authorization or storage paths.

The compiled browse column order remains the portable default shared by every
renderer. A renderer may layer a local personal order and widths over that
default. The Web grid does, keyed by application, view, and authenticated
principal. Dragging a
heading or resizing a divider updates only that renderer's local settings; it
never edits YAML, changes another user's layout, or alters the TUI/default.
Stored layouts use stable field names, so known columns survive metadata
additions or removals and new columns fall back into metadata order. **Best
Fit** sizes columns from currently loaded contents only. **Reset Layout**
removes the personal override and restores metadata order plus default fitted
widths. A new Web layout applies Best Fit once after its first loaded batch; it
does not continuously resize after refresh or fetch an entire remote dataset
for measurement.

Publishing a changed shared default is a distinct privileged designer action.
It must use the compiler-validated Designer service and approved YAML save
boundary rather than promoting a personal GUI setting implicitly.

An editable form uses compiled group/row placement, distinguishes read-only
fields, and chooses Boolean, choice, numeric-mask, regex-mask, and ordinary
text editors from field metadata. Session capabilities are only advisory
control visibility: create and update requests still go through FastAPI, where
permissions, row rules, normalization, uniqueness, validation, and concurrency
remain authoritative. Updates send the observed strong ETag when the entity
defines one.

A reference must opt into `editor: lookup` and resolve a lookup view whose
target is list-accessible to the authenticated principal. The renderer shows
its readable columns and debounces search across the declared search fields.
Choosing a row does not assign it locally: the renderer calls the shared
reference-selection endpoint so `on_select` defaults, field-write
authorization, and protected source values remain server-owned.

When the reference configuration declares `allow_create: true`, resolves a
target form, and the session advertises target create access, **New** opens
that same metadata-driven form. **Save & Select** commits the referenced record
independently and then applies its identity to the still-unsaved parent draft.
Invoice editing uses this contract for Customer and for Product inside
InvoiceLine.

The inline-collection contract resolves the collection field, target entity,
inline view, table columns, editor rows, actions, nested draft operations, and
writable fields. The editor follows metadata row placement, and
Add/Apply/Remove remain explicit local-draft operations. Product selection goes
through the shared server reference-selection endpoint, so Description and Unit
Price assignments use the same authorization and `on_select` semantics as
Textual and API clients.

Applying a line evaluates stored computed fields locally for a non-authoritative
line/Invoice total preview. Final Save applies the selected line, includes
existing nested identities, and filters inverse, computed, read-only, protected,
and unknown fields before one ETag-protected parent mutation. The application
service remains authoritative for normalization, validation, recomputation,
row/field policy, concurrency, and the transaction. If nested draft capability
is absent, the renderer keeps the collection visible but read-only rather than
bypassing the server contract.

Textual consumes the resolved browse action list rather than inventing a
separate toolbar contract. `delete` is shown only when it is present in that
list and the current principal has the entity's explicit delete permission.
With `confirm_delete: true`, the selected record's display value is shown in a
modal whose safe default is **Keep record**; Escape also cancels. Confirmation
calls `RecordsService.delete()` with the observed version, then refreshes the
browse. Reference restrictions remain service errors and are translated into a
relationship-aware message without giving the renderer repository access.

Record-edit concurrency follows the same renderer/service split. When a commit
reports `stale_version`, the TUI reads the current secured record and passes the
original, current, and draft values to the shared three-way conflict comparer.
The review surface labels genuine overlaps separately from changes made only by
the current user or another user. Users may keep the draft open, discard it and
reload, or explicitly select **Use Current**/**Use Mine** for every overlapping
field. A complete resolution plan carries draft-only and explicitly selected
values into a fresh `RecordSession`; it never mutates storage from the dialog.
Field permissions and `immutable_when` are reevaluated against the current
record before rebasing, so a concurrent workflow transition cannot carry an
edit into a newly read-only field. The user reviews and saves the resulting
form through normal validation. The same contract works with local and
HTTP-backed services and is rendered by both Textual and the Web shell.

A remote renderer reacts to the typed API `stale_version` error by re-reading
the current secured record and passing the same field set to that comparer. Its
review surface shows Original, Current, Your draft, and Resolution columns. A
complete plan reopens a new metadata-driven form with the current ETag; the
review itself never retries or writes. Current-only values win automatically, draft-only
values are carried when still writable, and every overlap requires an explicit
Current/Mine choice. Nested lines are intentionally one collection conflict
unit until TIDE defines stable row identity and ordering semantics for a safe
child-level merge.

Form-domain actions are the intersection of the compiled form action order,
entity action definitions, and the authenticated session capability list.
`visible_when` and `enabled_when` are reevaluated against the current local
draft for responsive controls, but remain advisory: FastAPI authorizes and
validates execution again. The first rendered action is Invoice **Post**.

When an action is invoked, the renderer applies the selected collection row
and validates the draft. A changed create/update draft is committed first; the
action request then carries the ETag returned by that commit and a unique
per-attempt idempotency key. If the save succeeds but the action fails, the saved form is reopened with
its current ETag and the failure message. A stale failure enters the same
three-way review contract rather than introducing last-write-wins behavior.

Form `layout` is a shared semantic contract, not a renderer hint. One
renderer-neutral resolver produces ordered group rows, collections, tabs,
actions, and hidden-field decisions for Textual and Web. A row such as
`[number, invoice_date]`
therefore means the same visual pairing everywhere. Surface-specific metadata
may control measurements, but it may not independently regroup fields.
`settings.compact_groups: true` is also portable: Studio retains the authored
groups, while renderers resolve their scalar fields in order into one
two-column header before collection sections.

Remote Web clients receive a capability-filtered form projection rather than
raw layout YAML. It includes only readable scalar fields, authorized inline
collection columns, and safe editor facts: field type, principal-level
writable hint, required/help state, choices, bounded masks, numeric
constraints, and resolved defaults. The record resource may
add a safe, server-evaluated list of fields currently writable for
presentation; an absent or empty list renders an existing record read-only.
This state and client-side validation are advisory and never replace
mutation-time service authorization, normalization, workflow checks, or
validation.

Web create and update use the generated REST resource; exact decimal drafts
remain text until the server parses them, update submits only changed fields,
and an observed ETag is returned through `If-Match`.

For a scalar reference configured with `editor: lookup`, the safe manifest
projects the compiler-approved lookup view, readable columns, declared
search fields, target/query/selection paths, bounded page size, and optional
authorized create form. Web uses the ordinary structured query API, then calls
the server reference-selection operation so declarative assignments and
protected values are not interpreted in React. Nested **Save & Select** creates
the target independently and applies it to the preserved parent draft.

An editable Web collection requires the same compiler-resolved inline view,
writable parent collection field, readable child identity, target nested
create/update capability, and writable child fields as the terminal renderer.
The safe projection includes ordered editor groups and Add/Apply/Remove actions,
but no workflow or computed expressions. Product selection uses the same
server reference-selection operation, while the full child replacement is
sent only in one ETag-protected parent mutation. Computed line and Invoice
totals are authoritative after that save. Domain actions and three-way
conflict resolution follow the shared contracts described above.

Record reports follow the same renderer-neutral boundary in every renderer. The
active entity's record report is visible only when it is REST-exposed and
present in the authenticated session capabilities. FastAPI builds and
authorizes the `ReportDocument`; the renderer presents it and offers the shared
controlled export writers. Report metadata and permissions remain authoritative
across renderers.

Summary reports use the same boundary. A summary action is available when the
report belongs to the active entity, is REST-exposed, and appears in the
authenticated session capabilities. A summary that declares parameters
collects them first -- the terminal with a modal, the browser with a form
built from the manifest's parameter metadata -- as strings the report service
types once, a blank input meaning omitted. The server builds the full
authorized `ReportDocument`; the renderer displays its detail table and
offers the shared controlled CSV, HTML, and PDF writers. Current browse
search/filter/cursor state does not silently alter the report's declared
query.

Named presets capture recurring patterns such as `standard_browse`,
`standard_form`, and `master_detail`.

## View overlays

A view mentions only meaningful differences from its generated base:

```yaml
view: crm.Person.edit
base: generated.edit
mode: overlay
extends: standard_form

settings:
  title: Person Details

fields:
  internal_code: {hidden: true}
  email: {width: 40}
  notes: {height: 5, span: full}
```

Unmentioned fields continue to follow inherited and generated behavior. This
allows a newly added model field to appear automatically unless a view has
chosen an explicit fixed layout.

`hidden: true` removes the field from the resolved view's live TUI placement,
including browse columns, form controls, or a collection section and its action
bar. It remains presentation metadata, not an authorization rule; services
continue to enforce field and entity security independently.

## Browse edit modes

`settings: {edit: inline}` on a browse view asks the browser to edit rows in
place: double-click (or Enter) puts the selected row's writable scalar
columns into compact editors, Enter saves, Escape cancels, and leaving a
dirty row saves it -- the reference application's own contract. The row is
not a second write path: entering an edit reads the record fresh (so
`writable_fields`, appearance locks and the version are the server's
current word), the draft/validate/diff helpers are the form's own, and the
save is the same `PATCH` with `If-Match` the form sends -- a refused save
keeps the row editing with the field marked, a stale one stops editing and
says so. Reference and collection columns stay read-only in the row;
creating still opens the form, which knows the fields a grid does not
show. The default is `form`, the terminal always edits through its form,
and an unknown value is refused wherever it is declared (`TIDE285`).

## Browse summaries

A browse view's `summaries:` mapping asks for one aggregate per shown column
from the closed set `sum`/`count`/`avg`/`min`/`max` (see
[METADATA-V0](METADATA-V0.md) for validation and
[the query contract](QUERY-AND-CONCURRENCY.md) for semantics). The author
declares the function; each renderer owns the words and the placement. The
terminal draws a one-line bar under the table -- `Number Count 9  ·  Total
Sum 18,397.15` -- and the browser a footer band whose answers sit under their
columns. Both request the aggregates with the page query, so the values follow
every search, named filter, and row policy, and answer for the whole filtered
set rather than the rows fetched so far. The presentation manifest carries the
declaration to remote renderers filtered the way columns are: a summary over
a field the principal cannot read leaves the manifest with its column, so a
grid never sends a request the server would refuse.

## Semantic layouts

Shared layouts describe structure rather than pixel or terminal coordinates:

```yaml
view: sales.Invoice.edit
entity: sales.Invoice
kind: form
extends: standard_form

layout:
  - group: Invoice
    tab: Details
    rows:
      - [number, invoice_date, status]
      - [customer]

  - collection: lines
    tab: Details
    view: sales.InvoiceLine.inline_edit
    actions: [add, apply, remove]

  - group: Totals
    tab: Summary
    align: right
    rows:
      - [subtotal]
      - [tax]
      - [total]

actions: [cancel, save, post]
```

The Textual renderer converts this structure into character-cell layouts. A
future web renderer uses responsive layout rules. Surface-specific adjustments
remain possible:

```yaml
surfaces:
  tui:
    minimum_width: 100
    collection_height: 14

  web:
    maximum_content_width: 1400
    collapse_header_below: 800
```

Inline collection editors honor the order declared by `layout.rows`
independently of the collection table's `columns` order. Each row may contain
one or two fields; the Textual renderer places the first field in the left
column and the second in the right, then traverses the complete left column
before the right column. When no inline layout is declared, the renderer falls
back to the editable `columns` order. This lets an invoice line editor place
`product` before `description` without changing the line table layout.

Studio derives the same resolved terminal tracks from the compiled view. For
view-local `columns` and `layout.rows`, developers can move a field up or down
inside its current table, form, or inline track. The operation is expressed as
a bounded sequence move or atomic slot-swap command batch, so compiler
validation, provenance, exact diff, undo/redo, and approved persistence remain
consistent with raw YAML authoring. Inherited or generated tracks are displayed
but remain read-only until an explicit overlay-creation operation is added.

Local layout fields may also swap left/right with the same-position field in
the opposite track when both placements belong to the same group. This strict
swap rule avoids unsupported empty cells and prevents an apparently visual
operation from changing group ownership. Studio can add an unused entity field
to locally owned columns/layout and remove a view placement without touching
the entity definition. Inline add/remove changes `columns` and `layout.rows`
atomically so the editor's completeness rule remains valid.

Form/inline additions choose a destination from the resolved local field
groups. Studio can create and rename a group, reorder it across an adjacent
field group, and remove it after it becomes empty.

Form layout sections may declare a portable `tab` label. Sections with the same
label share one tab; unlabelled sections appear under **General** when any tab
is declared. A collection section may order any subset of `add`, `apply`, and
`remove`, while a form-level `actions` sequence orders `cancel`, `save`, and
the entity's declared domain actions. Omitting either action sequence preserves
the generated defaults. The compiler rejects empty/unsafe tab labels, duplicate
or unknown actions, collection views that are not compatible inline editors,
and a section over an associated collection that names anything but a browse
view of its target or declares actions (`TIDE244`).

An associated collection -- one without `cascade` -- is a list of another
entity, not rows of the record, so its section is a related list:

```yaml
  - collection: invoices
    view: sales.Invoice.browse
```

The manifest marks it `source: "related"` and gives the target's query and
resource paths, and -- from the browse it names, for this principal --
`sortable_fields`, `filterable_fields` and `page_size`; an owned section
carries none of them. A renderer reads its rows through the target's own
query with the related edge, shows the browse's columns less the inverse,
sorts, filters and pages them on the server, and opens a row as a record of
its own. The web renderer's list is described in `WEB-UI.md`. The terminal
renderer lists the same rows through the same edge on the record screen, a
page at a time as the cursor reaches the end; in v1 it does not sort,
filter or open them.

Studio's **Layout…** dialog edits that same shared contract. It assigns/clears
tabs, moves complete group or collection sections, adds an unused collection
-- an owned one with a compatible inline view and its action bar, an
associated one as a related list naming a browse of its target and no action
bar -- removes only the view placement, and edits
record/collection action sequences. These operations are still bounded,
compiler-validated, undoable, diffed, and persisted only through the approved
Designer save boundary.

The target is shared application semantics with limited renderer-specific
presentation, not an identical lowest-common-denominator interface.

The first executable renderer consumes resolved browse, form, inline-edit, and
lookup views directly. It builds `DataTable` columns from view metadata, queries
only through `RecordsService`, resolves reference display text through secured
record reads, and carries opaque continuation cursors for browse navigation.
Reference fields use compact selectors by default; `editor: lookup` opens a
secured, case-insensitive, multi-column search window. Keyboard bindings and
buttons invoke the same service operations.

A lookup may allow nested record creation without closing the parent draft:

```yaml
fields:
  product:
    editor: lookup
    allow_create: true
    create_view: catalog.Product.edit
```

The compiler requires the create view to be a form for the referenced entity.
At runtime, **New** is available only when the current principal has entity
create access. **Save & Select** commits the independent lookup record, closes
the nested form and lookup, selects the new reference, and applies the normal
`on_select` assignments. Cancelling the parent draft does not remove the newly
created master record.

## Semantic formats

Formats centralize Clarion picture-like behavior:

```yaml
formats:
  money:
    decimal_places: 2
    thousands_separator: true
    align: right
    tui_width: 14

  percentage:
    decimal_places: 1
    suffix: "%"
    align: right

  local_date:
    display: "%d.%m.%Y"
    input: ["%d.%m.%Y", "%d/%m/%Y"]
```

A format can influence TUI forms, browses, reports, parsing, and exports. REST
normally returns a machine-readable raw value rather than the formatted display
string.

## Edit masks

Field-level edit masks constrain input independently of display formatting:

```yaml
fields:
  unit_price:
    type: decimal
    precision: 12
    scale: 2
    edit_mask: "0.00"

  code:
    type: string
    length: 30
    edit_mask: {regex: "[A-Z][A-Z0-9-]{0,29}"}
```

The numeric picture `0.00` allows one decimal separator and at most two
fractional digits; on leaving the Textual editor, an entered trailing separator
is padded to the fixed number of places. `0` is the corresponding integer
picture. A comma may be used in the picture for applications that prefer a
comma decimal separator.

Regular expressions validate the completed value rather than trying to infer
which partial keystrokes might eventually become valid. The compiler checks
the expression, `RecordsService` enforces it for every adapter, and OpenAPI
publishes it as the string schema pattern. A renderer may additionally show
validation while the user edits. Numeric precision and scale are likewise
enforced by services; a mask improves entry but never replaces validation.

## Actions and keymaps

Views present first-class actions rather than implementing commands locally.
Shared keymaps assign conservative terminal shortcuts, while a view may add or
remove presentations without changing the action handler.

Keyboard and mouse operations must reach the same action. A button click and
`Ctrl+P` are two presentations of `sales.Invoice.post`, not separate code paths.

## Conditional presentation

The expression system may control non-security presentation behavior:

```yaml
fields:
  cancellation_reason:
    visible_when: "status == 'cancelled'"

  invoice_date:
    editable_when: "status == 'draft'"
```

Application services still enforce write rules and action preconditions. A
hidden or disabled widget is not authorization.

## Diagnostics

Resolved views must be explainable:

```bash
tide view explain sales.Invoice.edit
```

The result should show the final property value and the layer that supplied it.
This is essential once defaults, presets, entity settings, overlays, and user
preferences coexist.
