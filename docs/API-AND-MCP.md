# REST API and MCP

## Shared application boundary

REST and MCP are adapters over application services. They do not expose raw
SQLAlchemy sessions or construct separate authorization and validation paths.

```text
REST route / MCP tool
        -> authenticated RequestContext
        -> query, record, or action service
        -> permissions and validation
        -> RecordSession/unit of work
        -> persistence
```

## Explicit interface exposure

Machine interfaces are opt-in. `expose` is preferred over `web-endpoint`
because it states the security-sensitive intent and distinguishes REST from web
forms and MCP.

```yaml
entity: crm.Person

expose:
  tui: true

  rest:
    path: people
    operations: [list, get, create, update, delete]

  mcp:
    resources: [schema, record]
    tools: [search, create, update]
```

Exposure controls capability existence; authorization controls whether the
current principal may use it. REST exposure never implies MCP exposure.

## Generated REST API

The model compiler provides typed request, response, filter, pagination, and
action schemas. The FastAPI adapter registers routes at startup without writing
generated Python files:

```text
GET    /api/v1/people
GET    /api/v1/people/{id}
POST   /api/v1/people
PATCH  /api/v1/people/{id}
DELETE /api/v1/people/{id}
GET    /api/v1/people/{id}/_audit
```

The adapter can also publish OpenAPI and interactive documentation; see
below for when it does. Input models
exclude computed and non-writable fields; output serialization understands
protected values.

Filtering, sorting, expansion, and pagination are model-controlled and
allow-listed. Clients cannot submit arbitrary SQL. API contracts should expose
stable resource representations rather than leaking persistence internals.

### Current application server

The implemented FastAPI adapter registers secured list/get/create/update/delete and
exposed domain-action routes from the immutable `ApplicationModel`. It reuses
the same Pydantic record/page contracts as the standalone OpenAPI exporter and
adds writable request projections at server startup:

```bash
tide api export-openapi applications/invoicing
tide api export-openapi applications/invoicing --output openapi.json
tide serve applications/invoicing --demo
```

Only declared operations appear. Record history additionally requires REST
`get` exposure plus an explicit `permissions.audit` entry; the current
principal must hold that permission on every request. `rest: true` remains a safe shorthand for
`list` and `get`; create, update, and delete require mapping form. An action
route exists only when that action declares `expose.rest: true`. If `path` is
omitted, the default is a namespaced,
kebab-case resource path such as `crm/person`. The standalone `export-openapi`
command intentionally remains the dependency-free read-only contract preview;
the running server's `/openapi.json` includes its mutation schemas and routes.

GET list routes publish the implemented page size and opaque cursor parameters.
The runtime additionally publishes typed read-only `POST .../_query` routes for
structured filtering and sorting; the standalone preview remains intentionally
limited to its dependency-free list/get contract.

`tide serve` exposes `/health/live` and `/health/ready` always, and `/docs`,
`/redoc` and `/openapi.json` when the API description is enabled — on by
default for a loopback bind, off otherwise, and set either way with `--docs` or
`--no-docs`. `/docs` is TIDE's own page over vendored Swagger UI assets, so it
renders under TIDE's security headers and needs no network; `/redoc` is
FastAPI's, still loads from a CDN, and is therefore blank whenever TIDE owns
identities and sends `script-src 'self'`. The description names every exposed entity, field and action along
with the `x-tide` runtime configuration, so it follows the same rule as
development authentication: useful on the machine you are building on, not
something a networked deployment publishes because nobody said otherwise. It is
withheld rather than gated behind a token, since a credential is not what makes
publishing the model surface acceptable. `build_fastapi_app` defaults `docs` to
off, so an embedder that never considers the question does not publish one.

Liveness is process-only. Readiness checks persistence
connectivity, mapped-schema and SQL-policy compatibility, plus configured
durable cursor/action state; it returns a bounded HTTP 503 `not_ready` response
without exposing dependency errors. Both operational probes are deliberately
unauthenticated for supervisors and orchestrators. The authenticated
`/api/v1/_tide/session` resource publishes
the wire version, application identity, authentication type, principal
identifier, and only those server-assigned roles, directly exposed operations,
nested-draft operations, readable/writable fields, and exposed actions
available to that principal through this server. A Boolean audit capability
reports only whether the safe record-history route is available and does not
disclose the permission name. A Boolean `administration` capability reports
whether this principal may administer identities *and* whether this server
owns any -- one flag, false unless both hold. It is capability information for
rendering and early feedback, never a replacement for per-request
authorization.

### Searching everywhere

`POST /api/v1/_tide/search` takes one text and sweeps every REST-listed
entity whose application-declared searchable fields this identity may read,
answering bounded, grouped hits in the model's own entity order:

```json
{"text": "consulting", "limit": 5}
```

```json
{
  "wire_version": "0.1",
  "text": "consulting",
  "groups": [
    {"entity": "catalog.Product", "label": "Products", "truncated": false,
     "records": [{"identity": 1, "display": "CONS - Consulting hour"}]},
    {"entity": "crm.Customer", "label": "Customers", "truncated": false,
     "records": [{"identity": 1, "display": "ADRIA - Adria Consulting"}]}
  ]
}
```

The sweep owns no security of its own: each entity is asked through the same
secured lookup the reference pickers use, so the entity permission, the row
policies and field security decide what a search can see, and an entity that
refuses is skipped rather than an error the whole search wears. Only the
fields an entity lists in `search_fields:` are swept -- the same declared
list its lookups search -- and only where this identity may read them --
sweeping an unreadable field would let its values be guessed one probe at a
time. Each group is bounded by `limit` (at most 25) and says when it
truncated; a search is a doorway, not a browse.

### Files on a record

A record names its file rather than locating it:

```json
{
  "id": 1,
  "number": "INV-2026-0001",
  "signed_document": {
    "identity": "ab3f9c72-5b84-4a11-9d0e-6c2f8a7b4e35",
    "filename": "confirmation.pdf",
    "size": 48211,
    "content_type": "application/pdf"
  }
}
```

Writing one is the other shape: the field takes the key an upload answered
with, or `null`. The two directions differ because a client can only ever
send a key it was given.

Uploading is `POST /api/v1/{resource}/_files/{field}` with the file as the
request body and its name in `X-Tide-Filename` (percent-encoded). It is
scoped to a field rather than to a record because creating one has no record
yet, and because the field is what declares how large a file may be and which
kinds it accepts — the same declaration the form shows. The body is bounded
while it arrives, so a file that is too large is refused on the way in
(`413`) rather than after it has all landed; a kind the field does not accept
is `422` on that field. The answer is the projection above, and the file is
*staged*: it exists, and no record refers to it.

The record claims it at commit. A key that names no upload, one that already
belongs to another record, one staged for a different field, or one staged by
a different identity is refused as a validation issue on the field — a staged
key is effectively a bearer token until it is claimed, and an identity that
has merely seen one must not be able to attach somebody else's document to
its own record.

Downloading is `GET /api/v1/{resource}/{identity}/_files/{field}`, scoped to
the record on purpose: it reads the record first, so the entity permission,
the row policies and the field's own read security all decide before a byte
moves, and missing, forbidden and unauthenticated answer exactly as they do
on the record route. The response streams with the stored content type, the
original filename in `Content-Disposition`, an exact `Content-Length` and
`X-Content-Type-Options: nosniff`: nothing here has interpreted the bytes and
the browser must not either.

**MCP carries the projection and no content tool.** An agent reading a record
sees what the document is called and may clear the field or leave it as it
is, because it cannot stage bytes and therefore cannot claim new ones.
Handing file content to an agent is its own decision and has not been made.

### A person's own arrangement of a browse view

Each browse in the presentation manifest carries `available_columns` --
every field of the entity this principal can read whose type is not
`collection`, in the normalized model's order, with the same column
contract the declared `columns` carry. The `sortable_fields` and
`filterable_fields` lists cover that whole offer rather than only the
displayed columns; the field-type rules are unchanged, and the query
service refuses what it always refused.

Three routes keep what a person makes of the offer, per principal and
per view:

- `GET /api/v1/_tide/view-state/{view}` answers
  `{"columns": [{"name", "label"}...]}`; an empty list means no
  customization and the declared view applies.
- `PUT` with the same document keeps an arrangement: order is array
  order, a null `label` means the declared one. Validation is the
  service's, once for every transport: a real browse view, real
  non-collection fields the principal may read, no repeats, at least one
  column, labels 1-80 characters after trimming. A refusal answers 400
  in the standard error shape with one issue per reason.
- `DELETE` forgets it.

The stored arrangement is state layered over the declared view -- the
YAML stays the only declaration. It lives in the `tide_view_state`
framework table where the database is managed, and falls back to
process-local memory where it is not, the same degradation browser
sessions take. Cookie-session callers send `X-TIDE-CSRF` on `PUT` and
`DELETE` like every unsafe method. The terminal and MCP abstain, the
same split as global search and export; exports keep the view's
declared columns.

### Named grid states

Beside the single standing arrangement, a person may keep up to twenty
**saved views** per browse: named documents carrying the components a
screen restores -- the declared named filter (or none), per-column value
filters as the wire's own JSON, the sort, and a columns snapshot or
null to follow the standing arrangement. Components rather than a
flattened filter list, because a grid whose rows are constrained by
conditions its controls do not show is lying.

- `GET    /api/v1/_tide/saved-views/{view}` lists them by name.
- `PUT    /api/v1/_tide/saved-views/{view}/{name}` upserts one; the
  path names the entry, so a rename is a PUT to the new name and a
  DELETE of the old. Validation is the service's: a real browse view,
  a declared filter or none, funnel and sort fields judged by the same
  field-type rules the capability lists are built from plus the
  caller's readability, columns per the arrangement rules, names 1-60
  characters. What a stored value matches is deliberately not
  validated -- a replayed condition goes through the query service
  like any other, so a stale value simply matches nothing.
- `DELETE /api/v1/_tide/saved-views/{view}/{name}` forgets one.

The store is the `tide_saved_view` framework table where the database
is managed, process-local where it is not. No manifest change: saved
views are pure user state, fetched per view, and a server that
predates them answers 404, which the web reads as "nothing offered".
The terminal and MCP abstain.

### Exporting a browse view

A reader who has filtered, sorted and totalled a grid can take the result
away. `POST /api/v1/{resource}/_export/{csv|xlsx}` carries the view name plus
the same filters and sort the grid sent; the cursor and the page size are the
server's, because how far an export walks is a bound it owns rather than one
the caller names.

```json
{
  "view": "sales.Invoice.browse",
  "filters": [{"field": "status", "operator": "eq", "value": "draft"}],
  "sort": [{"field": "invoice_date", "descending": true}],
  "named_filter": "attention"
}
```

`named_filter` is optional and names one of the view's own declared filters;
the file's heading then says `Filter: Needs attention` -- the label a person
picked, not the expression behind it.

The service pages the same secured query the grid ran, so row policies, field
reads and the row-policy recheck all hold without being restated. The columns
are the view's declared ones, in declared order, so the file is reproducible
from the query alone and two readers exporting the same query get the same
bytes.

**Bounded, and it says so.** An export stops at 10,000 rows. The file still
arrives, and `X-Tide-Export-Rows` beside `X-Tide-Export-Total` says whether it
is all of them, so a client can warn before handing it over. Where the format
has room -- the workbook's second sheet -- the file says it in words too; a
CSV says it in its filename, which gains a `-partial` qualifier, because a CSV
export exists to be sorted, filtered and pivoted and a preamble row would
break exactly that.

Behind `tide.records.export`, which is additional to `list` rather than a
replacement for it. Formats are narrower than a report's on purpose: a
10,000-row PDF is not a document anybody wanted, and HTML of a grid is a worse
CSV. XLSX needs the `spreadsheet` extra; without it the server offers CSV
alone and the presentation manifest's `export_formats` says so, so a renderer
never presents a download that would come back a 503.

**Reports export as XLSX too**, beside CSV, HTML and PDF, and need no extra
capability: a report is already gated by its own permission and export comes
with it. Their `export_formats` in the manifest is now derived the same way --
PDF appears only where `reportlab` is installed and XLSX only where `openpyxl`
is, which it previously did not, so a server without the report extra used to
offer a PDF download that answered 503.

The workbook is one writer for both. Sheet one is the flat table so its first
row is a header Excel can filter and pivot on; sheet two carries what a table
has no room for -- the header text, a record report's own fields, each group's
values and subtotal, and the grand total under a `Report total` heading, since
a subtotal and a grand total are the same labels at different scopes. A
grouped listing flattens exactly as its CSV does.

The terminal and MCP deliberately abstain. An MCP client can already page the
query and format it however it likes.

### Identity administration

Where the server owns the identities -- `--auth local`, and only there -- it
registers a small administration surface behind `tide.users.administer`:

```text
GET    /api/v1/_tide/administration/roles
GET    /api/v1/_tide/administration/users
POST   /api/v1/_tide/administration/users
PATCH  /api/v1/_tide/administration/users/{username}
POST   /api/v1/_tide/administration/users/{username}/password
```

The roles resource reports the roles the application compiled and what each
grants; it is read-only, because roles are authored, not administered. The
users resource lists the accounts with their roles, whether each may sign in,
and when it was created and last had its password changed -- never a hash, and
never a field derived from one. `PATCH` carries `roles`, `enabled`, or both,
and applies nothing when it carries neither. Both together are one write: a
refusal of either half -- the last-administrator guard included -- leaves the
account exactly as it was. Replacing a password is its own
route rather than a field, because it ends every session that account has
open.

Refusals are told apart: `403` for a caller without the permission, `404` for
an account that does not exist, `409` where the store's current state refuses
-- an account that already exists, or removing the last enabled administrator
-- and `400` for a request that was simply wrong, such as a role the
application does not define. A refusal never repeats a value it refused, since
one of them is a password. The routes are absent, not merely denied, where
TIDE owns no identities.

The authenticated `GET /api/v1/_tide/presentation` resource is the Web
renderer foundation. It projects the compiler-normalized application
navigation, browse metadata, and safe form editor facts into a versioned,
principal-bound contract:
resource/query paths, identity fields, visible readable columns, labels, types,
alignment and formats, reference targets, search, named filters by name and
label, sortable fields, fetch size, currently available REST operations, required
state, choices, masks, numeric constraints, and resolved
defaults. Whole views, empty navigation groups, protected fields, and controls
that depend on a protected field are omitted. The projection never returns raw
YAML, database configuration, permission/workflow expressions, or application
Python. Its operation and writable hints are advisory; every request is
authorized again by the ordinary service route.

The same manifest projects authorized REST reports only as safe name, title,
record/summary kind, owning entity, resource path, supported export formats,
and each summary parameter's name, label, type, and required flag. It omits
report queries, criteria, bands, expressions, and permission names. Record and
summary endpoints return an immutable, renderer-neutral `ReportDocument` -- a
summary build takes its parameter values as a JSON object of strings in the
POST body, typed once by the report service -- and controlled export endpoints
rebuild that document under the same authorization and return CSV, standalone
HTML, or PDF:

```text
POST /api/v1/_tide/reports/{report}/exports/{format}
GET  /api/v1/_tide/reports/{report}/records/{id}/exports/{format}
```

PDF delivery requires the optional `report` installation extra. If it is
absent, only that requested format fails closed with HTTP 503; report discovery,
preview documents, CSV, and HTML remain available.

Every completed framework HTTP response includes an effective
`X-Correlation-ID`. A caller may
supply a bounded log-safe identifier; missing, malformed, or oversized values
are replaced with a server UUID. REST uses that identifier in its
`RequestContext`, and hosted MCP carries it from each Streamable HTTP exchange
into service-layer mutations, action lifecycle events, and CRUD audit. TIDE's
structured request log records the stable operation and status but deliberately
omits bearer credentials, bodies, query values, raw paths, cursors, prompts, and
exception messages. See [Operational baseline](OPERATIONS.md#logging-and-audit).

REST and hosted MCP also share the server's request-body cap. The default is
1,048,576 bytes with a 30-second receive deadline; the active values appear in
OpenAPI as `x-tide.max_request_body_bytes` and
`x-tide.request_body_timeout_seconds`. Oversized declared or chunked bodies
receive a correlated HTTP 413 `request_too_large`; slow/incomplete bodies
receive HTTP 408 `request_timeout`. Both happen before authentication or payload
parsing. These are transport safeguards, not substitutes for the smaller field,
collection, page, and operation-specific bounds enforced by application
services. See
[HTTP resource limits](OPERATIONS.md#http-resource-limits).

The bounded history response contains two explicit event variants. `action`
events retain action name, lifecycle outcome, start/finish timestamps, and safe
error code. `record` events identify a successful `create`, `update`, or
`delete`, its mutation source (`user`, `action`, or `system`), and changed
fields. Each field change says whether before/after sides existed and whether
values are `recorded`, `field_only`, or `redacted`. Decimal/date/datetime values
use the same exact typed wire rules as ordinary records. Protected, unconfigured,
collection, and oversized values are never smuggled into the generic payload.

The development identity adapter is deliberately local-only:
it reads one opaque token from a named environment variable, maps that token to
a principal and roles fixed at server startup, and binds only to a loopback
interface. HTTP clients cannot select a role through headers or request data.
Missing, incorrect, and short tokens fail closed.

The default Web identity adapter reads users from an explicitly initialized,
application-bound TIDE SQLite file that is separate from the application
database. It verifies salted password hashes, maps only stored roles that still
exist in the compiled application, and issues an opaque HTTP-only session with
per-session CSRF proof. Create the first user, then start the adapter:

```bash
tide auth create-user applications/invoicing \
  --store .tide/local-auth.sqlite3 \
  --username admin --role sales_clerk --role auditor

tide serve applications/invoicing --database-env \
  --auth local --local-auth-store .tide/local-auth.sqlite3 \
  --web-root web/dist
```

The optional OIDC identity adapter validates access tokens issued by an OpenID
Provider. Install it separately only when a deployment chooses that integration:

```bash
uv sync --extra api --extra auth
```

At startup, TIDE retrieves the issuer's standard discovery document over
HTTPS, requires its `issuer` to exactly match configuration, and obtains the
HTTPS JWKS location. Each request then requires a key ID, an accepted token
type, a configured asymmetric signing algorithm, and valid `iss`, `aud`,
`exp`, and non-empty `sub` claims. The default algorithm is `RS256`; the
accepted `typ` values are `at+jwt` and `JWT`. Clock-skew tolerance defaults to
30 seconds. Symmetric algorithms are deliberately not accepted.

External roles never become TIDE roles by name or claim alone. Each permitted
mapping is explicit, and its target must exist in the compiled application:

```bash
tide serve applications/invoicing --database-env \
  --auth oidc \
  --oidc-issuer https://identity.example.com/tenant \
  --oidc-audience tide-api \
  --oidc-role-claim realm_access.roles \
  --oidc-role-map external-sales=sales_clerk \
  --oidc-role-map external-audit=auditor \
  --host 0.0.0.0 --port 8443 \
  --ssl-certfile deployment/server-chain.pem \
  --ssl-keyfile deployment/server-key.pem
```

Role claims must be arrays of strings. Unmapped roles are ignored, while a
malformed claim fails authentication. Repeat `--oidc-algorithm` or
`--oidc-token-type` only where the identity provider's reviewed contract
requires additional values. An encrypted key password is read without display
through `--ssl-keyfile-password-env NAME`.

Development authentication cannot bind outside loopback. Local password and
OIDC authentication may run over plain HTTP only on loopback; any non-loopback
binding requires a certificate and key so Uvicorn terminates TLS directly. A
reverse-proxy trust contract is
not implemented yet, so forwarding headers are not an alternative to these
checks. TUI, automation, REST, and hosted MCP clients obtain an access
token from the chosen provider and send it through the same bearer boundary.
The optional same-origin Web adapter can instead perform Authorization Code
with PKCE, retain access and refresh tokens behind FastAPI, and expose only an
opaque HTTP-only session cookie plus CSRF proof to React. See
[Web authentication](WEB-AUTHENTICATION.md); its cookie is not an MCP
credential.

Before deploying Web login, `tide auth check-oidc` applies the same
provider-capability validation as server startup and can emit secret-free JSON
for CI. It verifies discovery compatibility and application role-map targets;
it does not claim that a registered client, issued token claims, or refresh
issuance work until an operator completes the documented interactive sign-in.

Response schemas keep every model field present and nullable so a protected
value can be represented as JSON null. Optional `_tide.protected_fields`
metadata distinguishes protection from a genuine null. Decimal values are JSON
strings to preserve exact precision; dates and datetimes use standard OpenAPI
formats. This is the experimental v0.1 contract, not yet a stable 1.0
wire-compatibility promise. The standalone exporter remains useful in CI even
when no FastAPI dependency is installed.

The HTTP runtime serializes protected values as `null` plus
`_tide.protected_fields`, returns decimals as exact strings, forwards opaque
principal-bound cursors, and maps authorization/not-found/query failures to a
stable error envelope. Every CRUD route calls `RecordsService`, and domain
actions call `ActionService`; the adapter never uses a repository or SQLAlchemy
connection directly.

Because CRUD auditing lives inside `RecordsService`, local Textual, remote
Textual, REST, and future GUI/MCP callers produce the same record events. The
transport cannot disable or forge them. Action-triggered record changes share
the request correlation identifier with the enclosing action lifecycle event.

Queries use deterministic ordering and opaque continuation cursors. A primary
key tie-breaker is added when necessary. Expansion and page sizes are bounded
by the core, not only by adapter configuration. See
[Query and concurrency](QUERY-AND-CONCURRENCY.md).

List adapters map the service page to an envelope such as
`{"records": [...], "next_cursor": "..."}`. A missing or null
`next_cursor` means the result is complete. The continuation token is a bearer
value and should not be logged; clients must repeat the same filter, sort, and
page size when presenting it.

When an entity has an integer concurrency token, generated REST responses
publish an ETag and update/delete requests require the version the caller
observed. A missing `If-Match` returns 428 and a stale value returns 412 before
the deletion can commit. Non-versioned legacy entities remain supported without
inventing a column in an externally owned schema.

DELETE is independently deny-by-default at both layers: the entity must declare
`expose.rest.operations: [delete]` and a non-null `permissions.delete` grant.
The service applies delete row policies again inside the repository mutation.
Successful deletion returns 204 with no body. A metadata `on_delete: restrict`
relationship returns the stable `delete_restricted` error with HTTP 409;
`cascade` and `set_null` execute in the same transaction. Cascaded dependants
follow relationship ownership and do not require a separate client-visible
delete route or child delete grant.

Create request models include only normal writable fields. System-generated,
action-owned, read-only, and computed fields are rejected before they reach a
service. `PATCH` models make every writable field optional and apply only fields
actually present in the JSON body; omitted and protected values are never
interpreted as null or overwritten. Writable cascaded collections use typed
nested records; an existing child's identity is optional so the same collection
may contain updates and new rows.

For an entity with a concurrency token, `GET`, create, update, and action
responses publish a strong integer ETag such as `"3"`. `PATCH` and targeted
actions require the corresponding `If-Match` value. Missing preconditions
return `428`; stale observations return `412`; the repository still performs
the atomic version check to close the race after authorization.

An adopted row whose token column was never written answers `ETag: "null"`,
and `If-Match: "null"` asserts exactly that: it compares against `IS NULL`
atomically, and the first successful write heals the row to version `1`,
after which it is an ordinary versioned row. The token is system-assigned,
so a NULL one never blocks the edit that fixes it. This mirrors how the
reference XAF store treats an optimistic-lock field that predates a row.

### Remote client foundation

Install the optional client adapter and verify a running server with the same
compiled application:

```bash
uv sync --extra client
tide api check-server applications/invoicing --url http://127.0.0.1:8000
```

The command reads its bearer token from `TIDE_API_TOKEN` by default. The
reusable synchronous `TideApiClient` first authenticates against the session
resource and refuses application name/version, schema-version, or wire-version
mismatches. It converts wire decimals, dates, datetimes, nested records, and
protected-null metadata back into TIDE values; it carries opaque cursors and
strong ETags without interpreting them. Server error envelopes become stable
client exceptions without copying credentials into exception text.
After `connect()`, `load_presentation()` retrieves and validates the manifest
against that same application and principal. This lets a remote renderer build
its safe application shell without reading the server's source tree.

Plain HTTP is accepted only for `localhost`, `127.0.0.1`, and `::1`; remote
origins require HTTPS so bearer credentials cannot be sent over an
unencrypted network. Redirects are not followed. This is the transport
used by record/action facades consumed by Textual. Run `tide run
applications/invoicing --api-url http://127.0.0.1:8000`; the TUI compiles
presentation metadata locally but performs browse, structured filter/sort,
lookup selection, create/update, and actions through HTTP. A remote client
reuses this boundary for browse queries, forms, change rules, and nested
**Save & Select** creation. Its InvoiceLine editor sends sanitized nested
collection input through the ordinary Invoice create/update contract; no
renderer-only mutation route is introduced. A `stale_version` response causes
a renderer to issue an ordinary authorized `get`, compare Original/Current/Draft through
the shared conflict contract, and reopen a resolved form with the new ETag.
The review dialog does not receive a bypass route and does not write data.
Form actions call the existing REST action route as well. If a local draft
changed, the renderer first performs the ordinary create/update request and uses
its returned ETag as the action `If-Match`; each invocation receives a new
idempotency key. Session capabilities control presentation only—the server
still enforces action exposure, permission, conditions, version, idempotency,
validation, audit, and transaction behavior.
Authorized record reports are
built through
`ReportService` at `GET /api/v1/_tide/reports/{report}/records/{identity}` and
authorized summary reports at `POST /api/v1/_tide/reports/{report}` with a
parameter object validated against the compiled definitions. Both return a
versioned renderer-neutral document.
CSV, HTML, and PDF remain client renderers, so report data access and
permissions stay server-side without forcing a particular presentation
technology.

Structured filtering and sorting use `POST /api/v1/{resource}/_query` with a
typed, read-only query body. This avoids putting search values into access-log
URLs while preserving the same allow-listed field/operator/type validation,
row policies, protected projections, deterministic ordering, bounded page
size, and principal-bound cursors as local service calls.

A query may also carry `named_filter`, `{"view": ..., "name": ...}`: one of
the filters a browse view over this resource declares. The server applies
that filter's declared expression -- any expression, not only comparisons --
beside the body's own `filters`. The key names a declaration and never
carries one: an unknown view or name is `400`, a filter that reads a value
the principal may not read is `403`, and a body with no filter chosen omits
the key. The manifest lists each view's usable filters as `{name, label}`.

A picker's query carries `lookup_source`, `{"entity": ..., "field": ...}`:
the reference it is choosing for. The server narrows the rows by that
reference's declared `lookup_filter`; like `named_filter`, the key names a
declaration and never carries one. When the filter reads the record being
edited (`$this`), the values ride beside the edge as `this`, keyed by the
paths the manifest's lookup contract lists under `this` -- `{"entity":
"sales.Invoice", "field": "address", "this": {"customer": 2}}` -- and the
server walks the rest of each path as the caller. Every listed path must be
handed over and nothing else may be, each typed as its field (`400`). A
line reading through its owner hands over the owner's next value,
`{"course.course_type": 2}`, read off the owner as edited; the collection
section names that owner field as `owner_field`. Cursors pin the values, so
page 2 is the same customer's.

A query may carry `related`, `{"entity": ..., "field": ..., "identity": ...}`:
the rows an associated collection -- one without `cascade`, which is not
part of its record -- holds for one owner. `{"entity": "crm.Customer",
"field": "invoices", "identity": 2}` on `/api/v1/invoices/_query` is
customer 2's invoices. The server reads the owner first, as the caller, and
the edge refuses as that read would: `403` without the owner's read grant,
the collection field's read, or past a row policy that hides the owner;
`404` when there is no such owner. It then narrows the query by the
collection's inverse reference, beside the queried entity's own row
policies. Like `named_filter`, it names an edge and never carries a
condition. An owned collection, a field that is not a collection, or one
whose rows are not this resource's, is `400`; the identity is typed by the
owner's key, so a malformed one is `400` too. Cursors are pinned to the
owner: a cursor issued for one owner's rows is refused for another's.

`POST /api/v1/{resource}/_distinct` answers one column's distinct values
under the same typed conditions (`{field, filters}` and optionally the same
`named_filter` and `related` in, values beside
display names and a `truncated` flag out) -- what a column filter's
checkbox list is made of, and equally a way for an API or MCP consumer to
ask what a column holds without paging. The filter contract gained `in`
for the answer's other half: membership over a list of typed values, with
a null element meaning blanks count as chosen.

The same body may carry `summaries`, a list of `{field, function}` requests
from the closed set `sum`/`count`/`avg`/`min`/`max`; the page envelope answers
with a `summaries` list of `{field, function, value}` computed over the whole
filtered set under the caller's row policies, so an API or MCP consumer can
ask what the draft invoices come to without paging through them. The MCP
`search` tool accepts and answers the identical shape. Semantics -- null
handling, the exact `avg` contract, and what is refused -- are in
[the query contract](QUERY-AND-CONCURRENCY.md).

A `time` field travels as `"HH:MM:SS"` and a `duration` as an ISO 8601
duration (`"PT1H30M"`). On input a duration is also accepted as `"1:30"`,
`"01:30:00"` or a number of seconds, in bodies and in filter values alike;
both types take the range operators.

`POST /api/v1/{resource}/_mass-update` applies one change set to a
selection wherever update is exposed: `changes` is the same generated
update payload the PATCH route validates, `targets` is up to 1,000
`{identity, version}` pairs with the version spelled the way `If-Match`
spells it (an integer, `"null"` for a row whose adopted token was never
written, omitted only when the entity declares none), and
`acknowledge_warnings` remains the repeatable query parameter. The answer
is always `200`: per-row outcomes in request order — `updated` with the
stored version and any notices, or `refused` with the single-record code
(`stale_version`, `immutable_field`, `validation_failed` with issues,
`forbidden`, `not_found`, `invalid_identity`) — because each target is
independent and one locked record must not hold its siblings hostage.
Declaration-level problems (a field no update may assign, an empty or
oversized request) refuse the whole call before any row is touched. Each
row is its own commit with its own audit event; there is deliberately no
set-level event and no MCP tool.

## Domain actions

First-class actions map predictably to REST:

```text
POST /api/v1/invoices/{id}/actions/post
POST /api/v1/orders/{id}/actions/cancel
```

The same action may appear as a TUI shortcut, web button, MCP tool, or report
command. Its handler, permission, validation, confirmation semantics, and audit
event remain centralized.

The request body is the action's declared parameters object — `{}` for an
action declaring none, exactly like the report routes. The `ActionService`
types the values against the declaration (string forms accepted, defaults
filled) and refuses unknown names, missing required values, and uncoercible
values together as the house 422 whose issues carry the `action_parameter`
rule. The manifest projects each form action's `parameters` with the same
`{name, label, type, required}` descriptors report parameters use, and the
generated MCP action tool carries them as its own `parameters` argument —
required in the tool schema when any declared parameter is required, so a
bare call refuses before it reaches the service.

An exposed idempotent action additionally requires `Idempotency-Key`. Repeating
the same principal/action/target/payload key reauthorizes and returns the
current secured result; parameters are coerced before the fingerprint, so the
string and typed spellings of one request replay as one request. Reusing a key
for a different request or retrying an uncertain failed execution fails closed
through `ActionService`.

An action declaring `selection: multiple` also gets
`POST /api/v1/{resource}/_actions/{name}`, which runs it on a selection:
the body is `{targets, parameters}` — up to 1,000 `{identity, version}`
targets spelled as on `_mass-update`, and the declared parameters once for
every row. The answer is always `200` with per-row outcomes in request
order — `executed` with the stored version and any notices, or `refused`
with the one-record code (`action_disabled` for a row its `enabled_when`
excludes, `stale_version`, `version_precondition_required`,
`validation_failed` with issues, `not_found`, `invalid_identity`). What is
wrong with the request itself refuses the whole call before any row runs:
the person's permission (`403`), a parameter that does not type (`422`),
no rows or too many. An idempotent action still requires
`Idempotency-Key`, one for the request: each row's own key is derived from
it and the row's identity, so retrying a request whose answer was lost
answers the rows that already ran from the record of them and runs the
rest. A row refused by warnings is re-run as a new request with a fresh
key. The browse manifest lists these actions as `selection_actions`
(`name`, `label`, `path`, `idempotent`, `confirm`, `parameters`,
`version_field`, `limit`) where this principal may run them; a form action
carries its `confirm` question too. There is no MCP tool for the
selection: an agent calls the one-record tool per row.

A saved view may carry `conditions` — `{field, operator, value}` triples
for ranges and contains — beside its `value_filters` membership map. The
operator set is the query contract's own closed list; condition fields
answer to the same filterable-and-readable rule as value filters, and
stored values stay un-revalidated, replaying through the query service
like everything else.

## The saved-view catalogue

`GET /_tide/saved-views` (no view segment) answers everything the
principal keeps across browses, each entry carrying its `view` name, view
then name — the home surface's one server ask. Entries whose view is no
longer a browse are left dormant rather than offered. The per-view
listing, keeping and forgetting routes are unchanged beside it.

## Duplicating a record

`GET {resource}/{identity}/duplicate-draft` answers `{values}` — what a
person could have typed on the original: writable scalars, chosen
references, and owned collection rows minus their identities and computed
values. Identity, workflow state, stamps, file bytes and anything field
security protects stay behind. Nothing is stored by asking: the values
POST straight back through the ordinary create, which allocates, defaults,
validates and authorizes as for any new record. The route exists exactly
where the entity exposes both `get` and `create`; MCP abstains, since an
agent composes read and create itself and the fields it must not copy are
the ones create refuses anyway.

## Developer MCP server

The first local developer MCP is implemented as a read/propose-only stdio
server for AI-assisted development:

```bash
uv sync --extra mcp
tide mcp dev applications/invoicing
```

It intentionally has a different server, transport, identity and capability
surface from runtime MCP. Its resources are project-oriented:

```text
tide://developer/project
tide://developer/application
tide://developer/model
tide://developer/entities/crm.Person
tide://developer/views/sales.Invoice.edit
```

Its implemented tools are:

```text
tide_validate_project
tide_list_entities
tide_describe_entity
tide_get_resolved_view
tide_preview_openapi
tide_propose_application
tide_preview_application
```

`tide_propose_application` accepts discriminated logical operations for an
application, entities/fields/relationships, roles, safe state-transition
workflows, and record/PDF reports. It returns a deterministic proposal ID and
semantic diagnostics with `approval_required: true` and
`writes_performed: false`.

`tide_preview_application` deterministically renders the same plan into a
temporary new-application tree, invokes the normal compiler and bounded static
contract checks, then runs fixed generated transition/sequence templates only
against fresh in-memory services. It exercises authorization denial, CRUD,
idempotent actions, secured report documents, HTML and optional PDF; no caller
code/command runs and no application database is opened. The tree is deleted
before exact artifact contents/hashes, a unified diff, relative diagnostics,
and proposal/base/candidate fingerprints are returned. The result distinguishes
ephemeral materialization/runtime checks from source or database mutation with
`workspace_writes_performed: false`, `candidate_persisted: false`, and
`temporary_candidate_deleted: true`, plus explicit code-execution, external-
command, database-access and in-memory-check flags.

There are no caller-selected paths, arbitrary Python, apply, workspace-write,
external-test-execution, or shell tools in developer MCP. The separate local
`tide app preview` and interactive `tide app apply` commands now bind a verified
new-application candidate to the actual absent destination, publish it
atomically, and write an approval/artifact receipt. See
[AI-assisted application generation](AI-APPLICATION-GENERATION.md). MCP-side
apply remains disabled until a host-level human-approval contract exists.

## Runtime MCP server

Runtime MCP lets an authorized AI use a deployed application through the same
security and application-service boundary as REST, TUI, and future renderers.
The developer opts each entity capability in independently:

```yaml
expose:
  mcp:
    resources: [schema, record, audit]
    tools: [search, create, update, delete]
```

The Boolean shorthand `mcp: true` deliberately remains read-only
schema/record/search access. A domain action becomes a tool only when its own
metadata declares `expose.mcp: true`; general CRUD exposure does not infer
action exposure, and action exposure does not infer CRUD.

A report becomes a tool the same way: `expose: {mcp: true}` on the report
declaration serves `report_<name>` (for example `report_sales_summary`),
additional to and independent of the report's REST exposure. The tool's
arguments are the report's own declared parameters -- required ones required
in the schema, an all-optional summary callable bare -- sent with the wire
conventions records use: exact decimal strings, ISO date text. The answer is
a machine-first document rather than the REST rendering: every detail cell
pairs the display text with the exact typed value where one exists, each
column is typed by the values it carries (`text` when it carries none), and
groups keep their values, row spans and subtotals beside the report totals.
Generation reauthorizes the report's `permission:` on every call, runs the
same bounded queries as every other surface, and writes the `reports.render`
event with the MCP channel on it.

Install the stable v1 SDK line and mount the endpoint beside REST:

```bash
uv sync --extra api --extra mcp
tide serve applications/invoicing --demo --role sales_clerk --mcp
```

The local endpoint is `http://127.0.0.1:8000/mcp` and uses the same development
token as REST. `start.bat mcp-demo` performs both steps for the invoicing
example. An MCP Inspector or other Streamable HTTP client supplies that token
as a Bearer credential. The server uses stateless Streamable HTTP with JSON
responses and publishes OAuth Protected Resource Metadata at
`/.well-known/oauth-protected-resource/mcp`.

Generated names and URIs are stable transformations of application and entity
identifiers:

```text
tide://runtime/tide_invoicing/entities/catalog.Product/schema
tide://runtime/tide_invoicing/entities/catalog.Product/records/{identity}
tide://runtime/tide_invoicing/entities/catalog.Product/records/{identity}/audit
search_catalog_product
create_catalog_product
update_catalog_product
delete_catalog_product
post_sales_invoice
```

Schema content is rebuilt for the authenticated principal and omits fields the
principal may not read. An associated collection -- `crm.Customer.invoices`,
which has no `cascade` -- is described with `related_by: customer`: its rows
are not part of the record and never arrive with it, and an agent lists them
by searching `sales.Invoice` with `customer eq <the customer's id>`, under the
invoices' own list grant and row policies. An owned collection, whose rows
do arrive with the record, has no `related_by`. Record resources normalize the identity to the target
primary-key type, call `RecordsService.get()`, and preserve exact decimals,
dates, nested records, and structured protected-field metadata. Search tools
accept the same typed field/operator/value filters, ordered sort fields,
bounded limit, and opaque continuation cursor as REST. Cursors remain bound to
the principal and effective permissions. Every invocation creates a
`RequestContext` with `Channel.MCP` and reauthorizes entity, row, relationship,
field, filter, and sort access through `RecordsService`.
When hosted beside REST, the context also inherits the validated or generated
HTTP `X-Correlation-ID`, allowing an operator to connect transport telemetry to
the resulting safe audit history without exposing the MCP request body.

Create and update tools use strict entity-specific Pydantic inputs generated
from the same normal writable fields as REST. Unknown, computed, read-only,
system-owned, and action-owned fields are rejected at the protocol boundary;
defaults, reference checks, expressions, validation, row policies, uniqueness,
and audit still run in `RecordsService`. Successful mutation results contain
the exact secured wire record, identity, operation, and request correlation ID.
Delete returns the same structured result without a record body.

Versioned update, delete, and action calls require `expected_version` from a
record the caller previously observed; missing or stale observations fail
closed. A record whose token column was never written reads `version: null`,
and the assertion for it is the string `"null"` — sent in its quoted ETag
form (the SDK decodes a bare `null` string argument into an absent value
before validation); the write that follows heals the row to version `1`. An idempotent action additionally requires `idempotency_key`. Repeating
the same key/principal/action/target/payload reauthorizes and safely replays the
current secured result, while conflicting reuse is rejected. Actions execute
only through `ActionService`, including their enabled condition, handler,
validation, concurrency, idempotency, record write, and correlated audit
lifecycle.

Audit resources are separately opt-in and require `permissions.audit` at read
time. They return bounded safe action and CRUD history through
`AuditHistoryService`, which rechecks protected field access. Neither the MCP
client nor its tool inputs receive a repository, SQLAlchemy session, database
URL, credential, arbitrary SQL operation, or project-editing capability.

For OIDC hosting, enable both extras and use the production identity/TLS
configuration documented above. A non-loopback MCP bind additionally requires
the canonical public resource URI because a wildcard listener is not an OAuth
resource identifier:

```bash
tide serve applications/invoicing --database-env \
  --auth oidc \
  --oidc-issuer https://identity.example.com/tenant \
  --oidc-audience tide-mcp \
  --oidc-role-map external-sales=sales_clerk \
  --host 0.0.0.0 --port 8443 \
  --ssl-certfile deployment/server-chain.pem \
  --ssl-keyfile deployment/server-key.pem \
  --mcp \
  --mcp-resource-url https://tide.example.com:8443/mcp
```

The configured resource URL drives RFC 9728 metadata and an explicit Host and
Origin allow-list for DNS-rebinding protection. Its path must exactly match
`--mcp-path`; non-loopback resource URLs require HTTPS. The configured OIDC
audience must identify this deployment according to the provider's resource
indicator contract. TIDE remains a resource server: the external provider
performs login, consent, token issuance, and refresh.

Later runtime surfaces may add higher-level query/report capabilities such as:

```text
find_overdue_invoices
render_invoice_report
```

Reports remain outside the current runtime MCP contract. Domain actions are
preferable to generic writes for business transitions because they carry clear
intent, validation, permission, concurrency, idempotency, and audit semantics.

MCP tool input and structured output schemas are derived from the normalized
application model. Protected fields use structured redaction metadata rather
than a display string. Tool visibility is not the sole security boundary; every
call is authorized again by application services.

## Hosting and identity

A hosted application may present:

```text
/api/v1/...    REST
/mcp           MCP Streamable HTTP
/docs          OpenAPI documentation (when enabled)
```

An HTTP MCP server should use standards-compatible authorization and map the
delegated user or service identity into a TIDE `Principal`. A local developer
server may also use stdio, with credentials supplied through its environment
rather than protocol output.

## Web UI

The dedicated Web UI is a presentation adapter over the same normalized model
and service boundary as Textual. It now builds responsive
grouped navigation and virtualized server-mode browse workspaces from the safe
presentation manifest and existing structured REST queries. Search, named
filters, sorting, opaque-cursor loading, exact formatting, authorized reference
display, and personal column layouts do not require raw YAML in the browser.
The manifest also projects safe renderer-neutral form groups, rows, tabs,
inline collection columns, and bounded scalar editor constraints. A selected
record loads through the authenticated generated `GET` route into a stable
detail shell with workflow-aware locked fields and current-query Previous/Next
navigation. Flat Customer and Product forms now create and update through the
ordinary generated routes. The browser preserves Decimal text, sends only
changed fields in `PATCH`, and returns an observed ETag in `If-Match` whenever
the entity defines optimistic concurrency.

Compiler-approved reference editors add a bounded lookup subset to that same
manifest: target resource/query paths, readable display columns, declared
search fields, identity field, allowed operations, and an optional authorized
create form. Web searches through the ordinary structured query routes and
puts the chosen identity in the draft; what the choice fills is a change rule.
Nested **Save & Select** first creates the independent target record through
its generated route and only then chooses it in the preserved parent draft.

A form field the manifest marks `sets_off_rules` asks `POST /_tide/on-change`
what else the record changes to: `{"entity", "field", "values", "identity"?}`
-- the record as the form holds it, laid over the stored record `identity`
names or over what a new one starts with -- and, for a line, the owner's
`entity`/`values`/`identity` with `"collection"` and the `"line"` as edited
(its key, when stored, so the server reads the rest of it). The answer is
`{"values": {...}}`: the fields the rules set, as the caller may read them.
Nothing is stored. The record's create-or-update grant decides, and the
field must be one the caller may write; an unknown entity or collection is
404, an undecodable value 400.

What a new record starts with is asked of `POST /_tide/new-record` with
`{"entity": ...}`, and a new line's with `{"entity": owner, "collection":
name}`; the answer is `{"values": ...}` in the wire types a draft uses, and
stores nothing. The server works the [defaults](APPLICATION-MODEL.md#defaults)
out for the caller at the moment of asking, and leaves out a field the caller
may not read. A record needs the create grant; a line needs its owner's
create or update grant, because the owner's save is what adds the line --
the line entity's own create grant decides nothing there. A form asks once
as it opens, and once per line it adds, so the manifest carries no defaults.

Authorized inline collections extend that projection with the child identity,
readable columns, writable editor fields, semantic rows, supported nested draft
operations, and YAML Add/Apply/Remove order. They do not create independently
addressable child mutation routes. Web keeps child changes local and submits a
complete filtered collection replacement through the generated parent
create/update route with its normal ETag. The service layer then reauthorizes
the parent and nested fields, normalizes references and decimals, validates,
handles orphan deletion, recalculates stored values, and commits once.

Record responses can include server-evaluated `writable_fields` presentation
hints, and each line of an owned collection may carry `locked_fields` -- the
fields its own `immutable_when` holds on that line. They contain no permission or workflow expression and are not an
authorization grant: mutation routes continue to reauthorize row and field
access, normalize values, enforce validation and workflow rules, and apply
optimistic concurrency. Validation failures may add safe `issues` containing a
rule, message, severity, and field names to the stable error envelope. Clients
can place those messages beside controls; non-validation errors retain the
existing compact envelope.

Declared rules with `severity: warning` gate a commit until acknowledged:
the create, update and action routes take a repeatable
`acknowledge_warnings` query parameter naming the warning rule ids the
request accepts, and the commit proceeds only if every warning raised is
listed. Ids that did not fire are ignored; errors are never
acknowledgeable. A successful write answers `_tide.notices` — the
info-severity issues plus the warnings that were acknowledged — absent
when there is nothing to say. The MCP `create_*`, `update_*` and action
tools take the same list as an `acknowledge_warnings` argument and answer
`notices` on the mutation result. One idempotency note: a gated action
attempt records its key as failed exactly like any refused execution, so
the acknowledged resubmit is a new request under a fresh `Idempotency-Key`.

This contract does not make the browser an authorization authority. The Web
client may use capabilities to avoid offering unavailable controls, but actual
reads, edits, actions, and reports still use the generated FastAPI routes and
their service-layer security. A future server-rendered variant may call the
same services in-process where appropriate; neither architecture receives raw
SQL or a database connection string.

For reviewed deployments, the connection screen can discover the optional
same-origin OIDC Authorization Code/PKCE adapter. FastAPI validates the access
token through the existing OIDC-to-`Principal` contract, retains provider
tokens in a bounded process-local session, and gives React only an opaque
HTTP-only cookie and per-session CSRF value. Bearer headers remain authoritative
when supplied and an invalid bearer never falls back to cookie identity.
Remote renderers and hosted MCP continue to use bearer tokens.

See [Web UI](WEB-UI.md) for launch, build, hosting, and validation commands and
[Web authentication](WEB-AUTHENTICATION.md) for provider registration and the
current session boundary.

## Useful commands

```bash
tide api export-openapi
tide api check-server
tide auth check-oidc
tide mcp dev applications/invoicing
tide serve --mcp
```

## References

- [Model Context Protocol documentation](https://modelcontextprotocol.io/)
- [Official MCP Python SDK](https://py.sdk.modelcontextprotocol.io/)
- [FastAPI documentation](https://fastapi.tiangolo.com/)
- [OpenID Connect Discovery 1.0](https://openid.net/specs/openid-connect-discovery-1_0.html)
- [JSON Web Token Best Current Practices (RFC 8725)](https://www.rfc-editor.org/rfc/rfc8725)
- [Uvicorn HTTPS settings](https://www.uvicorn.org/settings/#https)
