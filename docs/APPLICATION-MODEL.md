# Application Model

## Purpose

The application model is TIDE's central dictionary. It describes domain
structure and application intent once so that persistence, views, REST, MCP,
reports, validation, and security can share the same meaning.

YAML is the preferred human authoring format. JSON may be accepted and
exported, but both compile into the same normalized `ApplicationModel`.

The source-schema version is separate from the application version:

```yaml
schema_version: "0.1"
application: {name: Invoicing, version: 0.1.0}
```

See [Metadata contract v0.1](METADATA-V0.md) for the strict parsing,
diagnostic, path-confinement, and currently executable semantic rules.

## Application organization

A repository containing both TIDE and applications is expected to resemble:

```text
src/tide/                  TIDE runtime and compiler
applications/
    invoicing/             one application root
        tide.yaml
        models/
            crm/
                customer.yaml
            sales/
                invoice.yaml
                invoice_line.yaml
        views/
        presentation/
            defaults.yaml
            formats.yaml
            presets.yaml
        actions.py
        reports/
        security/
        migrations/
        tests/
```

Every direct child of `applications/` is independent and contains its own
`tide.yaml`. Paths in that manifest are confined to that application root. The
runtime may be installed separately; the `applications/` convention does not
couple application source into the framework package.

Portable model files do not contain production credentials or a fixed database
URL. Deployment-specific database settings, secrets, logging, and environment
choices belong in environment variables or deployment configuration.

## Application navigation

`presentation/defaults.yaml` may define the portable application map as
ordered groups of browse views:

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

The compiler resolves this into immutable `NavigationGroup` and
`NavigationItem` values inside `ApplicationModel`. An item label may override
the entity label; otherwise it is derived from that entity. Renderers consume
the normalized values, intersect them with authenticated list capabilities,
and remove empty groups. Textual and Web therefore share the same
portable navigation without treating menu visibility as authorization.

## Database ownership modes

The application manifest states who owns the physical schema. TIDE-managed
applications use the default mode:

```yaml
database: {mode: managed}
```

An application that maps a database created and evolved by another system must
opt into legacy mode:

```yaml
database: {mode: legacy}
```

Legacy mode is a no-DDL boundary. TIDE may inspect the connected database and
read or write mapped records, but it must never create, alter, drop, or migrate
database objects. Startup fails with compatibility diagnostics when required
objects do not match the compiled model.

Physical names are explicit in legacy mode:

```yaml
entity: legacy.Customer
storage: {schema: erp, table: CUSTOMER_MASTER}

fields:
  id:   {type: integer, primary_key: true, column: CUSTOMER_NO}
  name: {type: string, length: 120, column: DISPLAY_NAME}
```

References continue to use `storage` for their physical foreign-key column,
while scalar fields use `column`. Collections and virtual computed fields have
no physical column. See [Legacy databases](LEGACY-DATABASES.md) for the adapter
contract and current limitations.

## Compact field syntax

YAML flow mappings keep simple fields readable while complex definitions remain
expanded:

```yaml
entity: crm.Person
label: People
display: "{first_name} {last_name}"

expose:
  tui: true
  rest: {operations: [list, get, create, update, delete]}
  mcp:
    resources: [schema, record, audit]
    tools: [search, create, update, delete]

fields:
  id:         {type: integer, primary_key: true}
  first_name: {type: string, length: 80, required: true}
  last_name:  {type: string, length: 80, required: true}
  birth_date: {type: date}
  email:      {type: string, length: 254,
               edit_mask: {regex: '[^\s@]+@[^\s@]+\.[^\s@]+'}}
  active:     {type: boolean, default: true}
```

Mutation exposure grants no authority by itself. Every exposed operation also
needs its entity permission, such as `permissions.delete`, and deletion follows
each incoming reference's explicit `on_delete` behavior.

Record-history access is separately fail-closed. An entity may declare
`permissions.audit`; only principals with that permission can use renderer or
REST history surfaces. The permission does not imply ordinary record mutation,
and ordinary read/update permissions do not imply audit access.

Each field also accepts `audit: none | changes | values`. The default
`changes` records only that the field changed. `values` opts a scalar/reference
field into bounded before/after capture, while `none` omits it. Collection or
oversized values fall back to field-only capture. Any field (or computed
dependency) with a read policy is redacted before storage, and history services
recheck the current reader's field permissions before returning stored values.

The field identifier is stable application vocabulary. Labels, help text,
formats, editor hints, and localization are separate facets of the field.
Runtime MCP exposure is deny-by-default. Schema v0.1 accepts the `schema`,
`record`, and `audit` resources plus the `search`, `create`, `update`, and
`delete` tools. Each capability must be named explicitly; `mcp: true` remains
a compatibility shorthand for read-only schema/record/search access. Domain
actions additionally require `actions.<name>.expose.mcp: true`. Exposure creates
protocol vocabulary but grants no permission, and every call is reauthorized
through the same application services as REST and local clients.

## Model facets

A field may contribute to several projections without mixing their concerns:

- storage: type, length, precision, nullability, indexes, and uniqueness;
- semantics: label, help, display format, and reference meaning;
- validation: local constraints and edit-mask contracts;
- presentation: preferred editor, width, alignment, input feedback, and view
  defaults;
- API: read/write representation and exposure policy;
- security: read and write permission requirements;
- auditing: omit, field-name-only change capture, or safe value capture;
- reporting: formatting and aggregation behavior.

The compiler combines these facets into one `FieldModel`. Adapters use the
facet appropriate to their job rather than inferring behavior independently.

## Relationships

Relationships may cross files and modules using qualified names. A reference
can declare both its storage column and inverse collection:

```yaml
# models/sales/invoice.yaml
entity: sales.Invoice

fields:
  id:           {type: integer, primary_key: true}
  number:       {type: string, length: 30, required: true, unique: true}
  invoice_date: {type: date, required: true}

  customer:
    type: reference
    target: crm.Customer
    storage: customer_id
    inverse: invoices
    required: true
    on_delete: restrict
    lookup_view: crm.Customer.lookup

  lines:
    type: collection
    target: sales.InvoiceLine
    inverse: invoice
    order_by: line_number
    cascade: [create, update]
    orphan_delete: true
```

`orphan_delete` also decides whether items may be removed at all. A collection
that declares it deletes the rows a commit leaves out; one that does not
rejects the removal, because the detached row would keep its foreign key and
reappear on the next read. Leaving the collection out of a payload entirely
still means "do not touch it".

The child declares the other side:

```yaml
# models/sales/invoice_line.yaml
entity: sales.InvoiceLine

fields:
  id:          {type: integer, primary_key: true}
  line_number: {type: integer, required: true}

  invoice:
    type: reference
    target: sales.Invoice
    storage: invoice_id
    inverse: lines
    required: true
    on_delete: cascade
```

A line of an owned collection carries that reference on every surface:
`line.invoice` is its invoice's identity whenever a line is read. The invoice
assigns it -- a nested line in a request has no `invoice` field, and a line is
saved under the record it is saved with. A rule on the line reads the invoice
through it: a validation, a calculated field or a stored calculated field on
`sales.InvoiceLine` may say `invoice.currency`, and while the invoice is being
saved it reads the invoice as it stands in that save, unsaved changes included.

The compiler normalizes a reference into foreign-key storage, object
navigation, lookup behavior, integrity validation, and adapter metadata.

Initial relationship goals are:

- many-to-one references;
- one-to-many collections;
- one-to-one relationships;
- self-references;
- explicit association entities.

Direct many-to-many syntax is deferred. Business associations frequently gain
attributes such as dates, roles, quantities, ordering, or status, making an
explicit association entity safer.

All model files are loaded before references are resolved. This two-pass model
allows circular relationships without Python-style import cycles.

## Display and lookup behavior

An entity has a stable display expression used by default in references:

```yaml
entity: crm.Customer
display: "{code} - {name}"
search_fields: [code, name, email]
```

A particular reference may override its lookup view or search policy. Lookup
queries remain subject to row and field permissions on the target entity.

References render as compact single-column selectors by default. A view may
request a searchable, multi-column lookup window for a particular reference:

```yaml
fields:
  product:
    editor: lookup
    lookup_view: catalog.Product.lookup
    allow_create: true
    create_view: catalog.Product.edit
```

The `lookup_view` may instead live on the reference field when every view uses
the same lookup. Lookup views declare ordinary secured columns and search
fields:

```yaml
view: catalog.Product.lookup
entity: catalog.Product
kind: lookup
columns: [code, name, unit_price]
search: [code, name]
```

`allow_create` is a presentation capability, not a permission grant. The
compiler requires `create_view` to resolve to a form for the referenced entity;
the runtime shows **New** only when the principal also has entity create access.
Nested creation commits the referenced record independently, then returns it to
the parent draft as an ordinary choice, which sets off the parent's change
rules like any other.

A reference may declare which target rows are eligible to be chosen:

```yaml
product:
  type: reference
  target: catalog.Product
  lookup_view: catalog.Product.lookup
  lookup_filter: active == true
```

`lookup_filter` is one boolean expression over the **target** entity's fields
— the ordinary expression language, validated at compile time against the
target. It cannot see the caller; it can see the record being edited, through
`$this` (below). It is enforced in two places from the one declaration. Every picker narrows by it: the terminal's select and lookup
editors, the browser's lookup dialog, and remote mode, all of which name the
reference edge on their queries and let the server resolve the rule from its
own model. And the commit refuses a **newly chosen** row the criterion
excludes, whichever surface or API call chose it, with an ordinary
field-scoped validation error.

What the filter never does is re-litigate history. A stored reference that
arrives unchanged in an edit is not re-checked — an invoice whose line names
a since-retired product stays readable and editable, and the stored value
still renders through the ordinary reference display. This is the same
stance TIDE takes toward rows it did not write. It is also the difference
from a row policy: a row policy hides rows from a principal everywhere,
while a lookup filter only narrows what may be *newly chosen* for one field,
leaving the target's own browse untouched.

A filter may read the record being edited — XAF's `'@This.Customer'` — so
what is offered depends on what has been chosen so far:

```yaml
address:
  type: reference
  target: crm.Address
  lookup_view: crm.Address.lookup
  lookup_filter: customer == $this.customer
```

`$this.<field>` reads one stored value of the record: a scalar, or a
reference followed as far as the path goes (`$this.course.course_type`). A
collection or a calculated field is refused (`TIDE306`): a picker hands over
what the record holds. On a line, the owner reference names the record the
line belongs to *as edited*, unsaved changes included — a seat's hotel can
follow the course type its course is being given. A value not chosen yet
compares as null, as XAF's does: an invoice with no customer is offered the
addresses that name no customer.

The record is not on the server while it is being edited, so each picker
hands over the values the filter reads beside the edge, and the server walks
the rest of each path as the reader; a hop that reader may not read refuses
the list. The commit asks the same rule of a newly chosen row, as before, and
now also of a stored choice whose record changed under it: changing an
invoice's customer while its address belongs to another customer refuses the
save, on the address, naming what changed — `address no longer fits its
lookup filter now that customer changed`. A choice that already did not fit
and whose record did not change is left alone. TIDE does not clear a stale
choice itself; that is a lifecycle hook's to do.

A filter may also fold one of the **target's** own collections with a
condition, which is how a many-to-many through a link table reads — XAF's
`[HotelsApplicable][...]`:

```yaml
hotel:
  type: reference
  target: tp.Hotel
  lookup_filter: active == true and any(links, course_type == $this.course_type)
```

`any(collection, condition)` is true when one of the collection's rows meets
the condition, which reads those rows' own fields, `$this` and constants. It
is a lookup filter's only, and the database answers it as `EXISTS`.

Workflow invariants remain developer-owned entity metadata. For example:

```yaml
invoice_date:
  type: date
  immutable_when: "status != 'draft'"

status:
  type: choice
  readonly: true
  write: action_only
```

The compiler validates these expressions and every adapter consumes the same
normalized model. `RecordsService` enforces the rule again on commit, so a TUI,
later renderer, REST endpoint, or MCP tool cannot bypass a disabled editor.

A field of an owned row -- an invoice line -- may declare `immutable_when` too,
and it holds that field **on that line only**:

```yaml
unit_price:
  type: decimal
  immutable_when: "product.code == 'LIC'"
```

Each stored line is judged as stored, its owner as stored and the rows its lock
walks to read as for any lock; the commit refuses a change to a locked field of
that line, REST names a line's locked fields beside it as `_tide.locked_fields`,
and the browser's and the terminal's line editors close the field on that row
while the other rows stay open. A line not saved yet has nothing stored to keep
and is not held to its fields' locks: what closes a collection to new lines,
as a posted invoice's are, is the owner's own lock on the collection.

Copying values from a chosen record is a [change rule](#change-rules), not
something a picker does: it runs whichever door the save comes through.

```yaml
on_change:
  - when: [product]
    set:
      description: product.name
      unit_price: product.unit_price
```

The copies are the line's own: an invoice line price does not change when the
Product price changes later. (`on_select: {assign: ...}` said this for the
picker alone, and is refused now.)

## Defaults

A field may say what a new record starts with. A constant is written bare;
a value worked out when the record is made -- XAF's `AfterConstruction` --
is an expression:

```yaml
kind:       {type: string, default: memo}
written_at: {type: datetime, default: {expression: "now()"}}
author:     {type: string, default: {expression: "$principal"}}
due:        {type: date, default: {expression: "add_days(today(), 7)"}}
```

A default is worked out before there is a record, so it reads no field
(`TIDE306`). It has the scalar functions, `today()`, the caller as
`$principal` -- the identifier a row policy compares with -- and `now()`,
which nothing but a default may read (`TIDE302`): a stored value or a rule
that read the moment would answer differently each time it was asked about
the same record. Its type is the field's (`TIDE307`), and a state field
starts in one of its states, so its default is a constant (`TIDE272`).

The server works it out, for the caller, when a record is made. A form asks
`POST /_tide/new-record` as it opens, and again for each line it adds --
through the line's owner, whose grant to be created or changed decides,
because the owner's save is what adds a line. A REST or MCP caller gets the
defaults of whatever it leaves out, on the record and on a new line alike; a
key that is there, `null` included, is the caller's own answer. What anyone
types wins: a default is where a record starts, not a rule over it -- a value
kept in step with others is a [computed field](#computed-fields).

`default_factory: today` was the earlier spelling of one of these; it is
`default: {expression: "today()"}` now, and the old key is refused.

## Change rules

An entity may say what changes when a field does -- XAF's `OnChanged`:

```yaml
on_change:
  - when: [participant]
    set: {customer: participant.company, rank: participant.rank}
  - when: [customer]
    set: {course_fee: customer.fee, voucher: null}
  - when: [course_fee, discount]
    set: {total: "round(course_fee - course_fee * discount / 100, 2)"}
  - when: [total]
    set: {discount: "iif(coalesce(course_fee, 0) == 0, 0, round(100 * (course_fee - total) / course_fee, 2))"}
```

The rules run in the save, whichever door it comes through -- a form, REST,
MCP, a mass update, an action -- whenever a field a rule names under `when`
differs from what is stored: for a record not stored yet, from what it
started with. Each `set` value is an expression over the record as it is
being saved, `$principal` included; a YAML constant is the expression it
spells, so `null` clears. A rule's result can set off the next rule, so a
participant sets the customer, the customer the fee and the fee the total.

A rule never overwrites a field the save already changed -- what the person
typed, or what an earlier rule set -- nor a value an earlier rule worked
from. That is what ends Discount and Total setting each other: a new
discount sets the total, and the total's rule leaves the discount the person
typed; a new fee sets the total from the discount, and the total's rule does
not rework that discount from a rounded total. Decimals are not rounded for
you: a result has to fit its field's scale, as a stored calculated field's
does, which is what the `round` above is for.

A line's rules run in its owner's save, for each line whose `when` fields
changed, reading its owner as it is being saved. A new line is being
attached to its owner, which sets off a rule on its owner reference --
`when: [course]` numbers a new line from `count(course.subjects)`.

A rule reads the rows it walks to as a stored calculated field does: they
are the model's, not the reader's. What it writes is written as the person
saving: a field they may not change, or one a lock holds, refuses the save
and says which. A rule that cannot be worked out -- a division by zero --
refuses it too, naming the field. A field a rule may fill can be left out of
a REST or MCP input even when it is required; the save asks whether it is
there after the rules have run.

The browser's and the terminal's forms ask as the person edits
(`POST /_tide/on-change`): a choice the moment it is made, a typed value when
the person leaves it. The server runs the rules over the record as the form
holds it -- laid over the stored record, or over what a new one starts with
-- stores nothing, and answers the fields they set. There, the field just
changed is the only one taken as the person's, as XAF's `OnChanged` answers
at the moment: a voucher typed before the customer changed is cleared on the
spot, and the save then finds it cleared. A new line's rules on its owner
reference run at the save, not as the line is added.

A rule is set off by a field the save stores, never a calculated field or a
collection, and sets a field a person could change -- not one that sets it
off (`TIDE311`); each expression has its field's type (`TIDE307`).

## Save hook

What no declaration says is ordinary Python: an entity may name one function
that every save of it calls -- XAF's `OnSaving`:

```yaml
on_save: actions.number_invoice_lines
```

The application's `runtime.py` registers it, as it registers an action's
handler, and the server refuses to start while a declared hook is not
registered:

```python
records.register_save_hook(
    "actions.number_invoice_lines",
    lambda event: invoicing_actions.number_invoice_lines(event.record),
)
```

The function is handed a `SaveEvent`. `event.record` is the record as the
save holds it -- typed, its change rules run, its own lines in it -- and the
hook changes it in place: invoicing numbers a draft's lines 1, 2, 3, so a
removed line leaves no gap. `event.stored` is the record as stored, its lines
included, and `None` for a record not stored yet (`event.is_new`);
`event.context` says who is saving and through which channel; and
`event.read(entity, identity)` answers another record's own fields as stored,
nothing withheld, as a rule reads what it walks to -- `None` when there is no
such record.

The hook may change its record and its own lines, and nothing else: nothing
it is handed writes. Its lines are the ones the person saving may see: a line
a row policy hides from them is neither handed to the hook nor touched. It runs whichever door the save comes through -- a form,
REST, MCP, a mass update, an action -- after the change rules and before
anything is asked of the result, so what it writes is typed, checked and
validated as the rest of the save is, a line it adds starts with what any new
line does, and a required field may be left for it to fill. The rules do not
run again over what it changed: it has the last word, and sets what follows
from its own changes. It writes as an action does -- a field only the
application writes (`write: action_only`) included -- but never past the
person's own grants, a lock, a system-owned field or the key; a write it may
not make refuses the save and says which. An exception it raises fails the
save and nothing is stored; a rule that refuses a save belongs in
`validations:` -- in Python too, as a validation's `handler:` -- where every
form can say why. Asking while editing
(`POST /_tide/on-change`) never runs it.

A line is saved inside its owner's save, so a line entity declares no hook of
its own (`TIDE312`): the owner's hook is handed its lines. The name is a
qualified function in the project, checked as an action's `execute:` is
(`TIDE220`, `TIDE223`-`TIDE225`).

## Computed fields

Computed fields are part of the domain model and use the shared expression
system:

```yaml
total:
  type: decimal
  format: money
  readonly: true
  computed:
    expression: "quantity * unit_price"
    materialization: virtual
```

A virtual computed field whose expression is one value from one row -- the
example above, or `course.course_type.name`, a value that lives on a related
record -- is also a column a browse sorts and filters by. One that reads a
collection is a value on the record only.

See [Expressions and validation](EXPRESSIONS-AND-VALIDATION.md) for computed
field modes, aggregates, filtering, and security inheritance.

## State transitions

An action that moves a record between states of a `choice` field declares that
move once, and the compiler derives the guards that follow from it:

```yaml
status:
  type: choice
  choices: [draft, posted, cancelled]
  default: draft
  readonly: true
  write: action_only

actions:
  post:
    label: Post
    permission: sales.invoice.post
    execute: actions.post_invoice
    enabled_when: "count(lines) > 0"
    transition:
      field: status
      from: draft
      to: posted
      locks_record: true
      stamp: {posted_at: now, posted_by: principal}
```

`from` accepts one state or a list of them. The compiler then:

- **derives the action's state guard.** `enabled_when` holds only the business
  half of the condition; the state half comes from `from`, and the resolved
  action carries `status == 'draft' and (count(lines) > 0)`. Writing the state
  half by hand is refused rather than checked for agreement, because two places
  that must agree is the problem being removed.
- **derives `immutable_when`** for every ordinarily writable field when some
  transition sets `locks_record: true`. Fields the workflow already owns —
  `action_only`, `system`, computed, read-only, and the primary key — are left
  alone. Omit `locks_record` and nothing is frozen.
- **checks the stamp targets** without writing them. The handler still records
  the change; the compiler verifies each named field exists, is
  `write: action_only`, and can hold `now` (a `datetime`) or `principal` (a
  `string`).
- **refuses a state nothing can reach.** Every declared choice must be the
  field's `default` or the `to` of some transition. `sales.Invoice` declared
  `cancelled` with no action producing it while the demo data seeded a record
  already in it — a row that could be neither posted nor edited, because
  neither was a draft.

The state field must be `write: action_only`, or an ordinary update could move
the record without running the action, and must declare a `default`, which is
the state a new record starts in.

An action may not be named `cancel` or `save`, whatever it does: those are the
form action bar's built-ins, so a domain action of that name never reaches a
form. Invoicing's is `void`, which is why the action and the `cancelled` state
it produces read differently.

This is deliberately a transition table on one field, not the general-purpose
workflow language the [decision log](DECISIONS.md) defers. There are no
parallel branches, no timers, no cross-entity effects; anything beyond a guard,
a lock and a stamp belongs in the action's Python handler.

## Action parameters

An action can declare the typed input it needs at the moment of execution,
with the same declaration reports use — the scalar `type`
(`string`/`integer`/`decimal`/`boolean`/`date`/`datetime`), `required`,
`default`:

```yaml
actions:
  void:
    label: Void
    permission: sales.invoice.void
    execute: actions.void_invoice
    parameters:
      reason: {type: string, required: true}
```

One block lands on all four surfaces: the REST invoke body becomes the
parameters object itself, the generated MCP tool grows a typed `parameters`
argument, and the Web and terminal renderers open a dialog. The dialog rule
is the `required` flag: an action with a required parameter asks before it
runs, while an action whose parameters are all optional stays one click and
keeps those parameters as a programmatic door — invoicing's `post` declares
an optional `occurred_at` so a migration can post as-of through the real
pipeline, and Post remains a single keystroke.

The `ActionService` owns the payload for every door. Values arrive as typed
values or their string forms (dialogs collect strings), defaults fill,
unknown names and missing required values are refused together under the
`action_parameter` rule, and an action declaring no parameters accepts only
an empty payload. Coercion happens before the idempotency fingerprint, so
the string form and the typed form of one request replay as one request.
The handler receives the typed mapping as its third argument; parameter
names must be plain identifiers (TIDE292), and `enabled_when` never sees
them — it guards the button, which exists before the input does.

## Actions over a selection

An action may also be offered over a selection of rows — XAF's
`RequireMultipleObjects`:

```yaml
actions:
  post:
    label: Post
    execute: actions.post_invoice
    selection: multiple
  void:
    label: Void
    execute: actions.void_invoice
    confirm: Voiding cancels the invoice for good.
```

`selection: multiple` runs the same action once per selected row — the same
handler, the same `enabled_when`, locks, validations and audit, each row its
own commit — and answers row by row, as a mass update does. A row the action
does not apply to is refused by name and the others run; a refusal is never
silent. Its parameters are asked once for the whole set. It stays on the
record as well. The Web browse offers it beside **Change…** once rows are
checked, the terminal beside **Mass update** once rows are marked (Space);
both name every refused row afterwards and offer **Run anyway** to the rows
only warnings refused. The default is `single`.

`confirm:` is the question a form asks before it runs the action — on the
record and over a selection alike. With a required parameter it is asked in
the same dialog; without one the dialog asks only the question. REST and
MCP callers are their own confirmation.

## An action that writes other records

A handler changes its own record in place. One that also has to write
others -- XAF's `ObjectSpace.CreateObject` inside an action -- takes a fourth
argument, `records`:

```python
actions.register(
    "actions.draft_invoice",
    lambda record, context, payload, records: records.create(
        "sales.Invoice", {"customer": record["id"]}
    ),
)
```

`records.create(entity, values)` and `records.update(entity, identity,
changes)` are each the person's own save: their permissions on that entity,
its locks and read-only fields, its defaults, generated values, validations
and audit, exactly as if they had made the record by hand. A warning the
person acknowledged for the action is acknowledged here too, by rule id, and
the info notices the writes raise ride the action's outcome.
`records.get(entity, identity)` reads another record as the person may.

The row's own commit and every write its handler made share one unit of
work: they land together or not at all. A refused write, a handler that
raises after writing, or a stale record of its own rolls the whole row
back -- records and trail alike. Over a selection that is per row: a row
that fails takes its own writes with it and costs its siblings nothing.

The writer does not touch the action's own record (the handler changes that
in place; a second save of it would race the action's), and it does not
attach files. A three-argument handler keeps the path it always had, with no
unit of work around it.

An entity may declare `appearance:` rules — what a record means on sight,
before anyone opens it:

```yaml
appearance:
  - name: cancelled
    when: "status == 'cancelled'"
    emphasis: muted
  - name: nothing_to_post
    when: "status == 'draft' and total == 0"
    emphasis: warning
    fields: [total]
```

`when` is a boolean expression over the entity's own fields, checked by the
same compiler pass as an action's guards, so a rule keyed on a string is
refused rather than firing for every record that has one. `fields` names what
the rule speaks for; naming none means the record as a whole, which is the
grid row and the record card. Rules are ordered and the first match owns a
target, so precedence is read off the page rather than assigned as a number —
declaring two rules under one name is `TIDE280`.

`emphasis` is one of `info`, `success`, `warning`, `danger` and `muted`. It is
a name and never a colour: the framework renders it in a light theme, a dark
one and a terminal, and no hex value an author could write works in all three.
The author says what a record means; each renderer says what that looks like.

A rule may also carry `enabled: false` or `visible: false`:

```yaml
appearance:
  - name: priced_currency
    when: "total > 0"
    fields: [currency]
    enabled: false
  - name: unposted_stamps
    when: "status == 'draft'"
    fields: [posted_at, posted_by]
    visible: false
```

`enabled: false` locks what the rule speaks for — a field, or every ordinarily
writable field when the rule names none, the way a transition's `locks_record`
does. It is **enforced where `immutable_when` is enforced**: the service
refuses the write, so REST and MCP honour it and not just the browser, and the
locked fields leave `writable_fields` so no renderer offers the edit in the
first place. There is deliberately no second list on the wire saying the same
thing.

`visible: false` hides a field from a screen. It is presentation only and
**not a permission**: the value is still in the record the API returns, and a
principal who must not read it is stopped by a field permission instead. It
requires `fields:` — hiding a whole record is narrowing which records appear,
which is a named filter or a row policy, both of which paging and counts
already account for (`TIDE282`).

Both effects are subtractive. A rule may not *grant* either (`TIDE281`),
because granting would have to overrule the workflow lock or the permission
that withheld the thing.

Rules are evaluated server-side, per record, and travel as
`_tide.appearance` — absent when nothing matched, so an application that
declares no rules pays nothing. A condition that cannot be evaluated paints
and hides nothing, but an `enabled: false` rule still locks, exactly as
`immutable_when` does: withholding an edit is caution, while painting a record
a colour that means something it is not is a lie about the data.

## Documents

A record keeps a document in a field, so the schema says what each document
*is* rather than gathering them into a bucket beside the record:

```yaml
  signed_document:
    type: file
    label: Signed document
    help: The countersigned confirmation, attachable after posting.
    max_size: 10mb
    accept: [pdf, png, jpg]
    audit: values
```

An entity may declare as many as it has roles for — a purchase carrying a
`quotation`, a `supplier_invoice` and a `warranty` is three declared fields
with their own labels, layout placement, field security and audit. Where the
documents are genuinely unbounded rather than named, that is a collection of
child rows each holding a file, composed from the same primitive.

The field stores the attachment's key. The bytes live outside every database
on a filesystem the deployment names, and the metadata — filename, type,
size, digest, who uploaded it and when — is a framework table. Neither is the
application's to spell.

`max_size` is required and bounded by the framework's own ceiling of 100mb:
an author states a bound, inside a bound. `accept` narrows what a picker
offers and what an upload will take, as lowercase extensions. Everything that
decides about a *value* is refused, because the field does not hold one —
`unique`, `default`, `edit_mask`, `computed` and their relatives are
`TIDE289`. A file field is also not something a query may ask about: sorting,
filtering and summarizing all ask about the stored key rather than the
document, so none of them offer it.

Documents TIDE keeps are a managed-database feature. A legacy schema is not
TIDE's to add a column or a table to, so such a file field there is refused
at compile time (`TIDE290`) rather than at the first upload. A legacy
application's documents are declared the other way, below.

### Files another store keeps

An application that already has documents usually arrives with them: the row
says which object it is in columns of its own, and the bytes are in a store
reached over HTTP. That is a **remote** file field:

```yaml
  file_name: {type: string, length: 100, column: FileName}
  file_type: {type: string, length: 30, column: FileType}
  file_size: {type: integer, column: FileSize}
  download_name:
    type: string
    computed:
      expression: "concat(participant.full_name, ' - ', type.name, file_type)"

  scan:
    type: file
    label: Scanned document
    remote:
      key: [file_name, file_type]
      size: file_size
      filename: download_name
```

`key` names the fields that hold the object's key, joined in the order
written; they are ordinary stored text fields of the same entity. The file
field itself has **no column**: its value is that key, and a row where any
part of it is empty has no file -- which is how such an application says a
document was removed. `size` and `filename` are optional and say where the
row keeps what a person is shown. Without `size` the size is unknown; without
`filename` the file is called by its key. `filename` may be a calculated
field, so the name a download carries is composed in one place, in the model.

To every surface it is the same thing a kept document is: the record
describes it as a name, a size and a kind, the name is the door, and the
download is the record's own `…/{id}/_files/{field}` address -- so reading
the file is reading the record, under the record's permissions and row
policies and the field's own. Reading it is also reading its key: a
principal who may not read a `key` field may not read the file. A name or a
size they may not read is simply left out.

**Nothing is uploaded through a remote file field yet.** It is read-only, so
`max_size`, `accept`, `required`, `column` and `immutable_when` are refused
on one (`TIDE299`) rather than left looking like working limits; `TIDE298`
refuses a `key`, `size` or `filename` that names a field which cannot hold
it. A remote file field is allowed in a legacy database, and in a managed
one beside kept documents. Where the store is, is deployment configuration:
see [OPERATIONS.md](OPERATIONS.md#files-another-store-keeps).

**A workflow lock freezes a file field only once it holds a file.** The
countersigned copy of a document arrives *after* the record it belongs to is
posted, which is the real order of events, so a locked record still accepts a
document it does not have yet and refuses to exchange or remove the one it
has. An author who wants a file field frozen outright writes `immutable_when`
and gets it verbatim.

## Times and durations

Two field types carry clock values:

| | `time` | `duration` |
|---|---|---|
| Means | a wall-clock time of day, no zone | a length of time |
| Over REST and MCP | `"09:00:00"` | `"PT1H30M"` (ISO 8601) |
| Also accepted on input | `"9:00"` in the terminal | `"1:30"`, `"01:30:00"`, a number of seconds |
| Shown as | `09:00` | `1:30` |
| Managed column | `TIME` | a `FLOAT` of seconds |

```yaml
fields:
  starts:    {type: time}
  remind_in: {type: duration}
```

Seconds are shown only when they are not zero, and a duration counts hours
without rolling into days (`26:00`). Both types sort and take range filters
(`gte`, `lte`) through the query contract; neither is summarizable, and
expressions can compare them only with their own kind.

A `time` held in a numeric column of seconds since midnight -- how
DevExpress XPO stores a time-of-day `TimeSpan` -- says so with
`stored_as: seconds`. A `duration` is seconds in every database, so it has
nothing to declare; `TIDE295` refuses `stored_as` on anything but a `time`.

```yaml
fields:
  starts:    {type: time, stored_as: seconds, column: StartTime}
  remind_in: {type: duration, column: RemindIn}
```

There is deliberately no `float` type: a model whose rule is exact decimals
end to end has no inexact number to offer.

## Soft delete

Some schemas never remove a row: they mark it. An entity says so once, naming
the column that carries the mark:

```yaml
entity: training.Course
soft_delete: {field: gc_record}
fields:
  gc_record: {type: integer, column: GCRecord, readonly: true, write: system}
```

The field's type decides what the mark means:

| marker type | live when | delete writes |
|---|---|---|
| `integer` | the value is null | a random positive integer |
| `boolean` | the value is null or false | `true` |

The integer value is random on purpose. It is what DevExpress XPO writes into
`GCRecord`, and XPO-built unique indexes include that column so a deleted row
cannot block a live one -- which means two deleted rows sharing a code must
not share a marker. `TIDE294` refuses a marker that does not exist, has
another type, or is not `readonly`: the mark is the framework's to write.

What the declaration does:

- **Deleted rows are gone on every path** -- browses, lookups, global search,
  collections, aggregates over collections, summaries, exports, reports, REST
  and MCP. The compiler derives a row policy from the declaration, so every
  reader of row policies already honors it. Asking for a deleted record by
  identity answers *not found*, never *forbidden*.
- **A reference to a deleted row still names it.** An old attendance must
  still say which participant it was, so reference displays resolve deleted
  targets (subject to the real read policies).
- **A deleted row cannot be newly chosen.** The commit refuses a reference
  that is changed to point at one, and never re-checks a stored reference
  that arrives unchanged -- the same rule as `lookup_filter`.
- **Uniqueness ignores deleted rows.** In a managed database the unique index
  TIDE creates for such an entity covers live rows only.
- **Delete writes the mark** instead of removing the row, and increments the
  concurrency token as a save would. The declared `on_delete` contract still
  governs: a live referencer restricts, cascades or is nulled as declared,
  while a referencer that is itself already deleted does none of those. A
  cascade reaching a child entity with no marker removes that child
  physically -- the declaration is per entity. The audit trail records a
  delete.

There is no restore, no purge and no "show deleted" view. `datetime` markers
(`deleted_at`) are not accepted yet.

## Schema evolution

Alembic executes migrations but does not decide model semantics. TIDE must
distinguish additions, renames, type changes, relationship changes, and
deletions explicitly.

The intended workflow is:

```text
tide model validate
tide db diff
tide db revision --name add-invoice-status \
  --proposal-fingerprint ... --database-fingerprint ... \
  --backup-evidence ...
tide db migrate
```

Migration proposals are reviewable. A renamed field must not be guessed as
"drop old column, create new column." Managed entities and persisted fields can
declare globally unique dotted `migration_id` values and bind an old physical
name with `renamed_from`. Table rename sources use
`{schema: optional_schema, table: old_name}`; field rename sources are old
column names. Rename intent is rejected in legacy mode.

The current `tide db diff` command implements the first read-only step. It
reflects the database, emits deterministic safety-classified changes and a
fingerprint, includes managed framework-state tables, recognizes only explicit
rename declarations, and performs neither rename inference nor DDL. An exact
fingerprinted proposal can now produce a non-overwriting, approval-bound
Alembic review revision and manifest. TIDE still provides no migration apply
path. See [Schema migrations](MIGRATIONS.md).

Schema evolution commands apply only to `database.mode: managed`. In legacy
mode, `tide db diff` becomes a read-only compatibility report and revision or
migration commands must refuse to run.

## Format independence

The compiler pipeline is:

```text
YAML/JSON -> parsed data -> typed source model -> merge and resolution
          -> normalized immutable ApplicationModel
```

JSON is the natural MCP/OpenAPI interchange representation even when developers
author YAML. A formatter may later provide:

```text
tide model format
tide model export --format json
```
