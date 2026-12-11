# Web UI

**Status: generic metadata-driven browse, secured detail/editing, lookup,
master-detail, conflict-review, domain-action, report, and browser-identity
slices are implemented.**

TIDE Web is a reusable React renderer for compiled TIDE applications. The
checked-in Invoicing application is the golden example, but the browser code
contains no Invoicing-specific entities, fields, routes, or layouts.

## Run the isolated demo

Install Node.js 20 or later, then run from the repository root:

```powershell
.\start.bat web-demo
```

The shortcut:

1. securely prompts for the first local `admin` password when needed;
2. installs the locked Web dependencies when needed;
3. starts the demo FastAPI application and Vite development server; and
4. opens the username/password sign-in screen.

Sign in as `admin` with the password you chose. The password and opaque session
cookie are never written to browser storage. Stop both processes with `Ctrl+C`.

To use the configured local SQL Server database instead:

```powershell
.\start.bat web
```

This uses the same `TIDE_DATABASE_URL` defined inside `start.bat` as the other
persistent modes. The browser never receives that URL or connects to the
database.

## Open any application while developing

`--auth development` serves the built renderer and asks for no credential to
enter it. Build the renderer once, then point a server at any application:

```bash
npm --prefix web run build
```

```bash
export TIDE_API_TOKEN=$(uv run python -c "import secrets; print(secrets.token_urlsafe(32))")
```

```bash
uv run --extra api --extra client tide serve applications/invoicing --demo --role sales_clerk --port 8000 --web-root web/dist
```

Open <http://127.0.0.1:8000/> and choose **Open without signing in**. The token
is still needed to *start* the server, because the REST API still wants it --
`curl`, Swagger and the typed client are unchanged -- but nothing has to be
typed into the browser. The session carries whatever `--principal` and `--role`
named, so this is also how to see a screen the way one role meets it.

Three things keep that off a network, and the first two refuse at startup: the
bind must be loopback, and the identity adapter must not be a production one.
The third is per request -- a `Host` header naming anything but this machine is
answered `403 non_loopback_host`, which is what closes DNS rebinding. Details in
[Operations](OPERATIONS.md). `--auth local` remains the mode for a real
username and password, and the only one to put in front of anybody else.

Remember the renderer is served from `web/dist`, so an edit under `web/src` is
invisible until it is rebuilt.

## What is implemented

- responsive application shell with grouped, capability-filtered navigation,
  which below the sidebar's breakpoint collapses into one workspace select. It
  names the application and the version the manifest reports, so a support
  conversation can start with which build is on the screen; from ten entries
  up the navigation gains a filter box, and a group whose every entry is
  filtered out leaves with them rather than heading an empty space.
  **375px is the supported floor and is checked**: the Web UI is the only TIDE
  surface a phone can run, since the terminal client cannot, so a layout that
  holds only at desk widths is a defect rather than a trade-off;
- the open view and the open record in the address bar as `?view=` and
  `?record=`, so a screen can be linked to, survives a refresh, and answers the
  back button; a named view is checked against the manifest rather than
  trusted, and leaving a view closes the record that belonged to it;
- a split bundle: the sign-in page loads 331 kB of JavaScript rather than 563,
  because the application shell and the record screen are fetched separately.
  The shell is fetched while the sign-in form is being read, so the split costs
  no visible wait; a Playwright check holds the entry chunk under a ceiling,
  since one static import would put it all back;
- light and dark themes;
- a browser tab named after the screen it shows — `Invoices · TIDE Invoicing`,
  or `Invoice — INV-2026-0002 · TIDE Invoicing` — most specific first, because
  a tab truncates from the right. The record's half is the same string its
  heading shows rather than a second derivation of it, and the shell puts its
  own name back when a session ends. An SVG icon carries the same mark as the
  sidebar;
- server-side search, named filters, sorting, and opaque-cursor loading;
- automatic incremental loading near the bottom of the visible grid;
- a funnel on every stored column that opens its distinct values as a
  checkbox list — served, bounded and policy-filtered by the server, with
  references shown by name, a `(Blank)` entry for empty cells, search
  within the list, and Apply/Cancel staging; checked values become an `in`
  condition beside the named filter and the search, the funnel stays lit
  while a column constrains the view, and checking everything releases it;
- a summary footer under the grid when the view declares `summaries:` —
  each answer sits under its column, follows the active search and filter,
  and describes the whole filtered set rather than the rows loaded so far;
- editing in the row where the view declares `settings: {edit: inline}` —
  double-click or Enter turns the writable scalar columns into editors
  scoped by a fresh read of the record, Enter saves through the same
  version-checked PATCH the form uses, Escape cancels, and leaving a dirty
  row saves it; the demo's Products browse works this way;
- mass update over a selection: where the manifest carries the
  `mass_update` door, the grid grows a checkbox gutter (Space toggles the
  focused row, the header box toggles every loaded row), the toolbar
  counts the selection beside **Change…**, and one dialog assigns one
  writable scalar field to every selected row — each row asserting the
  version it was seen at, each answering for itself in a per-row report
  (a posted invoice refuses through its lock while its neighbours are
  written), warning-only refusals earning an amber **Apply anyway** that
  resubmits exactly those rows with the rules acknowledged. Blanking a
  field is an explicit choice, never an untouched input. The selection
  survives sorting and further pages and clears when search or filters
  change what the rows mean;
- row virtualization, so loaded records do not all become DOM elements;
- exact decimal and metadata-defined date formatting;
- authorized reference display through generated REST resources;
- right-aligned numeric columns and protected-value presentation;
- drag reordering and manual column resizing;
- **Best Fit all**, per-column Best Fit, **Fill available**, and
  **Reset app layout**;
- personal column order and widths scoped by application, principal, and view;
- a column chooser on the toolbar: the manifest offers every readable,
  non-collection field (`available_columns`), and a person arranges which
  the grid shows, in what order, under what names -- renames included,
  for shortening a label that reads long in a header. The arrangement is
  stored on the server per principal and view (`/_tide/view-state/`),
  follows its owner across browsers, and is an overlay: the YAML
  `columns:` stays the only declaration and Reset to default returns to
  it. While an arrangement is active it is the order authority -- the
  drag-remembered client order stands aside until the arrangement is
  reset. Funnels and sorting follow the shown columns, because the
  capability lists widen to the whole offer; export deliberately keeps
  the view's declared columns, because the export is the view, not one
  person's arrangement of it;
- saved views: the named-filter dropdown gains the person's own named
  grid states -- a bookmark button saves the current one (Enter in the
  name box is the save), each entry restores its components wholesale so
  the controls relight exactly as saved (the named filter, the funnel
  checks, the sort, and a snapshot of the columns as arranged -- or the
  standing arrangement, when saved without one), and a delete beside
  each entry forgets it. Stored on the server per principal and view
  (`/_tide/saved-views/`), at most twenty per browse; search text is
  deliberately not part of a saved view;
- row selection plus one **Open** path through button, double-click, or Enter;
- a browse grid that is one tab stop rather than one per row: the selected row
  owns it, Up/Down move it, Home and End reach the ends of what is loaded, and
  moving it selects, so **Open** and the record pane follow the keyboard the
  same way they follow a click;
- stable in-place record detail without closing or repositioning the shell;
- renderer-neutral form rows, groups, tabs, and inline collections projected
  from the same compiled YAML layout used by Textual;
- inline collection wording and row numbering taken from the manifest —
  `record_label` names the rows and `sequence_field` names the field a new row
  is numbered by, so the widget carries no application's field names or
  vocabulary. The row controls sit above the rows they act on: below the table
  they lived under an editor card whose height changes with every row
  selected, so the control being reached for was somewhere new each time;
- clearly distinguished workflow-locked and writable fields, based on safe
  per-record state evaluated by the server. A writable field is an input; a
  locked one is the value as text. Neither is wrapped in a card: a field spends
  at most 24px above its control on a label and gap, which a Playwright check
  measures in both renderers rather than trusting, because jsdom computes no
  layout;
- code-owned controls for every editor one exists for. A closed set — a
  `choice` field, or one captioned by `values:` — is a vendored `Select` rather
  than a native one, so its popup wears the application's own surface instead
  of the operating system's. Two exceptions are deliberate and marked where
  they are: the boolean tick box, which `Input` is the wrong shape for, and the
  phone navigation switcher, where a native select opens the platform's own
  picker;
- the field label beside its control rather than above it, from 768px up, and
  stacked below that because a phone has no second column to give it. A label
  above doubles the vertical space a record needs, which is the same budget the
  field cards used to waste and the reason collections fell below the fold; the
  terminal renderer and the desktop applications this replaces both read down a
  single value column. One rule in `index.css` covers both renderers, and a
  Playwright journey asserts the label ends before the control begins at
  1440px and sits above it at 375px;
- Previous/Next navigation in the current secured browse order, including
  cursor-boundary loading and Page Up/Page Down shortcuts;
- capability-gated **New** and **Save** workflows for flat scalar Customer and
  Product forms;
- **Save and New** on the create screen, because entry arrives in runs: the
  record is written and the form comes back empty with the model's defaults
  in place and the cursor in the first field, while the grid behind it
  refreshes for whenever the run ends. Plain **Save** still closes to the
  grid, and an existing record is offered neither — it is one record;
- typed Boolean, choice, text, email, date, datetime, integer, and exact
  decimal controls, including metadata defaults, required state, length,
  regular-expression, numeric-mask, precision/scale, range, and choice hints;
- Enter traversal, date `+`/`-` shortcuts, changed-fields-only updates, and
  field-addressable client and server validation feedback;
- **Save anyway** for warning-severity rules: a refusal carrying only
  warnings renders as an amber question rather than a red failure, and
  confirming resubmits the same draft with those rule ids acknowledged —
  an action's button asks as "*Label* anyway" and retries under a fresh
  idempotency key. Info-severity notices from a successful write appear in
  a quiet strip and leave with the screen;
- modal dialogs — reference lookup, conflict review, and report preview — that
  take focus when they open, hold `Tab` and `Shift+Tab` within their own
  controls, and hand focus back to whatever opened them, so `aria-modal="true"`
  is enforced rather than only declared;
- optimistic update protection whenever the entity declares a concurrency
  token and its record response supplies an ETag;
- explicit Original/Current/Your draft review after a stale update, including
  Current/Mine overlap choices, safe draft-only rebase, current workflow-lock
  reevaluation, and a fresh ETag-backed form for review before saving again;
- metadata-ordered, capability-gated domain actions with server-evaluated
  per-record visibility and enabled state; an action declaring a required
  parameter turns its button into a popover question — the form offers
  every declared parameter, waits for the required ones, and runs with the
  collected strings, which the action service types and refuses in the same
  words every surface gets. An optional-only action stays one click;
- **conditional appearance**: an entity's `appearance:` rules are evaluated by
  the server per record and arrive as a verdict, so the browser never sees a
  rule. A marked row wears a left edge and a wash in the grid, the record it
  opens wears the same edge on its card, and a rule naming fields marks the
  value in the grid and the field's label on the record. An emphasis this
  bundle does not know is dropped rather than drawn wrong, since a server may
  be one version ahead. A rule that disables a field needs no renderer support
  at all — the field simply leaves `writable_fields`, which the record screen
  already reads — and a rule that hides one keeps it off the record screen
  entirely, which is presentation and not a permission: the value is in the
  payload, and withholding one is a field permission's job;
- save-then-action execution for changed drafts using the saved record's fresh
  ETag plus a unique idempotency key where the action requires one;
- **Duplicate** on the open record wherever create is offered: the server
  builds the draft (writable values, references and owned rows — never
  identity, workflow state, stamps, files or protected values) and the
  form reopens in create mode seeded with it, defaults intact for
  anything the draft does not carry;
- capability-filtered record and summary report discovery, including each
  summary's declared parameters;
- responsive report preview from the server-built immutable document, with a
  parameter form when the summary declares one; and
- controlled CSV, standalone HTML, and PDF downloads generated by FastAPI.

A column's filter popover speaks the mode its field type earns: dates a
From/To pair (either side open-ended), numbers Min/Max, text a
Values-or-Contains toggle, and the enumerable kinds their distinct-value
checklist — one active mode per column, Apply commits exactly one kind,
and emptying everything releases the column. Ranges and contains travel
as the same query operators named filters already use; a saved view
stores them as `conditions` beside its membership map and relights the
bounds on restore. `datetime` columns deliberately keep the checklist
until aware-range semantics are settled.

The web lands on **Home** — assembled, not declared. The saved views the
principal keeps are tiles under *My views*, each wearing its live numbers
(the browse's declared summaries, guaranteed a count, asked of the
ordinary query door under the saved components); the navigation becomes
*Workspaces* tiles with the unfiltered numbers; the capability-filtered
summary reports are shortcuts into the same preview the browse offers. A
saved-view tile opens its browse with the whole state relit. Home travels
as `_tide.home` in the `view` parameter beside administration, keeps the
clean URL as the default landing, and is where an unknown view in a
shared link now falls back. An older server without the catalogue route
simply shows no *My views* section.

The browse toolbar also carries **Export**, where the principal holds
`tide.records.export`: one format renders a button and more than one a menu,
and the control offers exactly what the manifest offered -- which already
filtered by capability and by whether the server has a writer for the format.

What it sends is the conditions on screen, not the rows the browser is
holding: the grid is virtualised and fetches as it scrolls, so what is loaded
is a page rather than the table. The server walks the whole filtered set and
answers with the file. A capped file is announced before the reader trusts it,
naming both the rows they got and the rows the query admits.

The YAML column order remains the shared application default, and an export
uses it rather than a reader's arrangement, so the file is reproducible from
the query alone. Ordinary browser reordering and resizing are personal
preferences and never edit application metadata. New and removed fields reconcile by stable field name. Best Fit
measures only the loaded server window, runs once for a new personal layout,
and does not repeatedly resize after every refresh.

### Searching everywhere

The header carries one search box over everything. It asks the server's
`POST /_tide/search`, which sweeps every searchable entity this identity may
read and answers bounded, grouped hits in model order; the panel renders each
group under its label and each hit as a door -- the same in-place follow a
reference link makes, with Close walking back to exactly where the person
was. A group whose entity has no view in the manifest is withheld entirely,
because a result that cannot be opened is not a result on this surface. A
truncated group says "first matches only": a search is a doorway, and whoever
needs more has already named the entity and belongs in its view.

### Documents

A file field renders where the form's layout puts it, like any other. Empty
and writable, it offers a picker. Filled, it is one line: **the filename is
the door** — clicking it fetches the file, the way a reference value is
itself the link to the record it names — with the size beside it and replace
and delete as icons trailing, the same chrome shape the reference well
carries. A field the model requires offers replace and not delete: a document
an application insists on can be exchanged for a better copy, never removed,
or the control would build a record its own validation refuses to save. A
locked or unwritable document keeps its link and loses the icons, including
on a record nobody may edit at all, where the read-only renderer draws it.

Choosing a file uploads it at once and puts what came back in the draft, so a
document that has only just been picked shows its name and size without a
round trip. **The record still has to be saved**: until then nothing refers
to the file, and cancelling the form leaves behind only bytes the server
reclaims on its own. Replacing is one save rather than a removal and an
upload, so a record never passes through a state where its document is
missing, and a save that fails leaves the file it had.

### Record history

Where an entity declares audit and the session's capabilities say this
principal may view it, the panel below an open record carries a **History**
tab after the record's collections -- and where a form declares its own tab
layout, the panel exists for history alone. It shows the server's bounded
newest-first trail for that record: creates, updates, deletes and action
runs, each with who, over which channel, and what changed.

The wire already decided what may be shown, and the tab renders that decision
rather than re-making it: a redacted change arrives without its values and is
shown as `[redacted]`, a field-only change is its name alone, and a changed
field speaks the form's declared label where one exists. Saving or running an
action from the open record marks the history stale, so a panel left open
asks again rather than showing the record's past without its present. The tab
is absent -- not merely empty -- where the session does not grant the
entity's audit permission.

### Related lists

A form section over an associated collection -- the customer's `invoices`,
which are not part of the customer -- is a list of another entity's records,
not an editor of rows the record holds. The manifest marks it `source:
related` and gives it a `query_path`, a `resource_path`, a page size and the
fields it may sort and filter by, all taken from the browse view the section
names. The renderer draws it with the same grid as a browse: it asks the
target's own query with the related edge -- the owner entity, the collection
and the open record's identity -- so the server checks the owner as a direct
read would and sorts, filters and pages the rows itself. The column funnels
send the same edge, so the values a funnel offers are the ones this list
holds. There is no search box, no named filter and no footer: v1 is sort,
page and column filters.

The rows are never read off the record and never part of its draft, so a save
cannot carry them. A row opens as the record it is, by the modality rule:
while the form is being edited it opens in a new tab, so the draft cannot be
lost to a side trip, and the list asks again when the person comes back to
the tab; while the form is only being read it opens in place, and **Close**
walks back. A create form has no related list, because there is no owner yet
to name, and a manifest withholds the section entirely where the principal
could not read the collection field or list its rows. The list remembers its
own column arrangement, apart from the target's browse, whose columns it
does not share.

### Identity administration

Where the server owns the identities (`--auth local`), a principal holding
`tide.users.administer` gets an **Identities** entry below the application's
navigation, and the workspace select on a phone gains the same destination. It
lists the accounts with their roles and sign-in state, creates one, replaces
the roles an account holds, enables or disables it, and replaces its password;
beside it the compiled roles are listed with what each grants, read-only.

It is framework chrome rather than an application view: the presentation
manifest carries the application's own destinations and this is not one of
them. It travels in the same `?view=` parameter under `_tide.administration`,
a name no compiled view can hold, and it is loaded as its own chunk when it is
opened rather than when the application is.

## Architecture and security

The renderer uses React and TypeScript with Vite, Tailwind CSS, shadcn/ui-style
code-owned components, TanStack Query, TanStack Table, and TanStack Virtual.
The browser receives the authenticated presentation manifest and calls only
generated `/api/...` resources. FastAPI and the shared application services
remain authoritative for authentication, permissions, row policies,
validation, concurrency, actions, and auditing.

Portable metadata contains semantic presentation intent, not Tailwind class
names or shadcn component names. A renderer maps shared field types, formats,
alignment, and future conditional-style tokens to its own controls. This keeps
the same YAML meaningful to Textual, Web, and later renderers.

The detail manifest is also a safe projection. It contains resolved semantic
layout plus the editor facts needed to render a useful form: type, writable
hint, required state, help, choices, bounded masks, numeric constraints,
and already-resolved defaults. It contains no YAML
expressions, permission/workflow rules, handlers, or database configuration.
For an authorized reference field configured with `editor: lookup`, the same
manifest adds only the compiler-approved lookup view, readable columns,
searchable fields, bounded fetch size, target REST paths, and allowed nested
create form. A missing list/read/write capability removes the lookup rather
than weakening it.

Record responses may include server-evaluated `writable_fields` hints so the
browser can distinguish locked fields, and a line's `locked_fields`, which the
line editor shows read-only on that row alone. These hints and the browser's early
validation are advisory: every mutation is authorized, normalized, and
validated again by FastAPI and the shared services.

Create sends only currently writable scalar fields. Update sends only changed
fields and returns refreshed per-record field state. If a record `GET` supplies
an ETag, Web returns it through `If-Match`. A stale response loads the latest
secured record and opens an explicit three-way review. Draft-only changes can
be retained safely; overlapping changes require a Current or Mine choice.
Collections such as Invoice Lines are deliberately compared as one unit rather
than merged row by row. Applying the resolution reloads current server values,
drops fields newly locked by workflow rules, and reopens the resolved draft on
the latest ETag. It never writes automatically: the user reviews and saves
again, so FastAPI repeats authorization, normalization, validation, and
concurrency checks.
Validation responses may carry safe field-addressable issues so the browser can
place the authoritative message beside the corresponding editor.

Domain-action discovery follows the same fail-closed projection. The manifest
contains only the authorized REST action name, label, order, and idempotency
requirement; it never exposes permission, visibility, or workflow expressions.
Each record response carries server-evaluated `visible` and `enabled` hints,
while the action endpoint repeats authorization and business-rule checks.
When a form has unsaved changes, Web first sends the ordinary ETag-protected
update. An action disabled for the stored record may therefore become available
after draft changes such as adding the first line; Web rechecks the fresh
server-returned action state before invoking it with the returned ETag. The
**Post** result replaces the current form data in place, immediately
locking fields and disabling the action according to the returned record state.

Report discovery is equally narrow. The presentation manifest exposes only an
authorized report's safe name, title, record/summary kind, owning entity,
generated resource path, supported export formats, and -- for a summary --
each parameter's name, label, type, and required flag. It does not expose the
report query, criteria, bands, expressions, permission names, or database
configuration. **Posted Sales Summary** on the Invoice list and **Preview
Invoice** on a saved detail both ask FastAPI to build the same immutable
`ReportDocument` used by Textual. React renders its already-formatted
values and tables, including a grouped listing's bands -- each group's heading
and subtotal are full-width rows in the one table; CSV, HTML, and PDF buttons
call separately authorized export routes that rebuild and render the report
server-side. A summary that declares parameters renders a form from that
manifest metadata, with native date pickers for date values. The inputs
collect strings and nothing else -- typing and the required check stay with
the report service, so a wrong value reads the same in the browser as in the
terminal -- and a blank optional input is simply not sent, which drops its
criteria clause. An all-optional summary still builds immediately; the form
then narrows and rebuilds it. A summary with a required parameter waits for
the form instead of rendering the service's refusal, and the manifest counts
a server-side default as satisfying its parameter, so only a value the caller
must actually supply is flagged required. Exports always send the values the
visible preview was built with, never an edit that has not been built, so a
download cannot disagree with the screen. Record preview is
disabled while the form has unsaved changes so the displayed document cannot
silently disagree with the draft.

Invoice headers now use that reference contract for Customer. The reference is
one combobox-shaped well: the chosen value, then its controls on the trailing
edge. The ellipsis picker opens a debounced multi-column table and searches
every YAML-declared readable search field through ordinary structured REST
queries; choosing a row puts it in the draft, and what the choice fills is the
server's change rules (`/_tide/on-change`) -- React implements none. An open-record door beside it deep-links
the referenced record's own screen in a new tab — offered only when the
capability-filtered manifest carries a browse view with a detail form for the
target entity, so a person who may not see Customers simply gets no door. A
clear control empties the reference through the same draft path as selection,
and only where the field is not required, because emptying a required
reference could only manufacture the service's refusal.

Where a reference is read rather than edited — a locked field on a posted
record, a collection row, a browse grid cell — the resolved name itself is
the door, the way the reference application draws its grids. Following it
navigates in place with one history entry, marked so the opened record's
**Close** walks back to exactly where the person was; a ctrl, shift or
middle click still opens a tab, because these are real anchors. The editable
well's door keeps its new tab deliberately: a side trip from an open draft
must not be able to lose it. Grid links carry `tabindex="-1"` so the grid's
roving tab stop keeps owning the keyboard. When
`allow_create: true`, target create permission, and a compiled target form
all agree, **New Customer** opens a nested metadata-driven form.
**Save & Select** creates that independent master record, applies the returned
identity through the same server operation, and returns to the unchanged
Invoice draft.

Invoice lines use the same pattern through the compiler-resolved
`sales.InvoiceLine.inline_edit` view. The safe manifest exposes the line
identity, readable table columns, authorized writable fields, semantic editor
rows, nested draft operations, and YAML Add/Apply/Remove order only when all
required capabilities agree. Selecting Product opens its multi-column lookup;
**New Product → Save & Select** preserves the Invoice and line draft while the
server returns Description and Unit Price assignments. Add, edit, and remove
remain local until Invoice **Save** sends one complete nested replacement with
the observed ETag. FastAPI then reauthorizes, normalizes, validates, handles
orphans, and recalculates stored line and Invoice totals transactionally.

The normal Web shortcuts use TIDE's local username/password sign-in, restore
its opaque same-origin session automatically, add per-session CSRF proof to
mutations, and perform local logout. React never receives the password, its
hash, database credentials, or role-selection authority. The optional OIDC
adapter is retained only for deployments that may choose it later. See
[Web authentication](WEB-AUTHENTICATION.md) for user management and the current
single-process session boundary.

## Build and host

Build the static renderer:

```powershell
cd web
npm ci
npm run build
cd ..
```

FastAPI can host that exact build at the same origin:

```powershell
uv run --extra api --extra report tide serve applications/invoicing --demo `
  --auth local --local-auth-store .tide/local-auth.sqlite3 `
  --web-root web/dist
```

Open <http://127.0.0.1:8000>. API routes are registered before the static
renderer, so Web hosting cannot shadow `/api`, `/docs`, OpenAPI, health, or MCP
routes. Fingerprinted `/assets/` files receive immutable caching while the HTML
entry point remains uncached.

`build_fastapi_app(base_path=...)` decides where the API lives, and the
manifest builds every resource, query, selection, report, and
browser-authentication path from it. A renderer built for one base path cannot
talk to a server using another: its first request misses, and any manifest path
outside the configured base is refused as unsafe. Both defaults are `/api/v1`,
so an ordinary deployment sets nothing. A deployment that moved the API — for
example the whole application hosted under `https://host/tide/` — tells the
build where it went:

```powershell
cd web
$env:VITE_TIDE_BASE_PATH = "/tide/api/v1"
npm run build
```

The value is inlined at build time, so one bundle belongs to one deployment.
The development server reads the same variable to decide what to proxy.

This command is a local development example. A non-loopback host also requires
direct TLS, process supervision, resource limits, and the controls in
[Operational baseline](OPERATIONS.md).

## Validate the renderer

```powershell
cd web
npm ci
npm run check
npm run build
npx playwright install chromium
npm run test:e2e
```

`check` runs TypeScript plus Vitest unit/component tests, all against stubbed
responses. `test:e2e` runs the journeys against the real stack: Playwright
starts `tide serve --demo --auth local --web-root web/dist`, creates a local
account for that run, and drives the built bundle through password sign-in,
browsing, opening a record with its nested lines, creating and editing a
Customer, drafting an Invoice through both lookups and posting it, previewing
and exporting the summary report, a two-tab stale-edit conflict, and a browse
traversed from the keyboard alone. It therefore needs the Python side of TIDE
on the path (`uv sync --extra api --extra report`) and a current
`npm run build`. CI runs all of these against one supported Node version
alongside the Python 3.11 framework suite.

Two of the checks exist because jsdom computes no layout, so the unit suite
cannot see either property: `form-density.spec.ts` measures what a field
spends above its control, and `mobile.spec.ts` drives a 375x812 viewport and
asserts that no control leaves the screen **and** that no two overlap. The
second half of that is not redundant. The first attempt at the action bar
brought every button back inside the viewport and printed `Preview Invoice`
across `Next`; a control that is on screen and unclickable is no better than
one that is off it.

## Current boundary and next slice

The executable
[renderer acceptance matrix](RENDERER-ACCEPTANCE.md) now protects the shared
semantic baseline and records deliberate gaps. Multi-column lookup selection
and nested **Save & Select** are covered for scalar references such as
Invoice Customer and collection references such as InvoiceLine Product.
Transactional Invoice master-detail drafts are also covered. Three-way
conflict review now has the same loss-prevention semantics in Textual and
Web. Metadata-driven domain actions now have the same service-mediated,
ETag/idempotency-protected semantics in all three renderers. Record and summary
report preview plus controlled CSV/HTML/PDF export close the recorded renderer
parity gaps, and summary parameters are now collected in the browser from the
manifest's parameter metadata, the same strings-in contract the terminal
prompt uses. The first production browser identity slice is now implemented
with code/PKCE login, server-held token refresh, opaque cookies, CSRF, session
restore, and local logout, with shared multi-worker session storage and
trusted-proxy deployment covered on the operations side. Provider-wide logout
and reviewed session-key rotation remain separately reviewed concerns.
