# Soft delete: a declared marker column, honored on every path

**Ruling (2026-12-05):** proceed with the Training Planner pilot set, soft
delete first. This is slice one of that set.

## The gap

XPO's deferred deletion never removes a row: it writes a random integer into
`GCRecord`, and every XPO read filters `GCRecord is null`. 77 of Training
Planner's 95 tables work this way. TIDE mapped `GCRecord` as an ordinary
integer, so deleted rows appeared live in every browse, lookup, aggregate
and report, and a TIDE delete would have physically removed a row the owning
application expects to keep.

A hand-written row policy per entity already hides such rows from reads, but
it answers "forbidden" where the truth is "gone", does nothing for
uniqueness or delete, and is 77 policies nobody should type.

## The declaration

```yaml
entity: training.Course
soft_delete: {field: gc_record}
fields:
  gc_record: {type: integer, column: GCRecord, readonly: true, write: system}
```

One entity-level block naming the marker field. The field's type decides the
semantics:

| marker type | live when | delete writes |
|---|---|---|
| `integer` | the value is null | a random positive integer |
| `boolean` | the value is null or false | `true` |

The integer value is random because XPO's is, and for the same reason:
XPO-built unique indexes include `GCRecord` so a deleted row cannot block a
live one, which means two deleted rows sharing a code must not share a
marker. `datetime` markers (`deleted_at`) are deliberately out until
aware-datetime normalization (B7) settles what "now" stores.

`TIDE294` refuses a declaration whose field is unknown, is not an integer or
boolean, or is not `readonly` — the marker is the framework's to write.

## One derivation, every reader

The compiler derives a row policy from the declaration
(`operations: [list, read, update, delete]`, criteria `<field> == null`, or
`<field> == null or <field> == false`) and appends it to the compiled
`row_policies`, marked `derived: soft_delete`. Every existing reader of row
policies — the security engine, the SQL repository's relationship criteria
and query-support validation — therefore excludes deleted rows with no
call-site changes: browses, lookups, global search, collections, aggregates
over collections, summaries, exports, reports, REST and MCP.

Four places need to know the derived policy from a real one:

1. **Gone, not forbidden.** `_load_authorized` answers `NotFoundError` when
   the row a policy refused is in fact soft-deleted. Nothing may learn that a
   deleted row exists by getting a 403 for it.
2. **A reference to a deleted row still names it.** XPO retrieves deleted
   objects only "when referenced directly"; an old attendance must still say
   which participant it was. `reference_displays` loads targets under the
   real read policies only.
3. **Choosing is gated, history is not.** The commit refuses a *newly
   chosen* reference to a deleted row and never re-checks a stored one that
   arrives unchanged — the `lookup_filter` rule, for the same reason.
4. **Uniqueness ignores deleted rows**, matching the indexes the owning
   application built.

## Delete

`RecordsService.delete` hands the repository a marker per soft-deleting
entity. The traversal is unchanged — the declared `on_delete` contract still
governs — with two differences: a row whose entity declares a marker is
updated instead of removed (its version token incremented, as a save would),
and referencing rows that are themselves already deleted neither restrict
nor cascade. The audit trail records a delete, because from TIDE's side that
is what happened.

A cascade reaching a child entity with no marker removes it physically, as
before: the declaration is per entity.

## `tide db inspect`

A table carrying a nullable integer column named `GCRecord` gets the
declaration and the readonly system field emitted, so an XPO schema is
adopted with deleted rows already excluded.

## Deliberate outs

- `datetime` markers (B7).
- Restore/undelete: XPO states deferred deletion is not for restoration.
- Purge.
- A "show deleted" view.

## Tests

`tests/test_soft_delete.py`, both repositories: compile and `TIDE294`;
reads excluded (query, summaries, lookups, collections); gone-not-forbidden;
reference display of a deleted target; newly chosen deleted reference
refused, unchanged tolerated; uniqueness; delete writes distinct random
markers and bumps the version; cascade, restrict (live vs deleted
referencers) and set-null; the boolean marker; REST 404 and DELETE; the
inspector round trip.
