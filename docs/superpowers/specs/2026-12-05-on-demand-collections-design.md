# On-demand collections: a record holds what it owns, and points at the rest

Status: **approved 2026-12-05** -- Djordje took the recommendation on each
of **D1-D6** below (D6 was added after phase 1's batching landed). Built in
the three phases under "Order of the build".

## The gap

Every collection a principal may read is loaded on every read of its
entity, lists included: row by row, recursively to depth 3, with a cap of
1,000 items per collection -- and the cap fails the *whole* query, not
the one record.

What that costs on real data (Training Planner, read-only, measured
2026-12-05 through `RecordsService`):

| Read | Result |
|---|---|
| `Country` browse | **fails** -- `RelationshipExpansionLimit`, 12k participants hang off one country |
| 25-row `Course` page | 982 SQL statements |
| `CourseType` page | 223 statements |
| `Participant` page | 113 statements |

The reference application has the same shape. `crm.Customer.invoices` is a
plain association, so a customer *list* loads every invoice of every listed
customer and each invoice's lines, and the first customer past 1,000
invoices makes the customer list fail for everybody.

Training Planner declares 104 collections. 17 are `[Aggregated]` (detail
rows owned by their parent); 87 are associations (rows of another entity
that point back).

## The rule: owned and associated

XAF already draws the line, and TIDE already has the fact that draws it.

- A collection that declares `cascade` is **owned**. Its rows are part of
  the record: edited, validated, duplicated, audited and conflict-reviewed
  with it. An invoice's lines are owned.
- Every other collection is **associated**: rows of another entity whose
  `inverse` reference names this record. They are not part of the record.
  They are a list of the target entity, narrowed to this record.

No new YAML. **D1** -- `cascade` is the dividing line. The alternative is
an explicit `load: inline | on_demand`, which I reject as a second spelling
of the same fact (ruling 34). A consequence to accept with it: a read-only
legacy port declares no `cascade`, so Training Planner's 17 aggregated
collections read as lists until the write set adds `cascade` to them --
which is what read-only means anyway.

## Owned collections: loaded when needed, in batches

- **One record** (form, `get`, a record report, an action, a commit):
  loaded as today, because they are part of the value being shown or
  changed.
- **A list** (browse page, lookup, export, distinct values, summaries):
  loaded as today. **D6** -- list rows keep their owned collections. The
  first draft loaded them on a list only when a per-row rule read them, but
  list rows on REST and MCP carry `lines` today, so leaving them out is a
  wire break the half that was meant to change no contract cannot make --
  and once batched, an owned collection on a page costs one statement per
  nesting level and is bounded by its nature. Measured on Training Planner
  (read-only, the same proposal before and after batching): a 25-row
  `Course` page went from 229 statements to 20, `Participant` 114 to 14,
  `Country` 545 to 15, with identical contents.
- **Batched**: one statement per collection per page
  (`inverse IN (<page identities>)`), level by level for nested owned
  collections, instead of one statement per row. The 1,000-item cap stays:
  an owned collection is bounded by its nature, and a record that breaks
  the cap is still refused rather than truncated.

This half changes no contract. It is where the 982 statements go.

## Associated collections: a related list

- **Absent from the record's value** on every surface: REST, the API client,
  MCP, the TUI. **D4** -- absent, not an empty list: an empty list would
  claim "no rows", and a client that trusted it would be wrong. This is a
  wire break for any client reading `customer.invoices` today, and goes in
  the changelog as one.
- **Read through the target entity's own query**, narrowed by a new edge on
  `QuerySpec` / `TideQueryInput`:
  `related: {entity, field, identity}` -- "the rows `entity.field` holds for
  the record `identity`". It is a sibling of `lookup_source` and follows the
  same rule (learning 45): the edge travels, the server's model turns it
  into criteria, no expression is ever on the wire.
- **Security is the owner's and the target's together.** The server first
  reads the owner record as this principal (its row policies apply; an
  unreadable owner refuses as a direct read does -- `404` when there is
  none, `403` when a row policy hides it), then requires the
  collection field to be readable and the target entity listable, and only
  then adds `inverse == <owner>` beside the target's own row policies.
  Asking for one owner's rows is reading that owner.
- **Everything a browse query does comes with it**: sort, column filters,
  paging with cursors (pinned to the edge -- a cursor issued for one owner
  is refused for another), distinct values, summaries.
- **Manifest**: a form's collection section gains `source: related`, the
  target's query path and its browse columns. Owned sections are unchanged.
- **Web**: an associated tab is a read-only grid of the target -- sort,
  page, column filters -- and a row opens the target record **in a new tab**
  (the modality rule: editing goes to a new tab). **D5** -- v1 leaves out
  saved views, search and export inside the tab.
- **TUI**: the collection pane reads one page and fetches the next on
  PageDown.
- **MCP**: no edge. The field's schema says "rows of `X` whose `inverse` is
  this record", and the existing query tool can already filter `X` by that
  reference.
- **Record reports**: a detail section over an associated collection reads
  it through the same narrowed query, up to the report's own row limit, and
  is refused beyond it, as now.

A side effect worth having: associated collections no longer recurse, so the
cycles and self-references that eager loading had to decline stop being a
problem for them.

## Rules that read an associated collection

The rows are no longer in hand, so whoever asks has to be answered by the
database, or not at all.

- **Query criteria** -- named filters, lookup filters, the SQL half of row
  policies -- already translate collection predicates to correlated
  subqueries. Unchanged. Training Planner's `Certificates[].Count() = 0`
  filters are this case.
- **Calculated fields** -- `count(participants)`, `sum(...)`, `any(...)`,
  `all(...)` over an associated collection become **database-answered**: SQL
  computes them per row as a correlated subquery, exactly as last slice's
  queryable calculated fields do, so they also sort and filter. The
  in-memory repository works them out from its own rows. Training Planner's
  one aggregate alias, `[Signatures].Count()`, is this case.
- **Validation rules, appearance, `enabled_when`, `immutable_when`** reading
  an associated collection directly are **refused at compile time** (a new
  `TIDE` code), with the message "declare a calculated field and read that".
  **D3** -- the alternative is to load the collection silently for those
  rules, which brings the 12k-row problem back through a side door.
- **The Python recheck of a row policy** that reads an associated collection
  (on update, delete, an action): **D2** -- (a) ask the repository whether
  this one row still satisfies the policy (one statement, the database
  answers the collection part), or (b) refuse such policies at compile time.
  I recommend (a): such policies are legitimate ("a customer with an open
  invoice may not be archived"), and (b) would make them inexpressible.

## What changes for existing applications

- **invoicing**: `Customer.invoices` becomes a related list. The customer
  form's Invoices tab pages through invoices; the customer browse stops
  loading invoices and their lines. The invoice form is unchanged (`lines`
  is owned).
- **contacts**: regenerated, never edited; whatever it declares follows the
  rule.
- **Training Planner pilot**: the `Country` browse works. I will measure the
  `Course`, `CourseType` and `Participant` pages again, read-only, and
  report statements before and after rather than promise a number.

## Order of the build

1. **Owned: loaded in batches.** No contract change; the statement counts
   fall here. Built (`f1d1678`).
2. **Associated as related lists.** The wire change, the edge, the manifest
   and all four surfaces. Built (`0653480`..`cf6c71b`).
3. **Database-answered aggregates and the refusals.** Calculated fields over
   associated collections, the new compile refusal, the row-policy recheck.
   Built (`3381e64`..`87bd9d0`); the interim loads are gone.

Each phase is a separate set of commits with its own gate.

## Deliberately out

- Creating, linking or unlinking associated rows from the parent's tab --
  that is the write set (many-to-many editing).
- Paging *inside* an owned collection -- owned collections are bounded.
- Row counts on tab labels -- a cheap follow-up once the edge exists.

## Tests

- SQL statements per page, counted by an engine event listener and pinned,
  for owned batching (and for "a list loads nothing nobody reads").
- The related edge: a missing owner is `404` and a hidden one `403`, as
  its direct read is; a withheld collection
  field is `403`, a target the principal may not list is `403`; paging and
  filters through the edge; a cursor from one owner refused for another;
  both adapters.
- The associated collection is absent on REST, MCP, the API client and the
  TUI.
- The compile refusal; a database-answered aggregate that sorts and
  filters; a row-policy recheck answered by the repository.
- Playwright: the customer form's Invoices tab pages; pixels read at 1280
  and 375.
- The Training Planner measurement, read-only, before and after.
