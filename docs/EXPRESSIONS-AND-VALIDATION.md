# Expressions and Validation

## One criteria system

TIDE uses one safe, typed expression model for:

- computed fields and aggregates;
- developer-defined and named filters;
- validation rules;
- action visibility and enabled conditions;
- conditional presentation;
- SQL-translatable row policies.

The expression surface is intentionally small. Complex business behavior stays
in Python.

## Safety and compilation

Expressions are never passed to Python `eval()` and never concatenated into
SQL. They are parsed and compiled:

```text
Expression text
      -> parser
      -> typed expression tree
          -> Python evaluator
          -> SQLAlchemy predicate translator
          -> dependency tracker
          -> diagnostic formatter
```

The compiler verifies names and types, detects computed-field cycles, and
records dependencies. The SQLAlchemy translator handles stored fields, exact
bound literals, arithmetic, comparisons, boolean operators, relationship
paths, and the allow-listed scalar functions. Collection aggregates translate
through one collection traversal into correlated aggregate or `EXISTS`
subqueries. Multiple collection traversals fail query preflight instead of
falling back to in-process filtering.

An initial vocabulary may contain:

```text
Arithmetic:  + - * / %
Comparison:  == != < <= > >=
Logical:     and or not
Values:      null true false
Functions:   round coalesce min max today now length
             iif concat pad_left is_empty
             year month day add_days to_date start_of_week
Aggregates:  sum count average any all
```

Function calls are allow-listed; the second and third rows are described under
[Scalar functions](#scalar-functions). Attribute paths may traverse declared model
relationships but cannot call arbitrary Python methods. Comparison operators
outside the vocabulary, such as membership `in` and identity `is`, are
rejected at compile time with `TIDE308`. The values are spelled `null`,
`true` and `false`; Python's `None`, `True` and `False` are refused with
`TIDE301`, which says what to write.

Some contexts also supply values the record does not contain, written `$name`.
Row policies receive `$principal`, the authenticated principal's identifier,
which is what makes ownership scoping expressible; a
[default](APPLICATION-MODEL.md#defaults) receives it too, and is the one
place `now()` may be read. The accepted names are fixed
per context, so an unknown one fails compilation with `TIDE304` rather than
evaluating to nothing at runtime. A parameter is bound at evaluation, never
spliced into the expression text: the Python evaluator receives it as a value
and the SQLAlchemy translator emits a bound parameter, so no caller-derived
string ever reaches a parsed expression or generated SQL.

## Missing values

A value that is not there is **unknown** to a comparison, the way SQL reads
it. A query and a record in hand give the same answer -- the SQL a list is
read with, and the Python that checks a row again before a write, validates
a commit or works out a calculated value:

- **A comparison with a missing value is unknown**, not false: `amount >=
  1000`, `amount == 5` and `status != 'void'` say nothing about a row with
  no amount or no status. Arithmetic with one is missing too: `amount * 2`.
- **`== null` and `!= null` ask whether it is missing**, and answer yes or
  no. So does a `$` parameter bound to nothing: it is a null written out.
- **`not` keeps it unknown**: `not (amount >= 1000)` is unknown as well.
- **`and` and `or` are decided by a part that decides them**: one false part
  makes an `and` false, one true part makes an `or` true, whatever else is
  unknown. Otherwise an unknown part leaves the whole unknown. The deciding
  part ends the evaluation, so a guard written first still guards:
  `count != 0 and total / count > 1`.
- **`iif` takes its `otherwise`** when its condition is unknown.

Wherever a condition decides something, unknown is **not true**:

| Condition | Unknown means |
| --- | --- |
| row policy, lookup filter, named filter | the row is left out -- of the list, and by the check before a write |
| validation `assert` | the rule is not met, and the commit is refused with its message |
| validation `when` | the rule does not apply |
| `immutable_when`, appearance `when` | nothing is locked or emphasised |
| `visible_when`, `enabled_when` | the action is hidden, or shown disabled |

A yes/no calculated field holds an unknown as empty.

So `status != 'void'` leaves out a row with no status. Where a missing value
should count, say so:

```yaml
criteria: "status == null or status != 'void'"
assert: "discount == null or discount <= 50"  # when given, at most 50
```

XPO criteria answered by a database read the same way, so a rule ported
from XAF already guards where it had to. A value that cannot be worked out
at all -- a zero divisor, or a field the reader is not allowed to see -- is
a different case: a calculated value reads empty, an action is hidden and
a field locks.

## Scalar functions

A calculated name, a period column, a "last seven days" filter: these need a
conditional, a little text building and some calendar arithmetic. Each
function below means the same thing to the compiler's type check, to the
Python evaluator that serves a record in hand, and to the SQL a query is
translated to, on SQLite and SQL Server alike.

| Function | Answers |
| --- | --- |
| `iif(condition, then, otherwise)` | `then` when the condition holds, `otherwise` when it does not or is unknown. Only the answer given is computed, so `iif(count == 0, 0, total / count)` is safe. The two answers must have one type. |
| `concat(a, b, ...)` | The parts joined as text. Parts are text or whole numbers; a missing part reads as empty, so a missing surname does not blank the whole name. |
| `pad_left(value, width, fill)` | The text or whole number, padded on the left to `width` characters with `fill` (one character, a space when omitted). Never shortened. `width` and `fill` are written in place, not computed. |
| `is_empty(value)` | True when the value is missing, or is text with nothing in it. |
| `year(d)`, `month(d)`, `day(d)` | That part of a date or datetime, as a whole number. |
| `add_days(date, days)` | The date that many days later; a negative number goes back. |
| `to_date(value)` | The calendar day of a datetime (a date is returned as it is). |
| `start_of_week(date)` | The Monday on or before the date. |

```yaml
full_name:
  type: string
  computed:
    expression: "concat(last_name, iif(is_empty(last_name), '', ' '), first_name)"
    materialization: virtual
period:
  type: string
  computed:
    expression: "concat(year(course_date), '-', pad_left(month(course_date), 2, '0'))"
    materialization: virtual
```

```yaml
# security: an entry may be corrected during the week it was made
- id: this_weeks_entries
  entity: training.Presence
  operations: [update]
  criteria: "to_date(entered_at) >= start_of_week(today())"
```

Rules that are deliberate:

- **A missing value answers nothing.** Every function but `concat`, `is_empty`
  and `iif` returns null for a null input, in Python and in SQL.
- **Calendar arithmetic is on dates.** `add_days` and `start_of_week` refuse a
  datetime and say to write `to_date(...)` around it; comparing a date with a
  datetime is already refused (`TIDE306`). There is no `now()`: what "now"
  means for a datetime column another application wrote in local time is not
  yet one thing across adapters.
- **`concat` does not format.** A decimal or a date has more than one spelling
  as text, and the Python and SQL spellings would differ, so they are refused
  rather than joined differently in a record and in a filter.
- **A week starts on Monday**, whatever the database session's settings say.
- A call a function cannot answer -- wrong type, wrong number of arguments, a
  computed width -- is refused at compile time with `TIDE306`; a name outside
  the vocabulary with `TIDE302`.

A virtual computed field built from these functions carries its value on every
record and can be [sorted and filtered by](#calculated-fields-a-query-can-ask-about);
a row policy, a lookup filter, a view's [named filter](#named-filters), a
validation rule and an appearance rule may use them freely.

### Coming from XAF criteria

| XAF / XPO criteria | TIDE |
| --- | --- |
| `Iif(c, a, b)` | `iif(c, a, b)` |
| `IsNull(x)` | `x == null` |
| `IsNull(x, y)` | `coalesce(x, y)` |
| `IsNullOrEmpty(x)` | `is_empty(x)` |
| `Concat(a, b)` | `concat(a, b)` |
| `ToStr(n)` inside a concatenation | the number itself: `concat` and `pad_left` take whole numbers |
| `PadLeft(s, n, c)` | `pad_left(s, n, c)` |
| `GetYear(d)`, `GetMonth(d)`, `GetDay(d)` | `year(d)`, `month(d)`, `day(d)` |
| `GetDate(d)` | `to_date(d)` |
| `AddDays(d, n)` | `add_days(d, n)` |
| `LocalDateTimeToday()`, `Today()` | `today()` |
| `DateTime.Now`, `CurrentUserName()` in `AfterConstruction` | `now()`, `$principal` in a [default](APPLICATION-MODEL.md#defaults) |
| `OnChanged(nameof(X))` setting other properties | a [change rule](APPLICATION-MODEL.md#change-rules): `on_change: [{when: [x], set: {...}}]` |
| `OnSaving()` changing the object and its aggregated children | a [save hook](APPLICATION-MODEL.md#save-hook): `on_save: module.function`, registered in `runtime.py` |
| `LocalDateTimeThisWeek()` | `start_of_week(today())` |
| `LocalDateTimeLastWeek()` | `add_days(start_of_week(today()), -7)` |
| `DateDiffYear(a, b)` | `year(b) - year(a)` (XPO counts year boundaries too) |
| `DateDiffMonth(a, b)` | `(year(b) - year(a)) * 12 + month(b) - month(a)` |
| `ToDecimal(x)` | not needed: whole numbers and decimals mix |
| `Collection.Count`, `Collection.Sum(x)` | `count(collection)`, `sum(collection.x)` |
| `'@This.Customer'` in a `DataSourceCriteria` | `$this.customer` in a [`lookup_filter`](APPLICATION-MODEL.md) -- the record being edited |
| `[Collection][criteria]` | in a `lookup_filter`, over the target's own collection: `any(collection, condition)` |
| `Collection[criteria].Count()` | not yet: an aggregate takes the whole collection |
| `[PersistentAlias("...")]` on a property | a field with `computed: {expression: ...}` -- sortable and filterable when it is [one value from one row](#calculated-fields-a-query-can-ask-about) |

## Numeric semantics

Fractional literals are constructed from their original source token rather
than an intermediate binary float: `1.21` evaluates as
`decimal.Decimal("1.21")`, and high-precision literals retain every authored
digit. Expression arithmetic runs in a framework-owned 38-significant-digit
decimal context with round-half-even behavior, independent of ambient Python
decimal settings. Division and `average` return `Decimal` for exact numeric
inputs. Record services coerce incoming values to their declared field types
before evaluation, so decimal fields always carry `decimal.Decimal` at runtime.
Collection `sum`, `average`, `min`, and `max` ignore null items consistently
with SQL aggregates. `sum` returns zero when no non-null values exist;
`average`, `min`, and `max` return null.

Declared decimal precision and scale are enforced before commit. TIDE rejects
extra integral or fractional digits instead of rounding them implicitly, so
every adapter observes the same storage-safe value contract. A numeric
`edit_mask` such as `"0.00"` can prevent common entry mistakes in a renderer,
but does not weaken or replace that service check.

## Computed fields

The field name supplies the assignment target:

```yaml
total:
  type: decimal
  format: money
  readonly: true
  computed:
    expression: "round(quantity * unit_price, 2)"
    materialization: virtual
```

Supported materialization concepts are:

- `virtual`: evaluated from the current record state;
- `stored`: evaluated by TIDE before commit and persisted;
- `database`: delegated to a database-generated expression where supported.

`database` is deferred until adapter differences are understood.

Relationship aggregates use the current `RecordSession`, including unsaved
master-detail changes:

```yaml
total:
  type: decimal
  format: money
  readonly: true
  computed:
    expression: "sum(lines.total)"
    materialization: stored
```

### Calculated fields a query can ask about

A virtual computed field is a value worked out from a record in hand. When
its expression is **one value from one row**, a database can work it out
where the rows are read, and the field is an ordinary column to a query as
well as to a reader:

```yaml
amount:
  type: decimal
  precision: 12
  scale: 2
  computed: {expression: quantity * unit_price}
band:
  type: string
  computed: {expression: "iif(amount >= 1000, 'large', 'small')"}
buyer:
  type: string
  computed: {expression: "concat(customer.first_name, ' ', customer.last_name)"}
course_type_name:
  type: string
  computed: {expression: course.course_type.name}
```

The invoicing reference application carries one to try: an invoice's
`due_date` is `add_days(invoice_date, 30)`, a column of its list that sorts and
ranges like the stored date beside it, and a value -- never an editor -- on its
form.

The expression may read the row's own stored fields, walk through reference
fields to another row's fields, use arithmetic, comparisons, `and`/`or`/`not`
and the [scalar functions](#scalar-functions), and read other calculated
fields of the same kind -- its own entity's, or another's reached through a
reference (`customer.full_name`). Such a field:

- **sorts, filters, pages and enumerates** like a stored field, in both
  adapters, through REST, the Web grid and its funnels, the terminal and
  MCP. SQL translates the expression in place; a walk through a reference is
  a correlated subquery;
- **is summarized** like a stored column: a browse's footer `summaries:`
  and a query's summaries add it up over the whole filtered set -- the
  values a person reads, at the scale the field declares -- and a summary
  report may sort by it, compare it in its criteria and group a listing
  by it. SQL takes the total over a derived table of the values, because
  SQL Server refuses to aggregate an expression holding a subquery;
- **may be read by a view's [named filter](#named-filters)**, and by another
  calculated field;
- **reads through the rows it names.** The rows a page's calculated fields
  walk to are loaded once for the page, never once per row or per field;
- **answers at the scale it declares.** A `decimal` with a `scale` is rounded
  to it, half away from zero, in the database and on the record alike: `500 /
  3` declared with four places is `166.6667` to a reader, to a sort and to a
  filter that asks for exactly that. A page boundary is the database's own
  answer for the sort, so paging does not depend on two calculations
  agreeing in the last digit;
- **obeys the rows it passes through.** A row the target's read policies
  refuse, or one its entity marks deleted, reads as empty inside the
  calculation, in the value and in the query alike;
- **is askable only by a principal who may read everything it reaches** --
  every reference field it walks, every entity it walks into, and the field
  it reads there. Anyone else reads the value as protected, is refused the
  filter, sort or total (`403`), and is offered none of them by the
  presentation manifest or the terminal -- a refused total would refuse
  the whole page it rides on. Filtering on a value is reading it. On its
  own row a calculated field is, as before, no more readable than the
  fields it is made of.

What stays a value on the record and nothing more:

- an expression that **reads an owned collection** (`count(lines)`,
  `sum(lines.total)`). Declare it `stored` when a list must sort by it, or
  write the aggregate directly in a named filter, which may count. One over
  an associated collection is answered by the database
  ([below](#calculated-fields-over-an-associated-collection));
- text joined with `+` (`first_name + ' ' + last_name`): an addition to one
  database and a conversion error to another. `concat` joins text everywhere;
- the several-argument `min` and `max`.

Where a declaration would have a query ask about one of these, the compiler
refuses it and says which expression and why: a browse summary over one is
`TIDE284`; a summary report sorting by one, comparing it in its criteria,
or grouping a listing by it is `TIDE257`. A grouped total without
`columns:` gathers its groups from the rows in hand, so it may group by
one.

**Two rules may not read one.** A row policy admits rows in the query and is
then checked again on each row it returned; a lookup filter narrows a picker
and is checked again when a record is committed. The second check reads the
stored row, where nothing is calculated, so the compiler refuses either
reading a calculated field (`TIDE297`) and says which expression to write in
its place.

**A rule checked on a record does not read an associated collection.** A
collection that declares `cascade` is owned -- an invoice's lines are part of
the invoice and are in hand whenever it is. Any other collection is
associated: `Customer.invoices` is a list of invoices that point at the
customer, read through its own query, and never held in the customer's
record. A validation, an appearance rule, an action's `enabled_when` or
`visible_when`, an `immutable_when`, a report item and a stored calculated
field are all evaluated on the record in hand, where those rows never are,
so the compiler refuses one
that reads `invoices` -- directly or through a reference, as in
`count(customer.invoices)` on an invoice (`TIDE309`). On the customer itself
the message names the remedy: declare a calculated field that counts them
and read that. Rules answered where the rows are read may: a named filter,
a row policy and a `lookup_filter` count an associated collection in the
query itself, over the rows the reader may read, and are never checked
again on a record in hand -- where a check comes after the read (a commit's
update policy, a lookup's recheck at commit), the database is asked again
about the row as it is stored then.

**A row policy reads a row of its own kind as stored.** A policy that
reaches a row of the kind it is judging -- a customer's policy following
`referred_by` to another customer, counting the customers it referred, or
an invoice's policy looping back through its customer to an invoice --
reads that row as stored, whether or not the reader may see it. Holding it
to the same policy would make its visibility hang on the next row's, and
that one's on the one after: a chain with no fixed end. Every other row a
policy walks to is held to its own entity's read policies, and a row they
refuse, or one that is not there, reads as a row with nothing in it: the
reference still holds its key, so `customer == null` is false, and every
field read through it is missing. The database answers a policy so, and
the service's own check of each row it returns reads every row the same
way.

**A rule on an owned row may read its owner.** A line holds its invoice in
`invoice`, so a line's validation may assert `invoice.currency != 'XXX'` and a
line's calculated field may be `invoice.number`. While the invoice is being
saved, the line reads the invoice as it stands in that save -- the currency
being saved, not the stored one -- and an invoice not stored yet is there too.
Shown on a read, the line reads the invoice as stored. A row policy on lines
may walk it as well (`invoice.status != 'cancelled'`), answered where the
lines are read.

**A rule on a record in hand may walk a reference.** A validation may assert
`customer.code != 'MORA'`, an `immutable_when`, an appearance rule or an
action's condition may read `customer.active`, a line's rule may walk on
past its invoice (`invoice.customer.code`), and an invoice's rule may walk
through its lines (`sum(lines.product.unit_price) < 1000`). The rows each
rule walks to are read once for the save, held to their read criteria, and
laid on a copy of the values the rules read -- what a calculated field
walking the same path reads, so declaring `customer_code: customer.code`
and reading that is no longer needed. A reference changed in the edit walks
to the row it names now. A row the saver may not read -- a policy hides it,
or it is deleted -- is not there, and every value read through it is
missing, as a join to it finds nothing. At commit the walk is the model's,
not the saver's: a field of the customer the saver may not read is still
read. A stored calculated field may walk a reference too, and stores what
it read when its record was saved: renaming the customer later does not
change an invoice already saved. What a reader is *shown* walks as that
reader reads -- the appearance on a record and on every row of a page, the
fields open to edit and the actions offered (`_tide` on the wire), a record
report's expressions: the rows are read once for the page, and a value
withheld from the reader is withheld at the end of the walk too, so a
condition reading it cannot be evaluated for them. A lock then holds, an
action is not offered, an emphasis paints nothing, and a report refuses, as
it refuses a protected field. The terminal judges a record the same way,
in-process and connected to a server alike: its list and related lists
paint, and its form offers fields and actions, by the record with the rows
its rules walk to and the calculated fields a read works out -- connected,
the walked rows are read from the server as the person signed in, one query
per hop for the page.

**A missing value** answers as it does [everywhere](#missing-values):
`iif(amount >= 1000, 'large', 'small')` over a row with no amount is
`small` on the record, in a sort and in a filter alike.

On a SQL database the readiness check translates every calculated field, so
one SQL cannot carry stops the server starting rather than failing the first
person who sorts by it.

### Calculated fields over an associated collection

A customer's invoices are not part of the customer, so a calculated field
that counts them is not worked out from the customer in hand: the database
answers it where the invoices are -- for a whole page in one statement --
and no invoice is read to do it.

```yaml
# models/crm/customer.yaml
invoice_count:
  type: integer
  computed: {expression: "count(invoices)", materialization: virtual}
invoiced:
  type: decimal
  precision: 12
  scale: 2
  computed: {expression: "sum(invoices.total)", materialization: virtual}
busy:
  type: boolean
  computed: {expression: "invoice_count > 2", materialization: virtual}
```

Such a field folds its entity's **own** associated collection -- `count`,
`sum`, `average`, `min`, `max`, `any`, `all` -- over the rows themselves,
one stored field of them, or one calculated field of them that is one
value from its own row (`any(invoices.is_draft)`); constants and the
scalar functions may combine the folds. It reads nothing else of its
record, so the stored row's answer is the draft's too. Another calculated
field reads it like any field (`busy` above). Such a field:

- **is a column to a query**: it sorts, filters and pages like the fields
  above, on both adapters and every surface;
- **counts what its reader may read** -- the counted entity's read row
  policies and soft delete apply, so the count is the related list's
  rows. A reader who may not read invoices at all reads it as protected,
  and may not sort or filter by it;
- **is never capped.** A customer with ten thousand invoices counts ten
  thousand: only the answer leaves the database.

Anything else that reads an associated collection is refused with the
reason (`TIDE310`): a fold mixed with the record's own fields
(`count(invoices) + length(code)`), a fold two lists deep
(`count(invoices.lines)`), another record's list -- `count(customer.invoices)`
on an invoice, or a calculated field reached through a reference
(`customer.invoice_count`), which would be worked out from a row that holds
no invoices -- text joined with `+`, and a collection with no `inverse`,
where nothing on an invoice says which customer it belongs to.

**The rules checked on a record see its calculated fields** -- every
virtual one, not only these. A validation, an `immutable_when`, an
appearance rule at commit and an action's `enabled_when` read the values
the model works out, never masked for the person asking: a rule is the
model's, and must not pass for one reader and fail for another. A record
not yet saved counts an empty list. Write `assert: "invoice_count < 100"`;
`count(invoices)` there is `TIDE309`.

## Named filters

A filter is something a person picks from a list: a label and one boolean
expression over the entity. Declared on the **entity**, it is offered by every
browse view of that entity -- what XAF's `[ListViewFilter]` on a class does:

```yaml
# models/sales/invoice.yaml
filters:
  drafts:
    label: Draft invoices
    criteria: "status == 'draft'"
```

A **browse view** may add filters of its own, offered after the entity's:

```yaml
# views/sales/invoice-browse.yaml
filters:
  overdue:
    label: Overdue invoices
    criteria: "status == 'open' and due_date < today()"

  attention:
    label: Needs attention
    criteria: "status == 'draft' or total >= 2000"

  this_year_for_vips:
    label: This year, key accounts
    criteria: "year(invoice_date) == year(today()) and customer.segment == 'key'"

  unlined:
    label: Without lines
    criteria: "count(lines) == 0"
```

The criteria is the whole expression language: `and`, `or` and `not`,
comparisons, the [scalar functions](#scalar-functions), a path through
references, and an aggregate over a collection. It is validated when the
model compiles, typed against the entity, and must be a boolean.

One name is one filter: a browse may not declare a filter under a name its
entity already uses (`TIDE259`), because a saved view or a link that names it
would then mean two things. Filters are declared where a list offers them and
nowhere else -- on a form, a lookup or an inline editor they are refused, and
so are an entity's when no browse view lists it (`TIDE258`).

**The filter runs where the rows are read.** The records service adds the
declared expression to the query beside the caller's own conditions and the
row policies, so the page, its cursor, the footer summaries, a column
funnel's list of values and an export all answer for the same filtered set.
A cursor issued under one filter is refused under another.

**A filter travels by name.** A query says *which* filter -- the view and the
filter's name -- and the server reads the expression from its own model. The
presentation manifest carries a filter's name and label and nothing of what it
means; no request has a place for an expression, so REST and MCP clients
cannot submit one. A name that is not a declared filter of a browse over the
queried entity is a bad query (`400`).

**Asking is reading.** Narrowing by a value says which rows hold it. A filter
whose expression reads a field the principal may not read -- or crosses into
an entity they may not read -- is not offered in the manifest, and a query
that names it anyway is refused (`403`). This is the opposite of a
[lookup filter](APPLICATION-MODEL.md) or a row policy, which belong to the
model and apply whoever is asking: a named filter is a question a person
chooses to ask.

**What a filter cannot read.** A filter may read a
[calculated field a query can compute](#calculated-fields-a-query-can-ask-about).
One it cannot -- a field that counts a collection, say -- is worked out per
record after the rows have been read, so there is nothing for the query to
compare; the compiler refuses it with `TIDE296` and says to write the
field's expression in the filter itself, which may count. On a SQL database the readiness check also translates every
view's filters, so an expression SQL cannot carry -- two collections deep, for
instance -- stops the server starting rather than failing the first person who
picks it.

The terminal offers every declared filter and the server answers for the ones
a principal may not ask; MCP's `search` tool takes conditions and does not
take a named filter.

## Validation rules

Simple constraints remain field properties:

```yaml
quantity: {type: decimal, required: true, minimum: 0.01}
```

String fields may also declare a completed-value regular-expression contract:

```yaml
code:
  type: string
  length: 30
  edit_mask: {regex: "[A-Z][A-Z0-9-]{0,29}"}
```

This rule is enforced at commit for TUI, API, and future GUI callers, and is
also exposed as an OpenAPI `pattern` where applicable.

`edit_mask` is the only per-field pattern contract. There is no library of
named field rules to reference by id — a semantic constraint such as an email
address is written as the mask it is:

```yaml
email:
  type: string
  length: 254
  edit_mask: {regex: '[^\s@]+@[^\s@]+\.[^\s@]+'}
```

Write a pattern both engines accept: the server matches it with Python
`re.fullmatch` and the web client compiles the same text as a JavaScript
`RegExp`. The common subset — character classes, quantifiers, groups,
alternation, anchoring by the surrounding contract — covers field masks.
Named groups and other engine-specific syntax do not belong here.

## Allocated numbers

A field with `generated_by:` gets its value from a project handler before the
record is written. When that value has to be unique -- an invoice number, an
order reference -- claim it from a named sequence rather than deriving it from
what is currently stored:

```python
records.register_generator(
    "actions.allocate_invoice_number",
    lambda values, _context, repository: allocate_invoice_number(
        repository.next_sequence_value("sales.Invoice.number"),
        values["invoice_date"],
    ),
)
```

`next_sequence_value` increments and reads in one transaction, so two creates
in flight leave with different numbers. Deriving the value from `MAX(id) + 1`
or a row count cannot promise that: both callers read the same answer, and
whichever writes second is refused.

A sequence only ever climbs. A write that is abandoned after claiming a value
leaves a gap -- a number nobody used -- which is the accepted trade for not
holding a lock across an unrelated write. Sequences are not gap-free, and a
jurisdiction that requires gap-free numbering needs a different mechanism.
(On SQLite a claim made inside a unit of work joins it instead -- the unit
already holds the only write lock SQLite has -- and rolls back with it.)

Sequences start at 1 and know nothing about rows already in the table, so an
application adopting one over existing data has to raise its floor first --
otherwise the numbers it issues repeat ones already in use.
`reserve_sequence_value` does that, and only ever raises: adoption code runs
more than once, and lowering a floor would reissue numbers already handed out.

```python
repository.reserve_sequence_value(sequence_name("sales.Invoice", "number"), 812)
```

Raising it is the application's job, not the framework's, and not an oversight.
What is stored is whatever the generator rendered -- `INV-2026-000812` here --
and no framework can invert an arbitrary formatter to recover the number behind
it. Only the code that wrote the format can read it back.

Use `sequence_name(entity, field)` for the name rather than repeating a string.
The generator, whatever imports or seeds existing rows, and any adoption step
all have to mean the same sequence, and three separate memories of one string
is how they stop meaning it.

The bundled demo does this in `demo_data.py`: `load_sequence_floors()` reports
how far its seeded invoice numbers reach, and `tide run --demo` reserves that
before serving. An application whose demo data contains nothing generated can
leave the hook out.

## Uniqueness

`unique: true` is enforced by a database unique index. Before writing, the
service asks one indexed question per unique field — "does another record
already hold this value?" — so a duplicate is reported as an ordinary
field-shaped validation issue rather than a failed write.

That question is answered before the write transaction opens, so it can be
stale: a duplicate may land in the gap. The index is what actually guarantees
uniqueness, and when it refuses a write the service asks again to identify the
field and raises the same structured error. A caller therefore sees the same
result whether it lost the race or not. Constraints the service does not model
keep their own error, because they are not something a caller can fix by
editing a field.

A null never collides. SQL uniqueness ignores NULL, and the service matches it,
so any number of records may leave an optional unique field empty.

Cross-field and conditional rules are explicit:

```yaml
validations:
  - id: positive_quantity
    assert: "quantity > 0"
    message: Quantity must be greater than zero.
    fields: [quantity]

  - id: posted_invoice_has_date
    when: "status == 'posted'"
    assert: "posted_at != null"
    message: A posted invoice must have a posting date.
    fields: [status, posted_at]

  - id: unusually_large_discount
    when: "discount != null"
    assert: "discount <= 30"
    severity: warning
    message: The discount exceeds 30 percent.
```

An assertion about a value that is [missing](#missing-values) is not met:
`quantity > 0` refuses a line with no quantity. The `when` above is what
lets an invoice without a discount through.

Errors prevent commit. A warning prevents commit **until it is
acknowledged**: the refusal lists the warning issues with their rule ids,
the caller resubmits naming the ids it accepts, and the commit proceeds
only if every warning raised is in the acknowledged set — a warning that
appears between the two requests still gates. Acknowledgement is per
request, never stored, so the next save of the same record gates again.
Ids that did not fire are ignored, and errors are never acknowledgeable.
Informational rules never block: their issues travel with the successful
result as notices, beside the warnings that were acknowledged.

A rule that fires on several collection rows produces several issues with
one id, and one acknowledgement covers them all. Over REST the
acknowledgement is the repeatable `acknowledge_warnings` query parameter
on the create, update and action routes; the Web renderer offers it as
**Save anyway**, the terminal as a confirmation dialog, and the MCP
mutation tools as an `acknowledge_warnings` argument.

Validations run in the save, whichever door it comes through -- a form, REST,
MCP, a mass update, an action -- after the change rules and the save hook,
and nowhere else: a form learns of them when it saves, never as the person
types. There is no `run:` list choosing when; it was accepted and read by
nothing, and is refused.

## Action conditions

```yaml
actions:
  post:
    label: Post
    shortcut: Ctrl+P
    enabled_when: "status == 'draft' and count(lines) > 0"
    permission: sales.invoice.post
    execute: sales.actions.post_invoice
```

The renderer uses the expression for feedback, and the action service evaluates
it again during execution.

## Python escape hatch

Rules that require external services, unusual algorithms, or complex queries
remain ordinary Python. A validation names a `handler` instead of an
`assert` -- one or the other, never both (`TIDE222`):

```yaml
validations:
  - id: customer_credit_limit
    when: "status == 'draft'"
    handler: sales.validation.validate_customer_credit
    message: The customer's credit limit would be exceeded.
    fields: [customer]
```

The application's `runtime.py` registers it, as it registers a
[save hook](APPLICATION-MODEL.md#save-hook), and the server refuses to start
while a declared handler is not registered:

```python
records.register_validation(
    "sales.validation.validate_customer_credit",
    lambda event: validation.credit_allows(event.record, event.read),
)
```

It is handed the save hook's `SaveEvent` -- the record as it will be saved
(a copy: a validation changes nothing), the record as stored (`None` when
new), who is saving, and `read` for another record as stored -- and answers
whether the rule holds. Everything else is the validation's own: `when`
decides whether it is asked at all, `message` and `fields` say what is
wrong, and `severity` decides whether it refuses, waits for an
acknowledgement or rides the result as a notice. A line entity's handler is
asked once per line, handed the line and the line as stored. An exception it
raises fails the save.

YAML criteria should not grow into a general-purpose workflow or scripting
language.

## Security of derived values

A computed value can disclose its inputs. By default, it inherits the most
restrictive read permission of its dependencies unless an explicit separately
reviewed policy grants access. The same protection applies to filtering,
sorting, totals, grouping, exports, and validation messages.
