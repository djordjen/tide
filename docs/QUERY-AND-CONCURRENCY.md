# Query and Concurrency Contract

**Status: Structured keyset query and optimistic concurrency implemented for
the current headless adapters.**

## Query shape

Every query adapter produces the same `QuerySpec`. It contains a structured,
model-validated filter, an allow-listed sort, a bounded page size, and an
optional continuation cursor. Arbitrary SQL and unrestricted expression text
are never transport inputs.

Filters follow SQL three-valued logic in every repository. A stored null
satisfies no comparison, so a row whose value is null is absent from `eq`, `ne`,
the ordering operators, and `contains`/`icontains` alike. A null *criterion*
asks about presence instead: `eq` selects rows where the field is null, `ne`
selects rows where it is set, and the remaining operators match nothing.

`in` asks for membership: its value is a non-empty list of typed elements,
each validated the way a scalar criterion is, and the row stays when its
column equals any of them. A null element means blanks count as chosen --
SQL's `IN` alone never matches NULL, so the adapters spell it
`... OR column IS NULL` and the in-memory store agrees. A reference column
takes the target's identities. Conditions still only AND together; `in` is
the one disjunction the contract offers, scoped to one column's values.

## Distinct values

`RecordsService.distinct_values()` -- over REST, `POST
/api/v1/{resource}/_distinct` with `{field, filters}` -- answers one
column's distinct values under the caller's conditions: the same typed
filters a page takes, the caller's row policies, ascending with a null
last. The answer is **bounded** (200 values) and carries `truncated`,
because a legacy column can hold more distinct values than any list should
receive. A reference column answers identities beside their display names,
resolved through the same batched, policy-bound machinery grids use -- a
target the caller may not read keeps its identity and no name. The ask is
validated the way a filter is: an unknown, unreadable, or unstored column
is refused.

Ordering must be deterministic. When the requested sort is not unique, the
query service appends the entity primary key as a tie-breaker. Continuation
cursors are opaque, versioned, and bound to the model, entity, normalized
filter, effective sort, page size, principal, and effective permissions. The
token itself contains no field values in readable form.

## Summaries

A query may ask for aggregates beside its page: `QuerySpec.summaries` carries
`(field, function)` requests from the closed set `sum`, `count`, `avg`,
`min`, `max`, and `QueryPage.summaries` answers each in request order. Over
REST the request is the `summaries` list on the `_query` body and the answer
is a `summaries` list on the page envelope (`{"field", "function", "value"}`,
null when the query asked for none); the MCP `search` tool speaks the same
shape. A summary answers for the **whole filtered set** -- the same filters,
row policies and policy parameters as the page, and none of its sort, limit
or cursor boundary -- so the value is true however far the caller has paged,
and the request is deliberately not part of the cursor's bound shape.

The semantics are SQL's: aggregates answer for values, not rows, so `count`
counts non-null values and a null never joins a `sum`. Over an empty set
everything but `count` is null, and `count` is 0. `avg` never reaches a
database: it is the service dividing sum by count exactly and rounding
half-even to the field's declared scale (two places for an integer column),
so both repositories and every dialect answer identically. A calculated
field a query can compute is summarized like a stored column, over the
values a reader is shown; SQL takes every total over a derived table of
the values, which SQL Server needs for a walked or counted one. A summary
over an unknown field, a field the caller cannot read -- a calculated one
included, when it walks into rows the caller may not read -- a field no
query can compute, or a type the function cannot answer is refused the way
a bad filter is; an exact
duplicate request is refused, while distinct functions over one field --
`min` and `max` of a date is a period -- are legitimate.

`RecordsService.query_page()` returns a `QueryPage` containing an immutable
record tuple and an optional `next_cursor`. `RecordsService.query()` remains a
list-returning compatibility wrapper. Clients obtain the next page by repeating
the same query shape with the returned cursor; changing a bound property or
presenting an unknown, expired, or tampered token fails with
`invalid_query_cursor`.

Pagination is keyset-based rather than offset-based. The repositories fetch one
extra record to determine whether another page exists and compare the effective
sort tuple against the stored boundary. Ascending order places nulls last;
descending order places nulls first. The SQL adapter emits bound lexicographic
predicates and never places boundary values in generated SQL text.

A cursor represents a continuation boundary, not a database snapshot. Keyset
pagination avoids offset drift when rows are inserted or removed before the
current position, but a concurrent update to a sort field can still move that
row between pages. Workflows that require a fixed historical result set need a
separate snapshot/export contract.

Relationship expansion is allow-listed and depth/size bounded. Counts, totals,
exports, and relationship loads apply the same row and field policies as the
root query. Collection hydration requires readable source-field access and
target-entity `read` access, and applies target `read` row criteria in the child
database statement. Adapters may impose smaller limits but may not bypass core
limits.

The default service boundary allows three collection levels and 1,000
authorized children per parent collection. An exceeded depth or item bound
fails with `relationship_expansion_limit`; it never returns a partial collection
that could be mistaken for complete data. A collection whose target entity is
not readable is projected as protected and is not queried by the SQL adapter.

The service validates stored fields, operators, filter value types, readable
field access, deterministic primary-key tie-breaking, and result limits. The
in-memory adapter evaluates the resulting repository query locally. The
SQLAlchemy adapter emits bound predicates for structured filters, stored-field
and reference-path policies, and single-collection aggregates, with ordering
and a dialect-specific bounded limit applied by the database.
Single-record read/update/action loads also include their applicable row-policy
criteria in the root SQL query.

Create policies evaluate the finalized candidate record before insertion.
Update policies are repeated in the atomic SQL `UPDATE` predicate, alongside
the identity and expected version, so a row that becomes unauthorized between
edit and commit cannot be changed. SQL distinguishes missing, policy-denied,
and stale rows without loading protected field values.

SQL relationship paths use correlated scalar subqueries. `count`, `sum`,
`average`, `min`, `max`, `any`, and `all` over one collection traversal use
correlated aggregate/`EXISTS` subqueries. Multiple collection traversals and
their policy translation remain pending and fail closed rather than falling
back to root-table post-filtering. For supported paths, target read criteria are
included in both hydration and root aggregate/reference predicates.

The default cursor store is thread-safe, process-local, bounded to 10,000
entries, and expires entries after 15 minutes. Restarting the process
invalidates cursors held by that store. `SQLAlchemyCursorStore` is the durable,
process-shared implementation: it persists typed state with only a hash of the
random bearer token, applies TTL and capacity transactionally, and uses an
explicitly owned table. Both implement the same `CursorStore` service
dependency; see [Shared cursor storage](CURSOR-STORAGE.md).

## Repository transaction scopes

`Repository.transaction()` yields a repository bound to one unit of work. Reads
and writes made through that yielded object share the transaction; a nested
scope on it joins rather than committing early. A failed write condemns the
scope even if its exception is caught, an exception leaving the outer scope
rolls everything back, and a yielded repository cannot be reused after its
scope closes.

Using the original repository from the same execution context while its scope
is open raises `UnitOfWorkBypassed`. SQLAlchemy tracks that ownership with a
`ContextVar`, so two server requests may hold independent scopes concurrently
without overwriting one shared thread marker. Each request is still protected
from accidentally committing through its original repository instead of the
unit it was given. The in-memory adapter serializes scopes around its snapshot
and provides the same observable commit/rollback contract.

`RecordsService.unit_of_work()` lifts the scope to whole saves: it yields the
records service bound to one unit, so several saves -- an action's own commit
and the records its handler writes -- land together. The audit trail follows
the records it describes: an event that can join the unit's transaction (the
managed trail, same database) is written in it; one that cannot (the
process-local trail of legacy mode, or the in-memory adapter) waits for the
unit to commit and is dropped with it. A save inside a unit attaches no
files, since the file store is a second store a unit cannot hold. A sequence
claimed inside a unit commits on its own as everywhere else, except on
SQLite, whose single writer is the unit itself: there the claim joins it.

## Mutation preconditions

When an entity has a concurrency token, generated REST responses expose that
token through an ETag. Update, delete, and record-targeted action requests
require the version they observed; stale writes fail without mutation.
Non-versioned legacy entities remain usable without changing their structure.

TUI and MCP carry the same expected version through `RecordSession` and action
payloads. Missing, stale, null, and protected values are distinct states.

The shared `compare_record_conflict()` contract classifies each permitted field
with a three-way Original/Current/Draft comparison: changed only in the draft,
changed only in current storage, changed to the same value, or genuinely
conflicting. It contains no persistence or Textual dependency, so Web
clients can render the same semantics later.

`resolve_record_conflict()` validates explicit Current/Draft choices only for
genuinely overlapping fields and returns separate draft, current, and unresolved
field sets. The TUI presents that contract for local and remote edit sessions.
It can keep the unsaved draft open, discard it and reload, or require **Use
Current**/**Use Mine** for each overlap before enabling Apply Resolution.
Draft-only changes are retained automatically. The completed plan is copied
into a fresh `RecordSession`, permissions and `immutable_when` are reevaluated,
and the user reviews and saves through normal service validation. A concurrent
workflow change therefore cannot bypass current locking, and the dialog itself
never writes storage.

Integer expected-version comparison and increment are executable in both the
in-memory and SQLAlchemy repositories. SQLAlchemy performs the comparison in
the `UPDATE` predicate so a stale mutation cannot overwrite the current row.

## Idempotency

Domain actions declare whether repeated execution is idempotent. Adapters may
accept an idempotency key for retryable mutations, but storage and replay occur
inside the secured application boundary. Reusing a key with a different
principal, action, target, or payload is rejected.

The invoicing `post` action is idempotent: retrying an already posted invoice
does not increment its version or repeat side effects.

The executable store contract writes an `in_progress` reservation before the
handler and completes it only after the secured record commit. Completed
replays reload and reauthorize the target rather than returning cached output.
Failed or crash-interrupted reservations reject automatic retries until an
operator reconciles them. Typed canonical fingerprints distinguish values such
as datetimes, decimals, and strings. See
[Action audit and idempotency](AUDIT-AND-IDEMPOTENCY.md).

## Errors and protected values

Transport errors map from stable application errors: invalid query, validation
failure, forbidden, not found, precondition required, stale version, and action
conflict. Public errors include a correlation identifier and safe field paths;
they never echo protected values or internal SQL details.

A stale version means someone else changed the record, and the client's answer
is to reload and retry. That makes it the wrong error for anything a retry
cannot fix, so a write refused for an integrity constraint keeps its own:
`WriteIntegrityError`, or `DuplicateIdentityError` when a new record was
written under an identity another record already holds. Both repositories
report a taken identity the same way, and neither infers it from the driver's
message — the store is asked whether that identity now exists, which every
backend answers alike.

Nothing a client sends reaches that error: primary keys are system-owned and
the service refuses a caller-supplied one before any repository sees it. So it
means identity allocation issued a number twice, which is a fault in the
server, reported as one and named well enough to find.
